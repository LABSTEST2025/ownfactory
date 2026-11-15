"""Stand-in for an LLM CLI in tests. Behavior is driven by FACTORY_* env vars.

- planner : proposes tasks `a` and `b` (b depends on a)
- coder   : creates <task-id>.txt
- reviewer: rejects the first attempt of tasks ending in "-a", approves the rest;
            FAKE_ALWAYS_REJECT=1 rejects everything, FAKE_TAMPER=1 edits a tracked file,
            FAKE_ARTEFACT=1 leaves an untracked artefact (like __pycache__).
FAKE_TASK_CHECKS=<cmd> makes the planner give task `a` its own checks.
- phase roles (FACTORY_ARTIFACT set): write the artifact; FAKE_NO_ARTIFACT=1 skips it,
  FAKE_OUTSIDE_DOCS=1 also writes a file outside the docs directory; required markers found in the
  prompt are written too, unless FAKE_NO_MARKERS=1.
- coder on a `final-N` task also writes FIXED (what the tests' final checks look for).
FAKE_TOUCH=<path> makes the coder write that file; FAKE_ALLOW=<path> makes the planner allow task `a`
to change it; FAKE_SUPPRESS=1 makes the coder add a `# noqa`.
FAKE_RATE_LIMIT=<role> makes that role stop like a CLI that hit its provider limit (no result file).
FAKE_PLAN_REVIEWS=<role,…> makes the planner add those reviewers to task `a`.
FAKE_REJECT_ROLE=<role> : only that reviewer role rejects, and only the first attempt.
FAKE_MINOR=1 : approving reviewers add one minor finding (except on followup-N tasks).
- security audit (FACTORY_TASK_KIND=security-audit): writes findings.json (high + needs_validation + rejected)
  and REPORT.md in the output directory named in the prompt; FAKE_AUDIT_BAD=1 writes no findings.json,
  FAKE_AUDIT_TAMPER=1 also edits a tracked file.
FAKE_NO_START=1 : the CLI fails to start (message, exit 1); FAKE_SILENT=1 : exits at once without a word.
FAKE_FORGET_RESULT=1 : works, says so, but writes no result file, unless the prompt is the supervisor's reminder.
FAKE_SLEEP=<seconds> makes every role wait that long before working (to stop or kill its supervisor meanwhile).
FAKE_PROMPT_DIR=<dir> saves (with the argv and the environment variable names) each prompt as <dir>/<task-id>.<role>.txt.
"""

import json
import re
import os
import sys
import time
from pathlib import Path

prompt = sys.stdin.read()
# CLIs like opencode take their working directory from $PWD: it must be the task worktree.
if os.path.realpath(os.environ.get("PWD", "")) != os.path.realpath(os.getcwd()):
    print(f"PWD {os.environ.get('PWD')!r} is not the working directory {os.getcwd()!r}")
    sys.exit(3)
if os.environ.get("FAKE_RATE_LIMIT") == os.environ.get("FACTORY_ROLE"):
    print("You've hit your 5-hour limit · resets 2:30pm (UTC)")
    sys.exit(1)
if os.environ.get("FAKE_NO_START"):
    print("claude did not start within 30 seconds")
    sys.exit(1)
if os.environ.get("FAKE_SILENT"):
    sys.exit(0)
forget = os.environ.get("FAKE_FORGET_RESULT") and "RESULT FILE MISSING" not in prompt
role = os.environ["FACTORY_ROLE"]
task_id = os.environ["FACTORY_TASK_ID"]
artifact = os.environ.get("FACTORY_ARTIFACT")
if os.environ.get("FAKE_PROMPT_DIR"):
    Path(os.environ["FAKE_PROMPT_DIR"], f"{task_id}.{role}.txt").write_text(prompt)
    Path(os.environ["FAKE_PROMPT_DIR"], f"{task_id}.{role}.argv").write_text("\n".join(sys.argv[1:]))
    Path(os.environ["FAKE_PROMPT_DIR"], f"{task_id}.{role}.env").write_text("\n".join(sorted(os.environ)))
if os.environ.get("FAKE_SLEEP"):      # after saving the prompt: a test can read it while the agent runs
    time.sleep(float(os.environ["FAKE_SLEEP"]))
attempt = int(os.environ["FACTORY_ATTEMPT"])
result = Path(os.environ["FACTORY_RESULT_FILE"])

