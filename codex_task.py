#!/usr/bin/env python3
"""Delegate one bounded task from a Claude Code orchestrator to the local OpenAI Codex CLI.

Cross-platform (macOS, Linux, Windows), standard library only, Python 3.9+.
Every run gets an audit folder with the prompt, command, event stream, final message
and meta.json (model, effort, sandbox, network, Fast mode, auth, token usage, session id,
exit code, git HEAD before/after, files changed during the run).

Usage:
  python codex_task.py --name <slug> --effort <low|medium|high|xhigh>
                       [--model <id>] [--network] [--browser] [--fast|--no-fast] [--auth <login|api>]
                       [--approvals <auto|never>] [--resume <session_id> | --continue] [--wait <seconds>]
                       [--root <repo>] [--prompt-file <path>]   (prompt may also come on stdin)

Settings come from built-in defaults, then ~/.codex-worker/config.json, then
<repo>/.codex-worker.json (later wins). See README.md.
"""
import argparse
import datetime
import json
import ntpath
import os
import posixpath
import re
import shutil
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
APPROVALS_NOTE = ("Approvals: if the sandbox blocks something this task needs (network access, a write outside "
                  "the workspace, a blocked command), retry that command with escalated permissions and a one-line "
                  "justification instead of giving up. Requests are reviewed automatically; if one is denied, "
                  "do not try to work around the denial.")
IS_WIN = os.name == "nt"

DEFAULTS = {
    # models the wrapper will accept; the first one is the default
    "allowed_models": ["gpt-6.3-astra", "gpt-6.2-sol"],
    "max_concurrent": 8,
    # Fast = Codex "priority" service tier; off unless --fast (or this is true)
    "fast_default": False,
    # set false to make --fast a no-op (a hard "Fast off" switch)
    "allow_fast": True,
    # auto: Codex Auto-review decides each sandbox escalation; never: blocked actions just fail
    "approvals": "auto",
    # --browser: drive the user's browser through the Codex Chrome extension (see browser_preflight.md)
    "allow_browser": True,
    "browser_preamble": "",                # empty: browser_preflight.md next to this script
    "codex_bin": "",                       # empty: auto-detect
    "runs_dir": ".codex_runs",             # relative to the repo root
    "preamble": "",                        # empty: preamble.md next to this script
    "extra_preambles": {},                 # flag name -> file, e.g. {"browser": "browser_preflight.md"}
    "lock_dir": "",                        # empty: ~/.codex-worker/locks (machine-wide slots)
    "require_git": True,
    "exclude_from_changes": [],            # extra path prefixes ignored in changed_files
    "track_changes": True,                 # false: skip both snapshots
    "max_scan_files": 20000,               # non-git projects only
    # login: whatever `codex login` stored; api: pass the key from api_key_env to this run only
    "auth": "login",
    "api_key_env": "OPENAI_API_KEY",
    # optional command printing the key (e.g. macOS Keychain); used instead of api_key_env when set
    "api_key_command": [],
}


def die(msg, code=2):
    print(msg, file=sys.stderr)
    sys.exit(code)


def load_config(root):
    cfg = dict(DEFAULTS)
    for p in (os.path.join(os.path.expanduser("~"), ".codex-worker", "config.json"),
              os.path.join(root, ".codex-worker.json")):
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    layer = json.load(f)
                if "extra_preambles" in layer:
                    layer["extra_preambles"] = {**cfg["extra_preambles"], **layer["extra_preambles"]}
                cfg.update(layer)
            except Exception as e:
                die(f"Cannot read config {p}: {e}")
    return cfg


def find_root(start):
    """Return the physical project root and whether it is a Git worktree."""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start,
                             capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip():
            return os.path.realpath(out.stdout.strip()), True
    except FileNotFoundError:
        pass
    return os.path.realpath(start), False


def find_codex(cfg):
    if cfg.get("codex_bin"):
        p = os.path.expanduser(cfg["codex_bin"])
        if os.path.isfile(p):
            return p
        die(f"Codex CLI not found at configured codex_bin: {p}")
    env = os.environ.get("CODEX_BIN")
    if env and os.path.isfile(env):
        return env
    for name in (["codex.cmd", "codex.exe", "codex"] if IS_WIN else ["codex"]):
        p = shutil.which(name)
        if p:
            return p
    home = os.path.expanduser("~")
    for p in ([os.path.join(os.environ.get("APPDATA", ""), "npm", "codex.cmd")] if IS_WIN
              else [os.path.join(home, ".local", "bin", "codex"), "/opt/homebrew/bin/codex", "/usr/local/bin/codex"]):
        if p and os.path.isfile(p):
            return p
    die("Codex CLI not found. Install it (npm install -g @openai/codex), run `codex login`, "
        "or set codex_bin in the config / CODEX_BIN.")


