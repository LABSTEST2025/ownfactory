"""Stand-in for an LLM CLI in tests. Behavior is driven by FACTORY_* env vars.

- planner : proposes tasks `a` and `b` (b depends on a)
- coder   : creates <task-id>.txt
- reviewer: rejects the first attempt of tasks ending in "-a", approves the rest;
            FAKE_ALWAYS_REJECT=1 rejects everything, FAKE_TAMPER=1 edits a tracked file,
            FAKE_ARTEFACT=1 leaves an untracked artefact (like __pycache__).
FAKE_TASK_CHECKS=<cmd> makes the planner give task `a` its own checks.
"""

import json
import os
import sys
from pathlib import Path

sys.stdin.read()  # consume the prompt
role = os.environ["FACTORY_ROLE"]
task_id = os.environ["FACTORY_TASK_ID"]
attempt = int(os.environ["FACTORY_ATTEMPT"])
result = Path(os.environ["FACTORY_RESULT_FILE"])

if role == "planner":
    data = {"status": "done", "summary": "two tasks", "tasks": [
        {"id": "a", "desc": "create a file", "done_when": "file exists", "depends": []},
        {"id": "b", "desc": "create b file", "done_when": "file exists", "depends": ["a"]},
    ]}
    if os.environ.get("FAKE_TASK_CHECKS"):
        data["tasks"][0]["checks"] = os.environ["FAKE_TASK_CHECKS"]
elif role == "coder":
    Path(f"{task_id}.txt").write_text(f"{task_id} attempt {attempt}\n")
    data = {"status": "done", "summary": f"wrote {task_id}.txt"}
else:
    if os.environ.get("FAKE_TAMPER"):
        with open("goal.md", "a") as fh:
            fh.write("tampered\n")
    if os.environ.get("FAKE_ARTEFACT"):
        Path("__pycache__").mkdir(exist_ok=True)
        Path("__pycache__/x.pyc").write_text("x")
    reject = os.environ.get("FAKE_ALWAYS_REJECT") or (task_id.endswith("-a") and attempt == 1)
    if reject:
        data = {"verdict": "reject", "summary": "not good enough",
                "findings": [{"severity": "major", "file": f"{task_id}.txt", "issue": "content incomplete", "fix": "redo"}]}
    else:
        data = {"verdict": "approve", "summary": "meets done_when", "findings": []}

result.write_text(json.dumps(data))