if os.environ.get("FACTORY_TASK_KIND") == "security-audit":
    out = Path(re.search(r"the only place you may write\): `([^`]+)`", prompt).group(1))
    if os.environ.get("FAKE_AUDIT_TAMPER"):
        with open("goal.md", "a") as fh:
            fh.write("tampered\n")
    if not os.environ.get("FAKE_AUDIT_BAD"):
        (out / "findings.json").write_text(json.dumps([
            {"verdict": "confirmed", "fingerprint": "f-high", "title": "path escape", "description": "reads outside root",
             "severity": {"overall_severity": "high"}, "trace": [{"kind": "sink", "file": "a.py", "line": 3}],
             "remediation": {"strategy": "open relative to a dir fd"}},
            {"verdict": "needs_validation", "fingerprint": "f-nv", "title": "fifo blocks", "description": "open blocks",
             "evidence": [{"file": "b.py", "line": 9, "description": "x"}], "validation_plan": {"local": "mkfifo"}},
            {"verdict": "rejected", "fingerprint": "f-rej", "title": "not a bug", "description": "no boundary"},
        ]))
        (out / "REPORT.md").write_text("# Report\n")
    data = {"status": "complete", "summary": "quick audit: 2 records"}
elif artifact and role != "reviewer":
    if not os.environ.get("FAKE_NO_ARTIFACT"):
        Path(artifact).parent.mkdir(parents=True, exist_ok=True)
        markers = "" if os.environ.get("FAKE_NO_MARKERS") else "".join(
            m + "\n" for m in dict.fromkeys(re.findall(r"<!-- factory:[a-z0-9-]+ -->", prompt)))
        Path(artifact).write_text(f"# {task_id} attempt {attempt}\n{markers}")
    if os.environ.get("FAKE_OUTSIDE_DOCS"):
        Path("stray.py").write_text("x = 1\n")
    data = {"status": "done", "summary": f"wrote {artifact}"}
elif role == "planner":
    data = {"status": "done", "summary": "two tasks", "tasks": [
        {"id": "a", "desc": "create a file", "done_when": "file exists", "depends": []},
        {"id": "b", "desc": "create b file", "done_when": "file exists", "depends": ["a"]},
    ]}
    if os.environ.get("FAKE_PLAN_REVIEWS"):
        data["tasks"][0]["reviews"] = os.environ["FAKE_PLAN_REVIEWS"].split(",")
    if os.environ.get("FAKE_ALLOW"):
        data["tasks"][0]["allow_protected"] = [os.environ["FAKE_ALLOW"]]
    if os.environ.get("FAKE_TASK_CHECKS"):
        data["tasks"][0]["checks"] = os.environ["FAKE_TASK_CHECKS"]
elif role == "coder":
    Path(f"{task_id}.txt").write_text(f"{task_id} attempt {attempt}\n")
    if task_id.startswith("final-"):
        Path("FIXED").write_text("fixed\n")
    if os.environ.get("FAKE_TOUCH"):
        Path(os.environ["FAKE_TOUCH"]).parent.mkdir(parents=True, exist_ok=True)
        Path(os.environ["FAKE_TOUCH"]).write_text("check: true\n")
    if os.environ.get("FAKE_SUPPRESS"):
        Path(f"{task_id}.py").write_text("import os\nx = 1  # noqa: E501\n")
    data = {"status": "done", "summary": f"wrote {task_id}.txt"}
else:
    if os.environ.get("FAKE_TAMPER"):
        with open("goal.md", "a") as fh:
            fh.write("tampered\n")
    if os.environ.get("FAKE_ARTEFACT"):
        Path("__pycache__").mkdir(exist_ok=True)
        Path("__pycache__/x.pyc").write_text("x")
    if os.environ.get("FAKE_REJECT_ROLE"):
        reject = role == os.environ["FAKE_REJECT_ROLE"] and attempt == 1
    else:
        reject = os.environ.get("FAKE_ALWAYS_REJECT") or (task_id.endswith("-a") and attempt == 1)
    if reject:
        data = {"verdict": "reject", "summary": "not good enough",
                "findings": [{"severity": "major", "file": f"{task_id}.txt", "issue": "content incomplete", "fix": "redo"}]}
    else:
        data = {"verdict": "approve", "summary": "meets done_when", "findings": []}
        if os.environ.get("FAKE_MINOR") and not task_id.startswith("followup-"):
            data["findings"] = [{"severity": "minor", "file": f"{task_id}.txt:1", "issue": f"{role} nit on {task_id}",
                                 "fix": "tidy"}]

if forget:
    print("all done, checks are green")
    sys.exit(0)
result.write_text(json.dumps(data))