# ---- concurrency slots: a slot is a directory (mkdir is atomic everywhere) holding owner.json ----

def pid_alive(pid):
    if pid <= 0:
        return False
    if IS_WIN:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER
        try:
            code = wintypes.DWORD()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_slot(lock_dir, n, wait):
    os.makedirs(lock_dir, exist_ok=True)
    deadline = time.time() + wait
    while True:
        for i in range(1, n + 1):
            d = os.path.join(lock_dir, f"slot{i}.lock")
            try:
                os.mkdir(d)
            except FileExistsError:
                try:
                    with open(os.path.join(d, "owner.json"), encoding="utf-8") as f:
                        pid = int(json.load(f).get("pid", 0))
                except Exception:
                    # owner file not written yet or unreadable: treat as busy unless it is old
                    if time.time() - os.path.getmtime(d) < 30:
                        continue
                    pid = 0
                if pid_alive(pid):
                    continue
                stale = f"{d}.stale.{uuid.uuid4().hex}"
                try:
                    os.rename(d, stale)          # only one reclaimer wins the rename
                    shutil.rmtree(stale, ignore_errors=True)
                    os.mkdir(d)
                except OSError:
                    continue
            with open(os.path.join(d, "owner.json"), "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "since": utcnow()}, f)
            return d
        if time.time() >= deadline:
            return None
        time.sleep(3)


def utcnow(fmt="%Y-%m-%dT%H:%M:%SZ"):
    return datetime.datetime.now(datetime.timezone.utc).strftime(fmt)


# ---- change tracking ----
# Only stat() each file: hashing would read every untracked file (gigabytes in data-heavy repos) twice per run.

def file_stamp(path):
    try:
        s = os.stat(path)
        return f"{s.st_size}:{s.st_mtime_ns}"
    except OSError:
        return "-"


def scan_snapshot(root, excludes, cap):
    snap = {}
    for directory, dirs, files in os.walk(root):
        rel = os.path.relpath(directory, root).replace("\\", "/")
        prefix = "" if rel == "." else rel + "/"
        dirs[:] = [d for d in dirs if d != ".git" and not (prefix + d + "/").startswith(excludes)]
        for name in files:
            path = prefix + name
            if path.startswith(excludes):
                continue
            if len(snap) >= cap:
                return None
            snap[path] = file_stamp(os.path.join(directory, name))
    return snap


def git_snapshot(root, excludes):
    try:
        out = subprocess.run(["git", "status", "--porcelain", "-uall", "-z"], cwd=root,
                             capture_output=True, env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    except OSError:
        return None
    if out.returncode != 0:
        return None
    snap = {}
    parts = out.stdout.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        st, p = e[:2], e[3:]
        if st[0] in "RC":            # rename/copy: the source path follows; skip it
            i += 1
        if p.replace("\\", "/").startswith(excludes):
            continue
        snap[p] = (st, file_stamp(os.path.join(root, p)))
    return snap


# ---- final-message receipt ----

REPORT_LINE = re.compile(
    r"^\s*(?:(?:[-+*•]|\d+[.)])\s+)?([*`]*)(OUTCOME|FILES|QUESTION|OPTIONS)([*`]*)\s*:\s*(.*)$",
    re.IGNORECASE,
)


def outside_root(path):
    return path == ".." or path.startswith("../") or posixpath.isabs(path) or ntpath.isabs(path)


def project_path(path, root):
    path = path.replace("\\", "/")
    if os.path.isabs(path):
        try:
            rel = os.path.relpath(path, root).replace("\\", "/")
        except ValueError:  # different Windows drives
            return path
        return path if outside_root(rel) else rel
    return posixpath.normpath(path) if path else ""


def parse_report(text, root):
    fields = {}
    for line in text.splitlines():
        match = REPORT_LINE.match(line)
        if not match:
            continue
        wrapper, key, key_end, value = match.groups()
        value = value.strip()
        # Markdown may wrap the key, the key with its colon, or the entire line.
        if wrapper and not key_end:
            if value.startswith(wrapper):
                value = value[len(wrapper):].strip()
            elif value.endswith(wrapper):
                value = value[:-len(wrapper)].strip()
        fields.setdefault(key.lower(), value)

    raw = fields.get("outcome")
    outcome = (raw or "").strip("*`").lower()
    if outcome not in ("done", "blocked", "failed"):
        outcome = None
    options = None
    if outcome == "blocked" and "options" in fields:
        options = [s.strip() for s in fields["options"].split("|") if s.strip()]
    files = None
    if "files" in fields:
        paths = (s.strip().strip("`'\"") for s in fields["files"].split(";"))
        files = [project_path(p, root) for p in paths if p]
        if len(files) == 1 and files[0].lower() in ("none", "-"):
            files = []
    return {
        "outcome": outcome, "outcome_raw": raw,
        "question": fields.get("question") if outcome == "blocked" else None,
        "options": options, "reported_files": files,
    }


def compare_files(root, changed, reported, excludes, in_git):
    if changed is None or reported is None:
        return None, None
    changed, reported = set(changed), set(reported)
    unreported = sorted(changed - reported)
    missing = {p for p in reported - changed if not outside_root(p) and not p.startswith(excludes)}
    if in_git and missing:
        # Check all candidates at once. NUL delimiters keep spaces and quotes literal.
        paths = "\0".join(sorted(missing)) + "\0"
        try:
            out = subprocess.run(["git", "check-ignore", "-z", "--stdin"], cwd=root,
                                 input=paths.encode("utf-8"), capture_output=True)
            if out.returncode == 0:
                missing.difference_update(out.stdout.decode("utf-8", "replace").split("\0"))
        except OSError:
            pass
    return unreported, sorted(missing)


def git_head(root):
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True)
        return out.stdout.strip() if out.returncode == 0 else "none"
    except FileNotFoundError:
        return "none"


def scan_events(path):
    thread_id, service_tier, usage = None, None, {}
    browser = {"node_repl_calls": 0, "node_repl_failed": 0, "runtime_setups": 0, "cua_repl_calls": 0, "preflight": None}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not thread_id and ev.get("type") == "thread.started":
                    thread_id = ev.get("thread_id")
                if service_tier is None and "service_tier" in ev:
                    service_tier = ev["service_tier"]
                if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
                    for k, v in ev["usage"].items():
                        if isinstance(v, int):
                            usage[k] = usage.get(k, 0) + v
                it = ev.get("item") or {}
                if ev.get("type") != "item.completed":
                    continue
                if it.get("type") == "mcp_tool_call" and it.get("server") in ("node_repl", "cua_repl"):
                    if it["server"] == "cua_repl":
                        browser["cua_repl_calls"] += 1
                        continue
                    browser["node_repl_calls"] += 1
                    browser["node_repl_failed"] += it.get("status") == "failed"
                    args = it.get("arguments")
                    code = (args.get("code") if isinstance(args, dict) else args) or ""
                    browser["runtime_setups"] += "setupBrowserRuntime(" in str(code)
                if it.get("type") == "agent_message" and browser["preflight"] is None:
                    m = re.search(r"BROWSER_PREFLIGHT:\s*(OK|FAIL)[^\n]*", it.get("text") or "")
                    if m:
                        browser["preflight"] = m.group(0)[:300]
    except OSError:
        pass
    return thread_id, service_tier, usage or None, browser


def load_sessions(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_session(path, name, session_id):
    sessions = load_sessions(path)
    sessions[name] = {"session_id": session_id, "updated_utc": utcnow()}
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sessions, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description="Run one Codex CLI task with an audit trail.")
    ap.add_argument("--name", required=True)
    ap.add_argument("--effort", required=True, choices=["low", "medium", "high", "xhigh"])
    ap.add_argument("--model")
    ap.add_argument("--network", action="store_true")
    ap.add_argument("--browser", action="store_true",
                    help="let Codex use the user's browser via the Codex Chrome extension; prepends browser_preflight.md")
    ap.add_argument("--approvals", choices=["auto", "never"],
                    help="auto: Auto-review approves or denies sandbox escalations; never: they fail (default: config approvals)")
    ap.add_argument("--sandbox", default="workspace-write", choices=["workspace-write", "danger-full-access"],
                    help="Codex sandbox mode; danger-full-access also lifts the network restriction")
    ap.add_argument("--fast", dest="fast", action="store_true", default=None)
    ap.add_argument("--no-fast", dest="fast", action="store_false")
    ap.add_argument("--auth", choices=["login", "api"],
                    help="login: the stored `codex login`; api: API key from api_key_env (default: config auth)")
    ap.add_argument("--resume", default="")
    ap.add_argument("--continue", dest="cont", action="store_true",
                    help="resume the last session recorded for this --name in this repository")
    ap.add_argument("--wait", type=int, default=0)
    ap.add_argument("--root", default="")
    ap.add_argument("--prompt-file", default="")
    ap.add_argument("--with", dest="extras", action="append", default=[],
                    help="prepend a named extra preamble from the config (e.g. --with style)")
    a = ap.parse_args()

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", a.name):
        die("--name must be a slug [A-Za-z0-9._-], max 64 chars")
    if a.wait < 0:
        die("--wait must be >= 0")
    if a.cont and a.resume:
        die("use either --resume <session_id> or --continue, not both")

    root, in_git = find_root(a.root or os.getcwd())
    cfg = load_config(root)
    if cfg["require_git"] and not in_git:
        die(f"Not a git repository: {root} (set require_git false to allow)")

    allowed = cfg["allowed_models"]
    model = a.model or allowed[0]
    if model not in allowed:
        die(f"Model '{model}' is not permitted (allowed: {', '.join(allowed)})")
    fast = cfg["fast_default"] if a.fast is None else a.fast
    if fast and not cfg["allow_fast"]:
        print("Fast is switched off in the config (allow_fast=false); running without it.", file=sys.stderr)
        fast = False
    approvals = a.approvals or cfg["approvals"]
    if approvals not in ("auto", "never"):
        die(f"approvals must be auto or never, not '{approvals}'")
    if a.browser and not cfg["allow_browser"]:
        die("--browser is switched off in the config (allow_browser=false)")

    auth = a.auth or cfg["auth"]
    if auth not in ("login", "api"):
        die(f"auth must be login or api, not '{auth}'")
    env = dict(os.environ)
    env.pop("CODEX_API_KEY", None)       # login mode must not silently bill an API key
    if auth == "api":
        if cfg["api_key_command"]:
            try:
                out = subprocess.run([os.path.expandvars(c) for c in cfg["api_key_command"]],
                                     capture_output=True, text=True)
            except OSError as e:
                die(f"--auth api: cannot run api_key_command: {e}")
            key = out.stdout.strip() if out.returncode == 0 else ""
            if not key:
                die(f"--auth api: api_key_command printed no key (exit {out.returncode})")
        else:
            key = os.environ.get(cfg["api_key_env"], "").strip()
            if not key:
                die(f"--auth api: environment variable {cfg['api_key_env']} is not set")
        env["CODEX_API_KEY"] = key       # read by `codex exec` for this run only; never written to disk

    codex = find_codex(cfg)
    preamble = os.path.expanduser(cfg["preamble"]) if cfg["preamble"] else os.path.join(HERE, "preamble.md")
    if not os.path.isabs(preamble):
        preamble = os.path.join(root, preamble)
    if not os.path.isfile(preamble):
        die(f"Missing preamble {preamble}")
    contract = os.path.join(HERE, "report_contract.md")
    if not os.path.isfile(contract):
        die(f"Missing report contract {contract}")
    extra_files = []
    if a.browser:
        p = os.path.expanduser(cfg["browser_preamble"]) if cfg["browser_preamble"] else os.path.join(HERE, "browser_preflight.md")
        p = p if os.path.isabs(p) else os.path.join(root, p)
        if not os.path.isfile(p):
            die(f"Missing browser preamble {p}")
        extra_files.append(p)
    for x in a.extras:
        p = cfg["extra_preambles"].get(x)
        if not p:
            die(f"--with {x}: no such entry in extra_preambles")
        p = os.path.expanduser(p)
        p = p if os.path.isabs(p) else os.path.join(root, p)
        if not os.path.isfile(p):
            die(f"Missing extra preamble {p}")
        extra_files.append(p)

    if a.prompt_file:
        if not os.path.isfile(a.prompt_file):
            die(f"Prompt file not found: {a.prompt_file}")
        with open(a.prompt_file, encoding="utf-8") as f:
            user_prompt = f.read()
    elif not sys.stdin.isatty():
        user_prompt = sys.stdin.read()
    else:
        user_prompt = ""
    if not user_prompt.strip():
        die("Empty prompt (use --prompt-file or stdin)")

    runs_dir = cfg["runs_dir"] if os.path.isabs(cfg["runs_dir"]) else os.path.join(root, cfg["runs_dir"])
    sessions_file = os.path.join(runs_dir, "sessions.json")   # --name -> last session id, for --continue
    resume = a.resume
    if a.cont:
        resume = (load_sessions(sessions_file).get(a.name) or {}).get("session_id") or ""
        if not resume:
            die(f"--continue: no earlier session recorded for --name {a.name} in {sessions_file}")

    lock_dir = os.path.expanduser(cfg["lock_dir"]) if cfg["lock_dir"] else os.path.join(os.path.expanduser("~"), ".codex-worker", "locks")
    if not os.path.isabs(lock_dir):
        lock_dir = os.path.join(root, lock_dir)
    slot = acquire_slot(lock_dir, int(cfg["max_concurrent"]), a.wait)
    if not slot:
        die(f"Concurrency limit reached ({cfg['max_concurrent']} Codex runs active). Retry later or use --wait <seconds>.", 75)

    try:
        os.makedirs(runs_dir, exist_ok=True)
        ts = utcnow("%Y%m%dT%H%M%SZ")
        run_dir = os.path.join(runs_dir, f"{ts}_{a.name}")
        n = 1
        while True:
            try:
                os.mkdir(run_dir)
                break
            except FileExistsError:
                n += 1
                run_dir = os.path.join(runs_dir, f"{ts}_{a.name}-{n}")

        with open(os.path.join(run_dir, "prompt.md"), "w", encoding="utf-8", newline="\n") as f:
            for p in [preamble] + extra_files:
                with open(p, encoding="utf-8") as g:
                    f.write(g.read().rstrip("\n") + "\n\n")
            if approvals == "auto":
                f.write(APPROVALS_NOTE + "\n\n")
            f.write(user_prompt.rstrip("\r\n") + "\n\n")
            with open(contract, encoding="utf-8") as g:
                f.write(g.read())

        excludes = (".git/", *cfg["exclude_from_changes"])
        rel_runs = project_path(os.path.realpath(runs_dir), root)
        if not outside_root(rel_runs):
            excludes += (rel_runs + "/",)
        tracking = ("git" if in_git else "scan") if cfg["track_changes"] else "off"

        def snapshot():
            if tracking == "git":
                return git_snapshot(root, excludes)
            if tracking == "scan":
                return scan_snapshot(root, excludes, int(cfg["max_scan_files"]))
            return None

        before = snapshot()
        head_before = git_head(root)
        start = utcnow()
        is_batch = IS_WIN and codex.lower().endswith((".cmd", ".bat"))
        version_cmd = _batch([codex, "--version"]) if is_batch else [codex, "--version"]
        try:
            version = subprocess.run(version_cmd, capture_output=True, text=True).stdout.strip().splitlines()[0]
        except Exception:
            version = "unknown"

        quote = "" if IS_WIN else '"'
        last_path = os.path.join(run_dir, "last_message.md")
        cmd = [codex, "exec"] + (["resume"] if resume else []) + [
            "-m", model,
            "-c", f'model_reasoning_effort={quote}{a.effort}{quote}',
            "-c", f'sandbox_mode={quote}{a.sandbox}{quote}',
            "-c", f'approval_policy={quote}{"on-request" if approvals == "auto" else "never"}{quote}',
        ] + (["-c", f'approvals_reviewer={quote}auto_review{quote}'] if approvals == "auto" else []) + [
            "-c", f'service_tier={quote}{"priority" if fast else "default"}{quote}',
            "-c", f'forced_login_method={quote}{"api" if auth == "api" else "chatgpt"}{quote}',
            "-c", f"sandbox_workspace_write.network_access={'true' if a.network else 'false'}",
            "--json", "-o", last_path,
        ]
        if not resume:
            cmd += ["-C", root]       # `codex exec resume` does not accept -C
        else:
            cmd += [resume]
        cmd += ["-"]
        if is_batch:
            cmd = _batch(cmd)
            cmd_txt = cmd
        else:
            cmd_txt = subprocess.list2cmdline(cmd) if IS_WIN else " ".join(_q(c) for c in cmd)
        with open(os.path.join(run_dir, "command.txt"), "w", encoding="utf-8") as f:
            f.write(cmd_txt + " < prompt.md\n")

        with open(os.path.join(run_dir, "prompt.md"), "rb") as fin, \
                open(os.path.join(run_dir, "events.jsonl"), "wb") as fout, \
                open(os.path.join(run_dir, "stderr.log"), "wb") as ferr:
            try:
                rc = subprocess.run(cmd, cwd=root, env=env, stdin=fin, stdout=fout, stderr=ferr).returncode
            except KeyboardInterrupt:
                rc = 130

        end = utcnow()
        after = snapshot() if before is not None else None
        head_after = git_head(root)
        changed = None
        if before is not None and after is not None:
            changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
        elif tracking != "off":
            tracking = "failed"
        text = ""
        if os.path.isfile(last_path):
            with open(last_path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        report = parse_report(text, root)
        unreported, missing = compare_files(root, changed, report["reported_files"], excludes, in_git)
        thread_id, tier, usage, browser = scan_events(os.path.join(run_dir, "events.jsonl"))
        meta = {
            "name": a.name, "run_dir": run_dir, "cwd": root,
            "start_utc": start, "end_utc": end,
            "codex_bin": codex, "codex_version": version, "model": model,
            "reasoning_effort": a.effort, "sandbox": a.sandbox,
            "approval_policy": "on-request" if approvals == "auto" else "never",
            "approvals_reviewer": "auto_review" if approvals == "auto" else None,
            "network": a.network if a.sandbox == "workspace-write" else "unrestricted (danger-full-access)",
            "extra_preambles": a.extras,
            "browser_mode": a.browser,
            "browser_evidence": browser if a.browser or browser["cua_repl_calls"] or browser["runtime_setups"] else None,
            "fast_mode": "on (service_tier=priority)" if fast else "off (service_tier=default)",
            "service_tier_reported": tier,
            "auth": ("api key (api_key_command)" if cfg["api_key_command"] else f"api key ({cfg['api_key_env']})")
                    if auth == "api" else "codex login",
            "usage": usage,
            "resumed_session_id": resume or None,
            "continued": a.cont,
            "session_id": thread_id or (resume or None),
            "exit_code": rc,
            "git_head_before": head_before, "git_head_after": head_after,
            "git_head_changed": head_before != head_after,
            "changed_files": changed,
            "change_tracking": tracking,
            **report,
            "unreported_changes": unreported,
            "reported_not_detected": missing,
            "command": cmd_txt,
            "wrapper": "codex-worker/codex_task.py",
        }
        with open(os.path.join(run_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)
            f.write("\n")
        if meta["session_id"]:
            save_session(sessions_file, a.name, meta["session_id"])
    finally:
        shutil.rmtree(slot, ignore_errors=True)

    print(f"RUN_DIR: {run_dir}")
    print(f"EXIT_CODE: {rc}")
    print(f"SESSION_ID: {meta['session_id']}")
    outcome = meta["outcome"]
    raw = meta["outcome_raw"]
    print("OUTCOME:", outcome or ("MISSING" if raw is None else f"INVALID ({raw})"))
    if outcome == "blocked":
        print("QUESTION:", meta["question"] or "")
        print("OPTIONS:", json.dumps(meta["options"] or [], ensure_ascii=False))
    for key in ("unreported_changes", "reported_not_detected"):
        if meta[key]:
            print(f"{key.upper()}: {json.dumps(meta[key], ensure_ascii=False)}")
    if meta["browser_evidence"]:
        print(f"BROWSER: {json.dumps(meta['browser_evidence'], ensure_ascii=False)}")
    print("----- LAST MESSAGE -----")
    if text:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    else:
        print(f"(no last message; see {os.path.join(run_dir, 'stderr.log')})")
    sys.exit(rc)


def _q(s):
    return s if re.fullmatch(r"[A-Za-z0-9_./:=@%+-]+", s) else "'" + s.replace("'", "'\\''") + "'"


def _cmdline(args):
    parts = []
    for arg in args:
        if "%" in arg or "!" in arg:
            die("Arguments for codex.cmd/.bat cannot contain % or !; "
                "set codex_bin to codex.exe or the node entry point.")
        if '"' in arg:
            die('Arguments for codex.cmd/.bat cannot contain double quotes.')
        parts.append('"' + arg + '"' if not arg or re.search(r"[ \t&|<>^()]", arg) else arg)
    return " ".join(parts)


def _batch(args):
    # /d skips the cmd.exe AutoRun hook (e.g. conda/mamba init), which can swallow redirected stdin;
    # /s makes cmd strip only the outer quotes and run the rest verbatim
    return f'"{os.environ.get("COMSPEC", "cmd.exe")}" /d /s /c "{_cmdline(args)}"'


if __name__ == "__main__":
    main()
