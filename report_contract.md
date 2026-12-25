--- REPORT FORMAT (fixed; appended by the wrapper) ---

Begin your final message with this block, one field per line, before any other text:

OUTCOME: done | blocked | failed
FILES: <repository-relative paths of the files you created or modified, separated by "; ", or "none">
QUESTION: <only when OUTCOME is blocked: the one question the orchestrator must answer>
OPTIONS: <only when OUTCOME is blocked: the possible answers, separated by " | ">

- done: you finished the assigned task. Use done even when the results are bad or a check found problems, and list those problems in the report.
- blocked: you stopped because you need an answer or an action from the orchestrator before you can go on: an ambiguity that would change the results (a definition, a unit, which file or version to use, sources that disagree), a missing input, or a permission that was denied. Do not guess in these cases. Do not make the changes that depend on the answer, and say what you have already done. The orchestrator will answer and continue this session.
- failed: you could not finish and no answer would help, for example a tool or environment failure. Say what failed.

After the block, write the report the preamble and the task ask for.
