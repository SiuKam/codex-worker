"""Tests for codex_task.py with a fake Codex CLI (no network, no quota).

Run:  python -m unittest discover -s tests -v     (from the project folder)
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WRAPPER = os.path.join(os.path.dirname(HERE), "codex_task.py")
IS_WIN = os.name == "nt"

sys.path.insert(0, os.path.dirname(HERE))
import codex_task  # noqa: E402


class CmdlineTest(unittest.TestCase):
    def test_quoting(self):
        self.assertEqual(codex_task._cmdline(["plain", "with space", r"C:\R&D\proj"]),
                         'plain "with space" "C:\\R&D\\proj"')
        for arg in ("with\ttab", "a|b", "a<b", "a>b", "a^b", "a(b", "a)b"):
            with self.subTest(arg=arg):
                self.assertEqual(codex_task._cmdline([arg]), '"' + arg + '"')

    def test_rejected_characters(self):
        for arg in ("path%name", "path!name", 'with"quote'):
            with self.subTest(arg=arg), self.assertRaises(SystemExit) as exc:
                codex_task._cmdline([arg])
            self.assertEqual(exc.exception.code, 2)


class WrapperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codexworker_")
        self.home = os.path.join(self.tmp, "home")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.home, ".codex-worker"))
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
                       cwd=self.repo, check=True)
        # launcher for the fake CLI
        fake = os.path.join(HERE, "fake_codex.py")
        if IS_WIN:
            self.codex = os.path.join(self.tmp, "codex.cmd")
            with open(self.codex, "w") as f:
                f.write(f'@"{sys.executable}" "{fake}" %*\n')
        else:
            self.codex = os.path.join(self.tmp, "codex")
            with open(self.codex, "w") as f:
                f.write(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
            os.chmod(self.codex, 0o755)
        self.config({})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def config(self, extra):
        cfg = {"codex_bin": self.codex, "lock_dir": os.path.join(self.tmp, "locks")}
        cfg.update(extra)
        with open(os.path.join(self.home, ".codex-worker", "config.json"), "w") as f:
            json.dump(cfg, f)

    def run_wrapper(self, *args, prompt="do the thing", env=None, background=False, wrapper=WRAPPER):
        e = dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        for k in ("CODEX_BIN", "CODEX_API_KEY", "OPENAI_API_KEY", "FAKE_LAST", "FAKE_NO_LAST"):
            e.pop(k, None)
        e.update(env or {})
        cmd = [sys.executable, wrapper, *args]
        if background:
            p = subprocess.Popen(cmd, cwd=self.repo, env=e, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            p.stdin.write(prompt)
            p.stdin.close()
            return p
        return subprocess.run(cmd, cwd=self.repo, env=e, input=prompt, capture_output=True, text=True)

    def meta(self, out):
        rd = [l.split(": ", 1)[1] for l in out.splitlines() if l.startswith("RUN_DIR: ")][0]
        with open(os.path.join(rd, "meta.json"), encoding="utf-8") as f:
            return rd, json.load(f)

    def test_basic_run(self):
        r = self.run_wrapper("--name", "t1", "--effort", "low", prompt="hello WRITE_FILE=out.txt")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("FAKE DONE", r.stdout)
        rd, m = self.meta(r.stdout)
        self.assertEqual(m["model"], "gpt-6.3-astra")
        self.assertEqual(m["session_id"], "fake-thread-0001")
        self.assertEqual(m["fast_mode"], "off (service_tier=default)")
        self.assertEqual(m["changed_files"], ["out.txt"])
        self.assertFalse(m["git_head_changed"])
        with open(os.path.join(rd, "prompt.md"), encoding="utf-8") as f:
            p = f.read()
        self.assertIn("ASSIGNED TASK BELOW", p)
        contract = Path(WRAPPER).with_name("report_contract.md").read_text(encoding="utf-8")
        self.assertTrue(p.endswith("hello WRITE_FILE=out.txt\n\n" + contract))
        self.assertIsNone(m["outcome"])
        self.assertIsNone(m["outcome_raw"])
        self.assertIsNone(m["reported_files"])
        self.assertIsNone(m["unreported_changes"])
        self.assertIsNone(m["reported_not_detected"])
        self.assertIn("OUTCOME: MISSING\n", r.stdout)
        self.assertTrue(os.path.realpath(rd).startswith(os.path.join(os.path.realpath(self.repo), ".codex_runs")))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "locks")), [])

    def test_done(self):
        r = self.run_wrapper("--name", "done", "--effort", "low", prompt="WRITE_FILE=out.txt",
                             env={"FAKE_LAST": "OUTCOME: done\nFILES: `./out.txt`\nQUESTION: ignore\nOPTIONS: a | b"})
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["outcome"], "done")
        self.assertIsNone(m["question"])
        self.assertIsNone(m["options"])
        self.assertEqual(m["change_tracking"], "git")
        self.assertEqual(m["reported_files"], ["out.txt"])
        self.assertEqual(m["unreported_changes"], [])
        self.assertEqual(m["reported_not_detected"], [])
        self.assertIn("SESSION_ID: fake-thread-0001\nOUTCOME: done\n----- LAST MESSAGE", r.stdout)

    def test_blocked(self):
        message = ("- **Outcome:** BlOcKeD\n* `Files`: NONE\n1. **QUESTION**: Which unit?\n"
                   "`OPTIONS: mm | cm| m`\n\nOUTCOME: done\nFILES: other\nQUESTION: other\nOPTIONS: other")
        r = self.run_wrapper("--name", "blocked", "--effort", "low", env={"FAKE_LAST": message})
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["outcome"], "blocked")
        self.assertEqual(m["outcome_raw"], "BlOcKeD")
        self.assertEqual(m["question"], "Which unit?")
        self.assertEqual(m["options"], ["mm", "cm", "m"])
        self.assertEqual(m["reported_files"], [])
        self.assertIn('OUTCOME: blocked\nQUESTION: Which unit?\nOPTIONS: ["mm", "cm", "m"]\n', r.stdout)

    def test_invalid_outcome(self):
        r = self.run_wrapper("--name", "invalid", "--effort", "low",
                             env={"FAKE_LAST": "OUTCOME: Maybe Later\nOUTCOME: done"})
        _, m = self.meta(r.stdout)
        self.assertIsNone(m["outcome"])
        self.assertEqual(m["outcome_raw"], "Maybe Later")
        self.assertIn("OUTCOME: INVALID (Maybe Later)\n", r.stdout)

    def test_markdown_in_question(self):
        message = "`OUTCOME`: blocked\n**FILES:** none\n- **Question**: **Which** version?\nOPTIONS: v1 | v2"
        r = self.run_wrapper("--name", "markdown", "--effort", "low", env={"FAKE_LAST": message})
        _, m = self.meta(r.stdout)
        self.assertEqual(m["question"], "**Which** version?")
        self.assertEqual(m["reported_files"], [])

    def test_missing_or_empty_message(self):
        for env in ({"FAKE_LAST": ""}, {"FAKE_NO_LAST": "1"}):
            with self.subTest(env=env):
                r = self.run_wrapper("--name", "absent", "--effort", "low", env=env)
                _, m = self.meta(r.stdout)
                for key in ("outcome", "outcome_raw", "question", "options", "reported_files",
                            "unreported_changes", "reported_not_detected"):
                    self.assertIsNone(m[key], key)
                self.assertIn("OUTCOME: MISSING\n", r.stdout)

    def test_unreported(self):
        r = self.run_wrapper("--name", "unreported", "--effort", "low", prompt="WRITE_FILE=new.txt",
                             env={"FAKE_LAST": "OUTCOME: failed\nFILES: -", "FAKE_RC": "4"})
        self.assertEqual(r.returncode, 4)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["outcome"], "failed")
        self.assertEqual(m["unreported_changes"], ["new.txt"])
        self.assertIn('UNREPORTED_CHANGES: ["new.txt"]\n', r.stdout)

    def test_reported_not_detected(self):
        self.config({"exclude_from_changes": ["data/"]})
        root = Path(self.repo).resolve()
        (root / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        outside = root.parent / "outside"
        message = (f'OUTCOME: done\nFILES: "{root / "z.txt"}"; `./a\\b.txt`; \'data/raw\'; '
                   f'.codex_runs/log; ignored.tmp; {outside}; ../other')
        r = self.run_wrapper("--name", "missing", "--effort", "low", env={"FAKE_LAST": message})
        _, m = self.meta(r.stdout)
        self.assertEqual(m["reported_files"], ["z.txt", "a/b.txt", "data/raw", ".codex_runs/log",
                                              "ignored.tmp", outside.as_posix(), "../other"])
        self.assertEqual(m["reported_not_detected"], ["a/b.txt", "z.txt"])
        self.assertIn('REPORTED_NOT_DETECTED: ["a/b.txt", "z.txt"]\n', r.stdout)

    def test_non_git_scan(self):
        self.repo = os.path.join(self.tmp, "paper")
        os.makedirs(self.repo)
        self.config({"require_git": False, "runs_dir": "logs/runs", "max_scan_files": 1,
                     "exclude_from_changes": ["cache/"]})
        for folder in ("cache", "nested/.git"):
            path = Path(self.repo, folder)
            path.mkdir(parents=True)
            (path / "ignored").touch()
        r = self.run_wrapper("--name", "scan", "--effort", "low", prompt="WRITE_FILE=paper.md",
                             env={"FAKE_LAST": "OUTCOME: done\nFILES: paper.md"})
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["change_tracking"], "scan")
        self.assertEqual(m["changed_files"], ["paper.md"])
        self.assertEqual(m["unreported_changes"], [])
        self.assertEqual(m["reported_not_detected"], [])

    def test_scan_limit(self):
        self.repo = os.path.join(self.tmp, "paper")
        os.makedirs(self.repo)
        self.config({"require_git": False, "max_scan_files": 1})
        Path(self.repo, "existing").touch()
        r = self.run_wrapper("--name", "limit", "--effort", "low", prompt="WRITE_FILE=second",
                             env={"FAKE_LAST": "OUTCOME: done\nFILES: second"})
        _, m = self.meta(r.stdout)
        self.assertEqual(m["change_tracking"], "failed")
        self.assertIsNone(m["changed_files"])
        self.assertIsNone(m["unreported_changes"])
        self.assertIsNone(m["reported_not_detected"])

    def test_git_status_failure(self):
        # A corrupt alternate index breaks status while rev-parse still finds the worktree.
        index = Path(self.tmp, "bad-index")
        index.write_bytes(b"bad")
        r = self.run_wrapper("--name", "index", "--effort", "low", env={"GIT_INDEX_FILE": str(index)})
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["change_tracking"], "failed")
        self.assertIsNone(m["changed_files"])

    def test_project_preamble_and_merged_extras(self):
        self.config({"extra_preambles": {"figures": "fig.md", "word": "old.md"}})
        project = {"preamble": "custom.md", "extra_preambles": {"word": "new.md"}}
        Path(self.repo, ".codex-worker.json").write_text(json.dumps(project), encoding="utf-8")
        for name in ("custom.md", "fig.md", "new.md"):
            Path(self.repo, name).write_text(name, encoding="utf-8")
        for args in ((), ("--continue",), ("--resume", "abc")):
            with self.subTest(args=args):
                r = self.run_wrapper("--name", "extra", "--effort", "low", "--with", "figures",
                                     "--with", "word", *args)
                self.assertEqual(r.returncode, 0, r.stderr)
                rd, m = self.meta(r.stdout)
                self.assertEqual(m["extra_preambles"], ["figures", "word"])
                prompt = Path(rd, "prompt.md").read_text(encoding="utf-8")
                self.assertTrue(prompt.startswith("custom.md\n\nfig.md\n\nnew.md\n\n"))
                self.assertIn("do the thing\n\n--- REPORT FORMAT", prompt)

    def test_missing_contract(self):
        wrapper = shutil.copy(WRAPPER, self.tmp)
        self.config({"preamble": str(Path(WRAPPER).with_name("preamble.md"))})
        r = self.run_wrapper("--name", "contract", "--effort", "low", wrapper=wrapper)
        self.assertEqual(r.returncode, 2)
        self.assertIn("report_contract.md", r.stderr)

    def test_track_changes_off(self):
        self.config({"track_changes": False})
        r = self.run_wrapper("--name", "t13", "--effort", "low", prompt="hello WRITE_FILE=out.txt")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertIsNone(m["changed_files"])
        self.assertEqual(m["change_tracking"], "off")

    def test_model_policy(self):
        r = self.run_wrapper("--name", "t2", "--effort", "low", "--model", "other-model")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not permitted", r.stderr)

    def test_fast_switch(self):
        r = self.run_wrapper("--name", "t3", "--effort", "low", "--fast")
        _, m = self.meta(r.stdout)
        self.assertEqual(m["fast_mode"], "on (service_tier=priority)")
        self.assertIn('service_tier=priority' if IS_WIN else 'service_tier="priority"', m["command"])
        self.config({"allow_fast": False})
        r = self.run_wrapper("--name", "t3b", "--effort", "low", "--fast")
        _, m = self.meta(r.stdout)
        self.assertEqual(m["fast_mode"], "off (service_tier=default)")

    def test_sandbox_switch(self):
        r = self.run_wrapper("--name", "t3s", "--effort", "low")
        _, m = self.meta(r.stdout)
        self.assertEqual(m["sandbox"], "workspace-write")
        self.assertFalse(m["network"])
        r = self.run_wrapper("--name", "t3t", "--effort", "low", "--sandbox", "danger-full-access")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["sandbox"], "danger-full-access")
        self.assertEqual(m["network"], "unrestricted (danger-full-access)")
        self.assertIn('sandbox_mode=danger-full-access' if IS_WIN else 'sandbox_mode="danger-full-access"', m["command"])
        r = self.run_wrapper("--name", "t3u", "--effort", "low", "--sandbox", "read-only")
        self.assertEqual(r.returncode, 2)

    def test_resume(self):
        r = self.run_wrapper("--name", "t4", "--effort", "medium", "--resume", "abc-123")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["session_id"], "abc-123")
        self.assertIn(" resume ", " " + m["command"] + " ")
        self.assertNotIn(" -C ", m["command"])

    def test_exit_code_passthrough(self):
        r = self.run_wrapper("--name", "t5", "--effort", "low", env={"FAKE_RC": "3"})
        self.assertEqual(r.returncode, 3)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["exit_code"], 3)

    def test_concurrency_and_stale_lock(self):
        self.config({"max_concurrent": 1})
        # a stale slot left by a dead process is reclaimed
        stale = os.path.join(self.tmp, "locks", "slot1.lock")
        os.makedirs(stale)
        with open(os.path.join(stale, "owner.json"), "w") as f:
            json.dump({"pid": 999999}, f)
        busy = self.run_wrapper("--name", "t6", "--effort", "low", env={"FAKE_SLEEP": "4"}, background=True)
        time.sleep(1.5)
        r = self.run_wrapper("--name", "t6b", "--effort", "low")
        self.assertEqual(r.returncode, 75, r.stderr)
        busy.wait(timeout=30)
        err = busy.stderr.read()
        busy.stdout.close()
        busy.stderr.close()
        self.assertEqual(busy.returncode, 0, err)
        r = self.run_wrapper("--name", "t6c", "--effort", "low")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_empty_prompt(self):
        r = self.run_wrapper("--name", "t7", "--effort", "low", prompt="   ")
        self.assertEqual(r.returncode, 2)

    def test_approvals(self):
        r = self.run_wrapper("--name", "t11", "--effort", "low")
        _, m = self.meta(r.stdout)
        self.assertEqual((m["approval_policy"], m["approvals_reviewer"]), ("on-request", "auto_review"))
        self.assertIn("approvals_reviewer=", m["command"])
        with open(os.path.join(m["run_dir"], "prompt.md"), encoding="utf-8") as f:
            self.assertIn("escalated permissions", f.read())
        r = self.run_wrapper("--name", "t11b", "--effort", "low", "--approvals", "never")
        _, m = self.meta(r.stdout)
        self.assertEqual((m["approval_policy"], m["approvals_reviewer"]), ("never", None))
        self.assertNotIn("approvals_reviewer", m["command"])
        self.config({"approvals": "never"})
        r = self.run_wrapper("--name", "t11c", "--effort", "low")
        _, m = self.meta(r.stdout)
        self.assertEqual(m["approval_policy"], "never")

    def test_continue(self):
        r = self.run_wrapper("--name", "t12", "--effort", "low", "--continue")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no earlier session", r.stderr)
        r = self.run_wrapper("--name", "t12", "--effort", "low")
        _, m = self.meta(r.stdout)
        self.assertEqual(m["session_id"], "fake-thread-0001")
        r = self.run_wrapper("--name", "t12", "--effort", "low", "--continue")
        self.assertEqual(r.returncode, 0, r.stderr)
        _, m = self.meta(r.stdout)
        self.assertTrue(m["continued"])
        self.assertEqual(m["resumed_session_id"], "fake-thread-0001")
        self.assertIn(" resume ", " " + m["command"] + " ")
        r = self.run_wrapper("--name", "t12", "--effort", "low", "--continue", "--resume", "x")
        self.assertEqual(r.returncode, 2)

    def test_browser(self):
        r = self.run_wrapper("--name", "t10", "--effort", "low")
        _, m = self.meta(r.stdout)
        self.assertFalse(m["browser_mode"])
        self.assertIsNone(m["browser_evidence"])
        r = self.run_wrapper("--name", "t10b", "--effort", "low", "--browser")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("BROWSER: ", r.stdout)
        rd, m = self.meta(r.stdout)
        with open(os.path.join(rd, "prompt.md"), encoding="utf-8") as f:
            p = f.read()
        self.assertLess(p.index("ASSIGNED TASK BELOW"), p.index("Browser preflight"))
        self.assertTrue(m["browser_mode"])
        self.assertFalse(m["network"])
        self.assertEqual(m["browser_evidence"], {
            "node_repl_calls": 1, "node_repl_failed": 0, "runtime_setups": 1, "cua_repl_calls": 0,
            "preflight": "BROWSER_PREFLIGHT: OK browser=Chrome profile=Default"})
        self.config({"allow_browser": False})
        r = self.run_wrapper("--name", "t10c", "--effort", "low", "--browser")
        self.assertEqual(r.returncode, 2)
        self.assertIn("allow_browser", r.stderr)

    def test_auth_api(self):
        r = self.run_wrapper("--name", "t8", "--effort", "low", "--auth", "api")
        self.assertEqual(r.returncode, 2)
        self.assertIn("OPENAI_API_KEY is not set", r.stderr)
        r = self.run_wrapper("--name", "t8b", "--effort", "low", "--auth", "api",
                             env={"OPENAI_API_KEY": "sk-test-secret"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("auth=api", r.stdout)
        rd, m = self.meta(r.stdout)
        self.assertEqual(m["auth"], "api key (OPENAI_API_KEY)")
        self.assertEqual(m["usage"], {"input_tokens": 100, "output_tokens": 7})
        for fn in os.listdir(rd):
            with open(os.path.join(rd, fn), encoding="utf-8", errors="replace") as f:
                self.assertNotIn("sk-test-secret", f.read(), fn)

    def test_auth_api_key_command(self):
        self.config({"api_key_command": [sys.executable, "-c", "print('sk-from-command')"]})
        r = self.run_wrapper("--name", "t14", "--effort", "low", "--auth", "api")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("auth=api", r.stdout)
        rd, m = self.meta(r.stdout)
        self.assertEqual(m["auth"], "api key (api_key_command)")
        self.assertIn("forced_login_method=", m["command"])
        for fn in os.listdir(rd):
            with open(os.path.join(rd, fn), encoding="utf-8", errors="replace") as f:
                self.assertNotIn("sk-from-command", f.read(), fn)
        self.config({"api_key_command": [sys.executable, "-c", "import sys; sys.exit(1)"]})
        r = self.run_wrapper("--name", "t14b", "--effort", "low", "--auth", "api")
        self.assertEqual(r.returncode, 2)

    def test_auth_login_strips_api_key(self):
        r = self.run_wrapper("--name", "t9", "--effort", "low", env={"CODEX_API_KEY": "sk-stray"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("auth=login", r.stdout)
        _, m = self.meta(r.stdout)
        self.assertEqual(m["auth"], "codex login")
        self.config({"auth": "api", "api_key_env": "MY_KEY"})
        r = self.run_wrapper("--name", "t9b", "--effort", "low", env={"MY_KEY": "k"})
        self.assertIn("auth=api", r.stdout)
        r = self.run_wrapper("--name", "t9c", "--effort", "low", "--auth", "login", env={"MY_KEY": "k"})
        self.assertIn("auth=login", r.stdout)


if __name__ == "__main__":
    unittest.main()
