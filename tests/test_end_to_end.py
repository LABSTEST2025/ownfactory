"""Full run on a throwaway git repo with a fake agent CLI (no LLM involved)."""

import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from factory import cli, config, errors, gitops, project, tasks
from factory.layout import Layout
from factory.state import Blackboard
from factory.supervisor import Supervisor

FAKE = Path(__file__).parent / "fake_agent.py"


def sh(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        sh(self.repo, "init", "-q", "-b", "main")
        (self.repo / "goal.md").write_text("# Goal\nCreate two files.\n")
        sh(self.repo, "add", ".")
        sh(self.repo, "commit", "-qm", "goal")
        # Config: defaults with the fake agent as the only provider.
        cfg_dir = self.tmp / "cfg"
        shutil.copytree(config.DEFAULTS_DIR, cfg_dir)
        text = (cfg_dir / "factory.toml").read_text()
        text = text.replace('\nchecks = ""', '\nchecks = "ls *.txt && mkdir -p build && touch build/out"')
        text = text.replace('provider = "claude"', 'provider = "fake"')
        text += f'\n[providers.fake]\ncommand = ["{sys.executable}", "{FAKE}"]\nskills_flag = "--skill"\n'
        text = text.replace("[security_audit]\nenabled = true", "[security_audit]\nenabled = false")   # see audit tests
        (cfg_dir / "factory.toml").write_text(text)
        self.cfg_path = cfg_dir / "factory.toml"
        self.quiet = mock.patch("builtins.print")
        self.quiet.start()

    def tearDown(self):
        self.quiet.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sup(self, role):
        return Supervisor(self.repo, role, f"{role}-1", log=lambda m: None)

    def state(self):
        return Blackboard(Layout(self.repo).state).read()

    def status(self, tid):
        return tasks.get(self.state(), tid)["status"]

    def errors(self, **match):
        return [e for e in errors.load_all(Layout(self.repo).errors) if all(e.get(k) == v for k, v in match.items())]

    def test_full_pipeline_with_rejection_and_human_gate(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        planner, coder, reviewer = self.sup("planner"), self.sup("coder"), self.sup("reviewer")

        self.assertTrue(planner.run_once())
        self.assertEqual(self.status("P1"), tasks.TO_REVIEW)
        self.assertTrue(reviewer.run_once())
        self.assertEqual(self.status("P1"), tasks.MERGED)
        self.assertFalse(coder.run_once())          # manual gate: no code task yet
        self.assertEqual([t["id"] for t in tasks.pending_gates(self.state())], ["P1"])

        self.assertEqual(project.proceed(self.repo, "P1"), ["P1-a", "P1-b"])
        self.assertTrue(coder.run_once())           # P1-a
        self.assertFalse(coder.run_once())          # P1-b waits for P1-a
        self.assertTrue(reviewer.run_once())        # first attempt rejected
        a = tasks.get(self.state(), "P1-a")
        self.assertEqual((a["status"], a["attempt"]), (tasks.TODO, 1))
        self.assertIn("content incomplete", a["feedback"][-1]["reason"])

        self.assertTrue(coder.run_once())           # P1-a attempt 2
        self.assertTrue(reviewer.run_once())
        self.assertEqual(self.status("P1-a"), tasks.MERGED)
        self.assertTrue(coder.run_once())           # P1-b
        self.assertTrue(reviewer.run_once())
        self.assertTrue(tasks.goal_complete(self.state()))

        integ = Layout(self.repo).integration_wt
        self.assertEqual((integ / "P1-a.txt").read_text(), "P1-a attempt 2\n")
        self.assertTrue((integ / "P1-b.txt").exists())
        self.assertFalse((integ / ".factory-result.json").exists())
        self.assertFalse((integ / "build").exists())   # checks artefacts never committed
        self.assertEqual(self.errors(), [])              # a reviewer rejection is not an error

    def test_reviewer_rejecting_forever_blocks_the_task(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, {"FAKE_ALWAYS_REJECT": "1"}):
            planner, reviewer = self.sup("planner"), self.sup("reviewer")
            for _ in range(3):
                planner.run_once()
                reviewer.run_once()
        self.assertEqual(self.status("P1"), tasks.BLOCKED)
        project.unblock(self.repo, "P1", "clarified the spec")
        self.assertEqual(self.status("P1"), tasks.TODO)

    def test_reviewer_tampering_is_discarded_and_verdict_ignored(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.sup("planner").run_once()
        with mock.patch.dict(os.environ, {"FAKE_TAMPER": "1"}):
            self.sup("reviewer").run_once()
        p1 = tasks.get(self.state(), "P1")
        self.assertEqual((p1["status"], p1["review_failures"]), (tasks.TO_REVIEW, 1))
        self.assertNotIn("tampered", (Layout(self.repo).task_wt("P1") / "goal.md").read_text())

    def test_reviewer_untracked_artefacts_are_not_tampering(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.sup("planner").run_once()
        with mock.patch.dict(os.environ, {"FAKE_ARTEFACT": "1"}):
            self.sup("reviewer").run_once()
        self.assertEqual(self.status("P1"), tasks.MERGED)
        self.assertFalse((Layout(self.repo).task_wt("P1") / "__pycache__").exists())

    def test_merged_worktree_is_removed_but_its_branch_kept(self):
        self.start_code()
        lay = Layout(self.repo)
        self.assertFalse(lay.task_wt("P1").exists())                       # plan merged: worktree gone
        self.assertTrue(gitops.branch_exists(self.repo, lay.task_branch("P1")))
        self.assertNotIn(str(lay.task_wt("P1")), gitops.git(self.repo, "worktree", "list").stdout)

    def test_merged_worktrees_can_be_kept(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(
            "keep_merged_worktrees = false", "keep_merged_worktrees = true", 1))
        self.start_code()
        self.assertTrue(Layout(self.repo).task_wt("P1").exists())

    def test_blocked_by_invalid_reviews_records_why(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.sup("planner").run_once()
        with mock.patch.dict(os.environ, {"FAKE_TAMPER": "1"}):
            for _ in range(3):
                self.sup("reviewer").run_once()
        p1 = tasks.get(self.state(), "P1")
        self.assertEqual(p1["status"], tasks.BLOCKED)
        self.assertIn("revue invalide 3 fois", p1["feedback"][-1]["reason"])
        self.assertEqual(len(self.errors(kind="invalid_review", task="P1")), 3)

    def test_task_checks_replace_global_checks(self):
        cfg = self.cfg_path.read_text().replace('checks = "ls *.txt && mkdir -p build && touch build/out"',
                                                'checks = "test -f never-there"')
        self.cfg_path.write_text(cfg)
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, {"FAKE_TASK_CHECKS": "test -f P1-a.txt"}):
            self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        self.assertIn("test -f P1-a.txt", project.status_text(self.repo))   # surfaced at the human gate
        project.proceed(self.repo, "P1")
        coder, reviewer = self.sup("coder"), self.sup("reviewer")
        coder.run_once()
        self.assertEqual(self.status("P1-a"), tasks.TO_REVIEW)             # own checks pass
        reviewer.run_once()
        reviewer.run_once()                                                 # first attempt rejected by fake reviewer
        coder.run_once()
        reviewer.run_once()
        self.assertEqual(self.status("P1-a"), tasks.MERGED)
        coder.run_once()                                                    # P1-b: global checks fail
        b = tasks.get(self.state(), "P1-b")
        self.assertEqual(b["status"], tasks.TODO)
        self.assertIn("test -f never-there", b["feedback"][-1]["reason"])
        [err] = self.errors(kind="checks_failed")
        self.assertEqual((err["task"], err["family"], err["attempt"]), ("P1-b", "projet", 1))
        self.assertTrue(Path(err["log"]).is_file())       # points to the agent's log

    def test_supervisor_crash_is_recorded_and_task_handed_back(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.sup("planner").run_once()
        reviewer = self.sup("reviewer")
        with mock.patch.object(gitops, "diff_since", side_effect=RuntimeError("boom")):
            self.assertTrue(reviewer.run_once())
        self.assertTrue(reviewer.crashed)
        p1 = tasks.get(self.state(), "P1")
        self.assertEqual((p1["status"], p1["review_failures"]), (tasks.TO_REVIEW, 1))
        [err] = self.errors(kind="supervisor_crash")
        self.assertEqual((err["task"], err["family"]), ("P1", "factory"))
        self.assertIn("RuntimeError: boom", err["traceback"])
        self.assertTrue(reviewer.run_once())              # next round works normally
        self.assertEqual(self.status("P1"), tasks.MERGED)

    def test_crash_with_no_task_held_does_not_spin(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        sup = self.sup("planner")
        with mock.patch.object(tasks, "release_expired", side_effect=ValueError("state")):
            self.assertFalse(sup.run_once())              # caller will sleep
        self.assertTrue(sup.crashed)
        self.assertEqual(self.status("P1"), tasks.TODO)
        self.assertEqual(len(self.errors(kind="supervisor_crash")), 1)

    def test_missing_agent_cli_is_recorded(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(f'command = ["{sys.executable}", "{FAKE}"]',
                                                                  'command = ["no-such-agent-cli"]'))
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with self.assertRaises(SystemExit):
            self.sup("planner").run_once()
        self.assertEqual(self.status("P1"), tasks.TODO)
        [err] = self.errors(kind="provider_unavailable")
        self.assertEqual(err["family"], "environnement")

    def test_errors_command_filters(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        errors.record(Layout(self.repo).errors, "timeout", task_id="P1", attempt=1, agent_id="x", message="slow")
        errors.record(Layout(self.repo).errors, "checks_failed", task_id="P1-a", attempt=1, agent_id="x", message="red")
        out = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.assertEqual(cli.main(["--root", str(self.repo), "errors", "--family", "projet"]), 0)
            status = project.status_text(self.repo)
        text = "\n".join(out)
        self.assertIn("checks_failed", text)
        self.assertNotIn("timeout", text)
        self.assertIn("2 erreur(s) enregistrée(s)", status)

    def branches(self):
        out = subprocess.run(["git", "branch", "--format=%(refname:short)"], cwd=self.repo,
                             capture_output=True, text=True, check=True).stdout
        return sorted(out.split())

    def run_to_completion(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        planner, coder, reviewer = self.sup("planner"), self.sup("coder"), self.sup("reviewer")
        planner.run_once()
        reviewer.run_once()
        project.proceed(self.repo, "P1")
        for _ in range(10):
            if tasks.goal_complete(self.state()):
                return
            reviewer.run_once() or coder.run_once()
        self.fail("run not complete")

    def test_clean_after_merge_archives_and_allows_new_run(self):
        self.run_to_completion()
        self.assertIn("factory clean", project.status_text(self.repo))
        with self.assertRaises(project.ProjectError):               # integration not merged yet
            project.clean(self.repo, integration=True)
        self.assertTrue(Layout(self.repo).dir.exists())             # refused before touching anything
        sh(self.repo, "merge", "--ff-only", "factory/integration")
        report = project.clean(self.repo, integration=True)
        self.assertEqual(self.branches(), ["main"])
        self.assertFalse(Layout(self.repo).dir.exists())
        [archive] = (self.repo / ".factory-runs").iterdir()
        self.assertTrue((archive / "state.json").is_file())
        self.assertTrue(any((archive / "logs").iterdir()))
        self.assertIn("worktree supprimé : _integration", report)
        out = subprocess.run(["git", "worktree", "list"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.repo,
                                        capture_output=True, text=True).stdout,
                         "")   # archive is git-ignored; the env template stays in .factory/ (FE-009)
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])          # a new run can start

    def test_clean_keeps_integration_branch_by_default(self):
        self.run_to_completion()
        project.clean(self.repo)
        self.assertEqual(self.branches(), ["factory/integration", "main"])

    def test_clean_refuses_unfinished_run_unless_forced(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        project.proceed(self.repo, "P1")
        self.sup("coder").run_once()                                # P1-a has unmerged work
        with self.assertRaises(project.ProjectError) as cm:
            project.clean(self.repo)
        self.assertIn("P1-a (TO_REVIEW)", str(cm.exception))
        report = project.clean(self.repo, force=True)
        self.assertIn("branche supprimée : factory/task/P1-a  ⚠ travail non mergé abandonné", report)
        self.assertIn("branche supprimée : factory/task/P1", report)   # merged plan: no warning
        self.assertEqual(self.branches(), ["factory/integration", "main"])

    # ---- integration and final checks ---------------------------------------

    def set_factory(self, **values):
        text = self.cfg_path.read_text()
        for key, value in values.items():
            line = f'{key} = "{value}"'
            text, n = re.subn(rf"^{key} = .*$", line, text, count=1, flags=re.M)
            if not n:
                text = text.replace("[factory]\n", f"[factory]\n{line}\n", 1)
        self.cfg_path.write_text(text)

    def test_merge_breaking_the_integration_is_undone_and_sent_back(self):
        self.set_factory(integration_checks="test ! -f P1-b.txt")      # P1-b is incompatible once merged
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        planner, coder, reviewer = self.sup("planner"), self.sup("coder"), self.sup("reviewer")
        planner.run_once()
        reviewer.run_once()
        project.proceed(self.repo, "P1")
        for _ in range(4):                                             # P1-a: reject, retry, merge
            reviewer.run_once() or coder.run_once()
        self.assertEqual(self.status("P1-a"), tasks.MERGED)
        integ = Layout(self.repo).integration_wt
        head = gitops.head(integ)
        coder.run_once()                                               # P1-b passes its own checks
        self.assertEqual(self.status("P1-b"), tasks.TO_REVIEW)
        reviewer.run_once()                                            # approved, merged, then undone
        b = tasks.get(self.state(), "P1-b")
        self.assertEqual((b["status"], b["attempt"]), (tasks.TODO, 1))
        self.assertIn("merge annulé", b["feedback"][-1]["reason"])
        self.assertEqual(gitops.head(integ), head)
        self.assertFalse((integ / "P1-b.txt").exists())
        self.assertTrue(gitops.is_clean(integ))
        [err] = self.errors(kind="integration_failed")
        self.assertEqual((err["task"], err["family"]), ("P1-b", "projet"))

    def test_failing_final_checks_create_a_fix_task_until_they_pass(self):
        self.set_factory(final_checks="test -f FIXED")
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        planner, coder, reviewer = self.sup("planner"), self.sup("coder"), self.sup("reviewer")
        planner.run_once()
        reviewer.run_once()
        project.proceed(self.repo, "P1")
        for _ in range(8):
            if tasks.all_merged(self.state()):
                break
            reviewer.run_once() or coder.run_once()
        self.assertTrue(tasks.all_merged(self.state()))
        self.assertFalse(tasks.goal_complete(self.state()))           # final checks not run yet
        self.assertIn("checks finaux en attente", project.status_text(self.repo))
        self.assertTrue(coder.run_once())                             # any supervisor runs them: they fail
        fix = tasks.get(self.state(), "final-1")
        self.assertEqual((fix["kind"], fix["checks"]), ("code", "test -f FIXED"))
        self.assertEqual(len(self.errors(kind="final_checks_failed")), 1)
        coder.run_once()
        reviewer.run_once()
        self.assertEqual(self.status("final-1"), tasks.MERGED)
        self.assertTrue(reviewer.run_once())                          # final checks again: pass
        self.assertTrue(tasks.goal_complete(self.state()))
        self.assertEqual(self.state()["final"]["status"], tasks.PASSED)

    def test_init_requires_mechanical_checks_unless_waived(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(
            'checks = "ls *.txt && mkdir -p build && touch build/out"', 'checks = ""'))
        with self.assertRaises(project.ProjectError) as cm:
            project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.assertIn("--no-checks", str(cm.exception))
        self.assertFalse(Layout(self.repo).dir.exists())
        project.init(self.repo, "goal.md", self.cfg_path, phases=[], allow_no_checks=True)

    def test_doer_is_told_to_run_the_checks_itself(self):
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        project.proceed(self.repo, "P1")
        with mock.patch.dict(os.environ, {"FAKE_PROMPT_DIR": str(prompts)}):
            self.sup("coder").run_once()
        text = (prompts / "P1-a.coder.txt").read_text()
        self.assertIn("Before writing the result file, run `ls *.txt && mkdir -p build && touch build/out` yourself", text)
        self.assertIn("runs on the integration branch", text)

    # ---- anti-gaming: protected paths, suppressions, formatting --------------

    def start_code(self, env=None):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, env or {}):
            self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        project.proceed(self.repo, "P1")

    def test_protected_file_change_is_rejected_unless_the_plan_allows_it(self):
        self.start_code()
        with mock.patch.dict(os.environ, {"FAKE_TOUCH": "Makefile"}):
            self.sup("coder").run_once()
        a = tasks.get(self.state(), "P1-a")
        self.assertEqual(a["status"], tasks.TODO)
        self.assertIn("Makefile", a["feedback"][-1]["reason"])
        [err] = self.errors(kind="protected_path")
        self.assertEqual(err["family"], "agent")

    def test_committed_install_directory_is_rejected(self):
        self.start_code()
        with mock.patch.dict(os.environ, {"FAKE_TOUCH": "node_modules/left-pad/index.js"}):
            self.sup("coder").run_once()
        a = tasks.get(self.state(), "P1-a")
        self.assertEqual(a["status"], tasks.TODO)
        self.assertIn("node_modules/left-pad/index.js", a["feedback"][-1]["reason"])
        self.assertEqual(len(self.errors(kind="environment_path")), 1)

    def test_plan_can_allow_a_protected_file_and_the_gate_shows_it(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, {"FAKE_ALLOW": "Makefile"}):
            self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        self.assertIn("pourra modifier des fichiers protégés : Makefile", project.status_text(self.repo))
        project.proceed(self.repo, "P1")
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_TOUCH": "Makefile", "FAKE_PROMPT_DIR": str(prompts)}):
            self.sup("coder").run_once()
        self.assertEqual(self.status("P1-a"), tasks.TO_REVIEW)
        self.assertIn("Your task may change only these of them: `Makefile`", (prompts / "P1-a.coder.txt").read_text())

    def test_added_suppression_is_shown_to_the_reviewer(self):
        self.start_code()
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_SUPPRESS": "1", "FAKE_PROMPT_DIR": str(prompts)}):
            self.sup("coder").run_once()
            a = tasks.get(self.state(), "P1-a")
            self.assertEqual(a["status"], tasks.TO_REVIEW)
            self.assertEqual([(x["file"], x["line"], x["marker"]) for x in a["suppressions"]], [("P1-a.py", 2, "noqa")])
            self.sup("reviewer").run_once()
        text = (prompts / "P1-a.reviewer.txt").read_text()
        self.assertIn("Suppressions added by this task", text)
        self.assertIn("`P1-a.py:2` [noqa]", text)

    def test_suppressions_can_be_rejected_outright(self):
        self.set_factory(suppressions="reject")
        self.start_code()
        with mock.patch.dict(os.environ, {"FAKE_SUPPRESS": "1"}):
            self.sup("coder").run_once()
        a = tasks.get(self.state(), "P1-a")
        self.assertEqual(a["status"], tasks.TODO)
        self.assertIn("# noqa", a["feedback"][-1]["reason"])
        self.assertEqual(len(self.errors(kind="suppression_added")), 1)

    def test_format_is_applied_before_commit(self):
        self.set_factory(format="sed -i s/attempt/ATTEMPT/ *.txt")
        self.start_code()
        self.sup("coder").run_once()
        wt = Layout(self.repo).task_wt("P1-a")
        out = subprocess.run(["git", "show", "HEAD:P1-a.txt"], cwd=wt, capture_output=True, text=True).stdout
        self.assertEqual(out, "P1-a ATTEMPT 1\n")

    # ---- secrets and review chains ---------------------------------------------

    def test_secrets_reach_neither_agents_nor_checks(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(
            '\nchecks = "ls *.txt', '\nchecks = "test -z \\"$OPENROUTER_API_KEY$GH_TOKEN\\" && ls *.txt', 1))
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        secrets = {"OPENROUTER_API_KEY": "sk-or", "GH_TOKEN": "ghp", "ANTHROPIC_API_KEY": "sk-ant",
                   "FAKE_PROMPT_DIR": str(prompts)}
        with mock.patch.dict(os.environ, secrets):
            self.start_code()
            self.sup("coder").run_once()
        self.assertEqual(self.status("P1-a"), tasks.TO_REVIEW)             # checks saw no secret
        names = (prompts / "P1-a.coder.env").read_text().split()
        self.assertNotIn("OPENROUTER_API_KEY", names)
        self.assertNotIn("GH_TOKEN", names)
        self.assertNotIn("ANTHROPIC_API_KEY", names)                         # the fake provider allows none
        self.assertIn("FACTORY_TASK_ID", names)

    def test_project_env_file_feeds_the_supervisor_only(self):
        (self.repo / ".env").write_text("OPENROUTER_API_KEY=from-file\nGH_TOKEN=from-file\n")
        self.cfg_path.write_text(self.cfg_path.read_text().replace(
            '\nchecks = "ls *.txt', '\nchecks = "test -z \\"$OPENROUTER_API_KEY$GH_TOKEN\\" && ls *.txt', 1).replace(
            'contract = "contracts/reviewer.md"\ntimeout_minutes = 45',
            'contract = "contracts/reviewer.md"\ntimeout_minutes = 45\n'
            'inputs = { code = ["echo key=$OPENROUTER_API_KEY"] }\ninputs_env_allow = ["OPENROUTER_API_KEY"]', 1))
        text = self.cfg_path.read_text().replace('skills_flag = "--skill"\n',
                                                 'skills_flag = "--skill"\ndeny_read_args = ["--deny", "{path}"]\n')
        self.cfg_path.write_text(text)
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_PROMPT_DIR": str(prompts), "FAKE_REJECT_ROLE": "nobody",
                                          "GH_TOKEN": "from-shell"}):
            os.environ.pop("OPENROUTER_API_KEY", None)
            self.start_code()
            self.assertEqual(os.environ["GH_TOKEN"], "from-shell")            # the shell wins over .env
            self.sup("coder").run_once()
            self.sup("reviewer").run_once()
        self.assertEqual(self.status("P1-a"), tasks.MERGED)                    # checks saw no secret
        self.assertNotIn("OPENROUTER_API_KEY", (prompts / "P1-a.coder.env").read_text().split())
        self.assertIn("key=from-file", (prompts / "P1-a.reviewer.txt").read_text())   # review tool got it
        argv = (prompts / "P1-a.coder.argv").read_text().splitlines()
        self.assertEqual(argv[-2:], ["--deny", str((self.repo / ".env").resolve())])
        self.assertIn("/.env", (self.repo / ".git" / "info" / "exclude").read_text().splitlines())
        self.assertFalse((self.repo / ".env.example").exists())      # never left untracked in the checkout
        self.assertTrue((Layout(self.repo).dir / "env.example").is_file())
        self.assertIn(".env", config.load(Layout(self.repo).config).protected)

    def test_init_refuses_a_tracked_env_file(self):
        (self.repo / ".env").write_text("A=1\n")
        sh(self.repo, "add", ".env")
        sh(self.repo, "commit", "-qm", "oops")
        with self.assertRaisesRegex(project.ProjectError, "suivi par git"):
            project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.assertFalse(Layout(self.repo).dir.exists())

    def test_minor_findings_are_listed_and_can_become_a_followup_task(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(
            '\nfinal_checks = ""', '\nfinal_checks = "ls *.txt"', 1))
        self.add_security_reviewer()
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_MINOR": "1", "FAKE_PROMPT_DIR": str(prompts)}):
            self.start_code()
            coder, reviewer, security = self.sup("coder"), self.sup("reviewer"), self.sup("security")
            for _ in range(12):
                if not any(sup.run_once() for sup in (coder, reviewer, security)):
                    break
            self.assertTrue(tasks.goal_complete(self.state()))
            found = tasks.minor_findings(self.state())
            # P1-a was rejected once: only the approvals of its merged attempt count; P1 (plan) has one too
            self.assertEqual([(f["task"], f["role"]) for f in found],
                             [("P1", "reviewer"), ("P1-a", "reviewer"), ("P1-a", "security"),
                              ("P1-b", "reviewer"), ("P1-b", "security")])
            self.assertEqual([f["n"] for f in found], [1, 2, 3, 4, 5])
            self.assertIn("5 remarque(s) ouverte(s)", project.status_text(self.repo))
            self.assertIn("security nit on P1-b", project.findings_text(self.repo))

            self.assertEqual(project.followup(self.repo, [3, 5], "keep it small"), "followup-1")
            with self.assertRaisesRegex(tasks.TransitionError, "#3 déjà confiée à followup-1"):
                project.followup(self.repo, [3])
            with self.assertRaisesRegex(tasks.TransitionError, "inconnue"):
                project.followup(self.repo, [99])
            s = self.state()
            self.assertFalse(tasks.goal_complete(s))                            # reopened, final checks pending again
            self.assertEqual(s["final"]["status"], tasks.PENDING)
            t = tasks.get(s, "followup-1")
            self.assertIn("security nit on P1-a", t["desc"])
            self.assertIn("keep it small", t["desc"])
            self.assertEqual(tasks.review_chain(t, config.load(Layout(self.repo).config).reviews),
                             ["reviewer", "security"])
            open_lines = [l for l in project.findings_text(self.repo, open_only=True).splitlines() if l.startswith("#")]
            self.assertEqual([l.split()[0] for l in open_lines], ["#1", "#2", "#4"])
            with self.assertRaisesRegex(tasks.TransitionError, "raison"):
                project.dismiss(self.repo, [1], " ")
            project.dismiss(self.repo, [1, 2], "duplicate of #4")
            with self.assertRaisesRegex(tasks.TransitionError, "#2 déjà écartée"):
                project.followup(self.repo, [2])
            with self.assertRaisesRegex(tasks.TransitionError, "#3 déjà confiée"):
                project.dismiss(self.repo, [3], "x")
            self.assertIn("✗ écartée : duplicate of #4", project.findings_text(self.repo))
            self.assertNotIn("#1 ", project.findings_text(self.repo, open_only=True))
            self.assertIn("1 remarque(s) ouverte(s)", project.status_text(self.repo))      # only #4 left open
            self.assertEqual(cli.main(["--root", str(self.repo), "findings", "--dismiss", "4"]), 2)   # no --note
            self.assertTrue(tasks.is_open(tasks.minor_findings(self.state())[3]))
            for _ in range(8):
                if not any(sup.run_once() for sup in (coder, reviewer, security)):
                    break
        self.assertEqual(self.status("followup-1"), tasks.MERGED)
        self.assertTrue(tasks.goal_complete(self.state()))
        self.assertIn("so list them even when approving", (prompts / "P1-a.reviewer.txt").read_text())

    # ---- final security audit -------------------------------------------------

    def enable_audit(self, extra=""):
        text = self.cfg_path.read_text().replace("[security_audit]\nenabled = false", "[security_audit]\nenabled = true")
        text = text.replace('\nfinal_checks = ""', '\nfinal_checks = "ls *.txt"', 1)
        text = re.sub(r"validate = \[[^\]]*\]", 'validate = ["test -s {out}/findings.json && test -f {out}/REPORT.md"]'
                      + extra, text, count=1)
        self.cfg_path.write_text(text)

    def run_all(self, env=None, rounds=12):
        sups = [self.sup(r) for r in ("coder", "reviewer", "security-auditor")]
        with mock.patch.dict(os.environ, env or {}):
            for _ in range(rounds):
                if not any(sup.run_once() for sup in sups):
                    return

    def test_audit_runs_after_final_checks_and_waits_for_the_human(self):
        self.enable_audit('\ninputs = ["echo tool-lead $OPENROUTER_API_KEY$GH_TOKEN"]\ninputs_env_allow = ["OPENROUTER_API_KEY"]')
        prompts_dir = self.tmp / "prompts"
        prompts_dir.mkdir()
        env = {"FAKE_PROMPT_DIR": str(prompts_dir), "OPENROUTER_API_KEY": "sk-or", "GH_TOKEN": "ghp"}
        self.start_code()
        self.assertFalse(self.sup("security-auditor").run_once())         # nothing merged yet: no audit
        self.run_all(env)
        s = self.state()
        self.assertEqual(s["final"]["status"], tasks.PASSED)
        self.assertEqual(s["audit"]["status"], tasks.DONE)
        self.assertFalse(tasks.goal_complete(s))                           # waits for the human
        self.assertIn("factory proceed audit", project.status_text(self.repo))
        run_dir = self.repo / s["audit"]["run_dir"]
        self.assertTrue((run_dir / "REPORT.md").is_file())                 # report retained
        integ = Layout(self.repo).integration_wt
        self.assertFalse((integ / ".factory-scratch" / "security-audit").exists())
        prompt = (prompts_dir / "audit.security-auditor.txt").read_text()
        self.assertIn("full audit mode", prompt)
        self.assertIn("Profile: `quick`", prompt)
        self.assertIn("tool-lead sk-or", prompt)                            # tool ran with its secret only
        self.assertNotIn("ghp", prompt)
        found = [f for f in tasks.minor_findings(s) if f["task"] == tasks.AUDIT_ID]
        self.assertEqual([(f["severity"], f["file"]) for f in found], [("high", "a.py:3"), ("à valider", "b.py:9")])

        tid = project.followup(self.repo, [found[0]["n"]])
        t = tasks.get(self.state(), tid)
        self.assertIn("security-auditor", t["extra_reviews"])              # the auditor checks the fix
        self.assertIn("(audit, security-auditor, high)", t["desc"])
        project.dismiss(self.repo, [found[1]["n"]], "needs a sandbox, accepted")
        project.proceed(self.repo, "audit")
        self.assertFalse(tasks.goal_complete(self.state()))                # the follow-up is still to do
        self.run_all(env)
        s = self.state()
        self.assertEqual(self.status(tid), tasks.MERGED)
        self.assertEqual(s["audit"]["status"], tasks.ACCEPTED)             # not audited again on its own
        self.assertTrue(tasks.goal_complete(s))
        self.assertEqual([f["n"] for f in tasks.minor_findings(s) if f["task"] == tasks.AUDIT_ID],
                         [f["n"] for f in found])                           # numbers unchanged

        project.audit(self.repo)                                           # human asks for a new audit
        self.run_all(env)
        s = self.state()
        self.assertEqual(s["audit"]["status"], tasks.DONE)
        labels = [f["task"] for f in tasks.minor_findings(s) if f["task"].startswith("audit")]
        self.assertEqual(labels, ["audit", "audit", "audit-2", "audit-2"])
        self.assertTrue((self.repo / ".factory" / "audit" / "run-2").is_dir())

    def test_audit_can_be_requested_on_a_run_created_without_it(self):
        self.start_code()
        self.run_all()
        with Blackboard(Layout(self.repo).state).modify() as s:          # state written before the audit existed
            del s["audit"]
        self.assertTrue(tasks.goal_complete(self.state()))
        self.cfg_path = Layout(self.repo).config                           # enable it in the frozen config
        shutil.copyfile(config.DEFAULTS_DIR / "contracts" / "security-audit.md",
                        Layout(self.repo).dir / "contracts" / "security-audit.md")
        self.enable_audit()
        project.audit(self.repo)
        self.assertFalse(tasks.goal_complete(self.state()))
        self.run_all()
        self.assertEqual(self.state()["audit"]["status"], tasks.DONE)

    def test_invalid_audit_is_retried_then_fails_and_can_be_rerun(self):
        self.enable_audit()
        self.start_code()
        self.run_all({"FAKE_AUDIT_BAD": "1"}, rounds=20)
        s = self.state()
        self.assertEqual(s["audit"]["status"], tasks.FAILED)
        self.assertEqual(len(self.errors(kind="invalid_audit")), 3)
        self.assertIn("Audit de sécurité en échec", project.status_text(self.repo))
        project.audit(self.repo)
        self.run_all()
        self.assertEqual(self.state()["audit"]["status"], tasks.DONE)

    def test_auditor_changing_tracked_files_voids_the_audit(self):
        self.enable_audit()
        self.start_code()
        self.run_all({"FAKE_AUDIT_TAMPER": "1"}, rounds=8)
        s = self.state()
        self.assertNotEqual(s["audit"]["status"], tasks.DONE)
        self.assertIn("modifié des fichiers suivis", self.errors(kind="invalid_audit")[0]["message"])
        integ = Layout(self.repo).integration_wt
        self.assertNotIn("tampered", (integ / "goal.md").read_text())

    def test_audit_hit_by_the_provider_limit_costs_no_attempt(self):
        self.enable_audit()
        self.start_code()
        self.run_all()
        with Blackboard(Layout(self.repo).state).modify() as s:          # back to a pending audit
            s["audit"]["status"] = tasks.PENDING
        with mock.patch.dict(os.environ, {"FAKE_RATE_LIMIT": "security-auditor"}):
            sup = self.sup("security-auditor")
            self.assertTrue(sup.run_once())
            self.assertTrue(sup.rate_limited)
        a = self.state()["audit"]
        self.assertEqual((a["status"], a["attempt"]), (tasks.PENDING, 1))

    def add_security_reviewer(self, chain='["reviewer", "security"]'):
        text = self.cfg_path.read_text().replace('[reviews]\ncode = ["reviewer"]', f'[reviews]\ncode = {chain}')
        text += ('\n[roles.security]\nkind = "reviewer"\nworks_on = ["code"]\nprovider = "fake"\n'
                 'contract = "contracts/reviewer.md"\n')
        self.cfg_path.write_text(text)

    def test_reviews_run_in_series_and_a_rejection_restarts_them_all(self):
        self.add_security_reviewer()
        with mock.patch.dict(os.environ, {"FAKE_REJECT_ROLE": "security"}):
            self.start_code()
            coder, reviewer, security = self.sup("coder"), self.sup("reviewer"), self.sup("security")
            coder.run_once()
            self.assertFalse(security.run_once())                         # not its turn yet
            reviewer.run_once()
            a = tasks.get(self.state(), "P1-a")
            self.assertEqual((a["status"], a["reviews_done"]), (tasks.TO_REVIEW, ["reviewer"]))
            self.assertFalse(reviewer.run_once())                         # already approved by reviewer
            security.run_once()                                           # rejects attempt 1
            a = tasks.get(self.state(), "P1-a")
            self.assertEqual((a["status"], a["feedback"][-1]["by"]), (tasks.TODO, "security-1"))
            coder.run_once()
            self.assertEqual(tasks.get(self.state(), "P1-a")["reviews_done"], [])   # everything starts over
            self.assertFalse(security.run_once())
            reviewer.run_once()
            security.run_once()
        a = tasks.get(self.state(), "P1-a")
        self.assertEqual(a["status"], tasks.MERGED)
        self.assertEqual([(r["role"], r["attempt"]) for r in a["reviews"]], [("reviewer", 1), ("reviewer", 2), ("security", 2)])

    def test_second_reviewer_sees_the_first_approval(self):
        self.add_security_reviewer()
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_REJECT_ROLE": "nobody", "FAKE_PROMPT_DIR": str(prompts)}):
            self.start_code()
            self.sup("coder").run_once()
            self.sup("reviewer").run_once()
            self.sup("security").run_once()
        text = (prompts / "P1-a.security.txt").read_text()
        self.assertIn("Already approved by other reviewers", text)
        self.assertIn("- reviewer: meets done_when", text)
        self.assertEqual(self.status("P1-a"), tasks.MERGED)

    def test_plan_adds_the_security_auditor_to_sensitive_tasks_only(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, {"FAKE_PLAN_REVIEWS": "security-auditor"}):
            self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        self.assertIn("a aura des revues supplémentaires : security-auditor", project.status_text(self.repo))
        project.proceed(self.repo, "P1")
        coder, reviewer, auditor = self.sup("coder"), self.sup("reviewer"), self.sup("security-auditor")
        with mock.patch.dict(os.environ, {"FAKE_REJECT_ROLE": "nobody"}):
            coder.run_once()
            reviewer.run_once()
            self.assertEqual(self.status("P1-a"), tasks.TO_REVIEW)        # waits for the auditor
            self.assertTrue(auditor.run_once())
            self.assertEqual(self.status("P1-a"), tasks.MERGED)
            coder.run_once()
            reviewer.run_once()
        self.assertEqual(self.status("P1-b"), tasks.MERGED)              # not sensitive: reviewer only
        self.assertEqual([r["role"] for r in tasks.get(self.state(), "P1-b")["reviews"]], ["reviewer"])

    def test_plan_citing_an_unknown_reviewer_is_rejected(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, {"FAKE_PLAN_REVIEWS": "pentester"}):
            self.sup("planner").run_once()
        p1 = tasks.get(self.state(), "P1")
        self.assertEqual(p1["status"], tasks.TODO)
        self.assertIn("pentester", p1["feedback"][-1]["reason"])

    def test_review_tools_run_before_the_review_with_only_their_secrets(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(
            'contract = "contracts/reviewer.md"\ntimeout_minutes = 45',
            'contract = "contracts/reviewer.md"\ntimeout_minutes = 45\n'
            'inputs = { code = ["test -n \\"$OPENROUTER_API_KEY\\" && test -z \\"$GH_TOKEN\\" && echo \'{\\"comments\\": [\\"race on {base}\\"]}\'", '
            '"echo boom >&2; exit 3"] }\n'
            'inputs_env_allow = ["OPENROUTER_API_KEY"]', 1))
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-or", "GH_TOKEN": "ghp",
                                          "FAKE_PROMPT_DIR": str(prompts), "FAKE_REJECT_ROLE": "nobody"}):
            self.start_code()
            self.sup("coder").run_once()
            self.sup("reviewer").run_once()
        text = (prompts / "P1-a.reviewer.txt").read_text()
        self.assertIn("Findings of review tools", text)
        self.assertIn('{"comments": ["race on factory/integration"]}', text)   # ran with its secret only, {base} filled
        self.assertIn("FAILED", text)
        self.assertIn("boom", text)
        self.assertNotIn("Findings of review tools", (prompts / "P1.reviewer.txt").read_text())   # plan: no inputs
        [err] = self.errors(kind="review_input_failed")
        self.assertEqual(err["family"], "environnement")
        self.assertEqual(self.status("P1-a"), tasks.MERGED)                    # a failing tool never blocks

    # ---- provider limits ------------------------------------------------------

    def test_provider_limit_hands_tasks_back_without_costing_an_attempt(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, {"FAKE_RATE_LIMIT": "planner"}):
            planner = self.sup("planner")
            self.assertTrue(planner.run_once())
        self.assertTrue(planner.rate_limited)
        p1 = tasks.get(self.state(), "P1")
        self.assertEqual((p1["status"], p1["attempt"], p1["feedback"]), (tasks.TODO, 0, []))
        [err] = self.errors(kind="rate_limited")
        self.assertEqual(err["family"], "environnement")
        self.assertIn("hit your 5-hour limit", err["message"])
        self.assertIn("en pause jusqu'à", err["message"])
        until = tasks.provider_paused_until(self.state(), "fake")
        self.assertGreater(until, datetime.now(timezone.utc))      # "resets 2:30pm (UTC)" (parsing: test_tasks)
        self.assertIn("Provider fake en pause", project.status_text(self.repo))
        # every supervisor of that provider waits, without launching an agent nor recording errors
        self.assertFalse(self.sup("planner").run_once())
        self.assertFalse(self.sup("reviewer").run_once())
        self.assertEqual(tasks.get(self.state(), "P1")["status"], tasks.TODO)
        self.assertEqual(len(self.errors(kind="rate_limited")), 1)
        self.lift_pauses()
        self.sup("planner").run_once()
        with mock.patch.dict(os.environ, {"FAKE_RATE_LIMIT": "reviewer"}):
            self.sup("reviewer").run_once()
        self.lift_pauses()
        p1 = tasks.get(self.state(), "P1")
        self.assertEqual((p1["status"], p1["review_failures"]), (tasks.TO_REVIEW, 0))
        self.assertEqual(self.errors(kind="invalid_review"), [])     # no longer blamed on the agent
        self.sup("reviewer").run_once()
        self.assertEqual(self.status("P1"), tasks.MERGED)

    def lift_pauses(self):
        with Blackboard(Layout(self.repo).state).modify() as s:
            s["provider_pauses"] = {}

    def test_a_paused_provider_does_not_stop_the_others_nor_pending_merges(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.assertTrue(self.sup("planner").run_once())
        self.assertTrue(self.sup("reviewer").run_once())       # P1 approved and merged
        with Blackboard(Layout(self.repo).state).modify() as s:
            tasks.pause_provider(s, "other", datetime.now(timezone.utc) + timedelta(hours=1))
        self.assertIsNone(tasks.provider_paused_until(self.state(), "fake"))
        self.assertIn("Provider other en pause", project.status_text(self.repo))

    def test_up_runs_supervisors_unbuffered(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.object(cli, "subprocess") as sp:          # only cli's view: git still runs
            popen = sp.Popen
            popen.return_value.wait.return_value = 0
            self.assertEqual(cli.main(["--root", str(self.repo), "up"]), 0)
        self.assertTrue(popen.call_args_list)
        for call in popen.call_args_list:
            self.assertEqual(call.kwargs["env"]["PYTHONUNBUFFERED"], "1")

    def test_errors_groups_consecutive_repeats(self):
        lay = Layout(self.repo)
        for msg in ["\x1b[91mError:\x1b[0m limit", "\x1b[91mError:\x1b[0m limit", "boom", "Error: limit"]:
            errors.record(lay.errors, "rate_limited", task_id="arch", attempt=1, agent_id="a-1", message=msg)
        self.assertEqual(self.errors()[0]["message"], "Error: limit")      # colour codes stripped

        def printed(*argv):
            with mock.patch("builtins.print") as p:
                cli.main(["--root", str(self.repo), "errors", *argv])
            return [str(c.args[0]) for c in p.call_args_list if c.args and " rate_limited " in str(c.args[0])]

        lines = printed()
        self.assertEqual(len(lines), 3)                                     # the third one breaks the run
        self.assertIn("×2 jusqu'à", lines[0])
        self.assertEqual(len(printed("-v")), 4)

    def test_once_exit_code_reports_the_provider_limit(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.dict(os.environ, {"FAKE_RATE_LIMIT": "planner"}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--root", str(self.repo), "agent", "planner", "--once"]), 5)

    # ---- upstream phases (BMAD-style) ---------------------------------------

    def test_phases_chain_with_gates_revision_and_inputs(self):
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        project.init(self.repo, "goal.md", self.cfg_path, phases=["analysis", "prd", "architecture"])
        self.assertEqual([t["id"] for t in self.state()["tasks"]], ["analysis"])
        analyst, pm, architect = self.sup("analyst"), self.sup("pm"), self.sup("architect")
        planner, coder, reviewer = self.sup("planner"), self.sup("coder"), self.sup("reviewer")
        self.assertFalse(planner.run_once())                 # no plan before the phases

        with mock.patch.dict(os.environ, {"FAKE_PROMPT_DIR": str(prompts)}):
            self.assertTrue(analyst.run_once())
            self.assertTrue(reviewer.run_once())
            self.assertEqual(self.status("analysis"), tasks.MERGED)
            self.assertEqual(self.status("prd"), tasks.TODO)     # analysis gate is auto
            self.assertEqual(tasks.get(self.state(), "prd")["inputs"], ["docs/factory/brief.md"])

            pm.run_once()
            reviewer.run_once()
            self.assertEqual([t["id"] for t in tasks.pending_gates(self.state())], ["prd"])   # manual gate
            self.assertIn("factory revise prd", project.status_text(self.repo))
            self.assertFalse(architect.run_once())

            project.revise(self.repo, "prd", "add NFRs")             # human asks for a revision
            prd = tasks.get(self.state(), "prd")
            self.assertEqual((prd["status"], prd["attempt"]), (tasks.TODO, 0))
            pm.run_once()
            self.assertIn("add NFRs", (prompts / "prd.pm.txt").read_text())
            self.assertIn("Pipeline of this run: analysis → **prd** (you are here) → architecture → plan → code",
                          (prompts / "prd.pm.txt").read_text())     # ux is not in this run
            reviewer.run_once()
            self.assertEqual(self.status("prd"), tasks.MERGED)
            self.assertEqual(project.proceed(self.repo, "prd"), ["architecture"])   # ux skipped for this run
            with self.assertRaises(tasks.TransitionError):
                project.revise(self.repo, "prd", "too late")    # next phase already started

            architect.run_once()
            reviewer.run_once()
            self.assertEqual(project.proceed(self.repo, "architecture"), ["P1"])
            upstream = ["docs/factory/brief.md", "docs/factory/prd.md", "docs/factory/architecture.md"]
            self.assertEqual(tasks.get(self.state(), "P1")["inputs"], upstream)
            planner.run_once()
            reviewer.run_once()
            project.proceed(self.repo, "P1")
            self.assertEqual(tasks.get(self.state(), "P1-a")["inputs"], upstream)
            for _ in range(10):
                if tasks.goal_complete(self.state()):
                    break
                reviewer.run_once() or coder.run_once()
        self.assertTrue(tasks.goal_complete(self.state()))
        self.assertIn("`docs/factory/architecture.md`", (prompts / "P1-b.coder.txt").read_text())
        self.assertIn("→ **code** (you are here)", (prompts / "P1-b.reviewer.txt").read_text())
        integ = Layout(self.repo).integration_wt
        self.assertEqual((integ / "docs/factory/prd.md").read_text(), "# prd attempt 1\n")   # revised version
        self.assertTrue((integ / "P1-b.txt").exists())
        self.assertIn("Documents de phase", project.status_text(self.repo))

    def test_phase_must_write_its_document_and_stay_in_docs(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=["analysis"])
        with mock.patch.dict(os.environ, {"FAKE_NO_ARTIFACT": "1"}):
            self.sup("analyst").run_once()
        a = tasks.get(self.state(), "analysis")
        self.assertEqual(a["status"], tasks.TODO)
        self.assertIn("docs/factory/brief.md", a["feedback"][-1]["reason"])
        with mock.patch.dict(os.environ, {"FAKE_OUTSIDE_DOCS": "1"}):
            self.sup("analyst").run_once()
        a = tasks.get(self.state(), "analysis")
        self.assertEqual(a["status"], tasks.TODO)
        self.assertIn("stray.py", a["feedback"][-1]["reason"])
        self.assertEqual(len(self.errors(kind="invalid_result", task="analysis")), 2)

    def test_architecture_must_contain_its_required_sections(self):
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        project.init(self.repo, "goal.md", self.cfg_path, phases=["architecture"])
        with mock.patch.dict(os.environ, {"FAKE_NO_MARKERS": "1", "FAKE_PROMPT_DIR": str(prompts)}):
            self.sup("architect").run_once()
        a = tasks.get(self.state(), "architecture")
        self.assertEqual(a["status"], tasks.TODO)
        self.assertIn("<!-- factory:verification -->", a["feedback"][-1]["reason"])
        self.assertIn("<!-- factory:import-rules -->", a["feedback"][-1]["reason"])
        text = (prompts / "architecture.architect.txt").read_text()
        self.assertIn("## Factory check commands", text)                       # the architect knows the entry points
        self.assertIn("`checks` = `ls *.txt && mkdir -p build && touch build/out`", text)
        self.sup("architect").run_once()                                       # fake writes the markers this time
        self.assertEqual(self.status("architecture"), tasks.TO_REVIEW)

    def test_default_run_uses_every_declared_phase_and_rejects_unknown(self):
        project.init(self.repo, "goal.md", self.cfg_path)
        self.assertEqual([p["name"] for p in self.state()["phases"]], ["analysis", "prd", "ux", "architecture"])
        shutil.rmtree(Layout(self.repo).dir)
        sh(self.repo, "worktree", "prune")
        with self.assertRaises(config.ConfigError):
            project.init(self.repo, "goal.md", self.cfg_path, phases=["design"])
        self.assertFalse(Layout(self.repo).dir.exists())

    def test_role_skills_are_frozen_and_passed_to_the_agent(self):
        skill = self.cfg_path.parent / "skills" / "spec"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: spec\ndescription: d\n---\n")
        text = self.cfg_path.read_text()
        text = text.replace('contract = "contracts/pm.md"', 'contract = "contracts/pm.md"\nskills = ["skills/spec"]')
        self.cfg_path.write_text(text)
        project.init(self.repo, "goal.md", self.cfg_path, phases=["prd"])
        shutil.rmtree(skill)                                    # the run uses its frozen copy
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_PROMPT_DIR": str(prompts)}):
            self.sup("pm").run_once()
        frozen = (Layout(self.repo).dir / "skills" / "spec").resolve()
        self.assertEqual((prompts / "prd.pm.argv").read_text().splitlines(), ["--skill", str(frozen)])
        self.assertEqual(self.status("prd"), tasks.TO_REVIEW)

    def test_skills_setup_runs_in_the_frozen_copy_and_failure_aborts_init(self):
        skill = self.cfg_path.parent / "skills" / "anim"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: anim\ndescription: d\n---\n")
        base = self.cfg_path.read_text().replace('skills = ["skills/frontend-design", ',
                                                 'skills = ["skills/anim", ', 1)
        self.cfg_path.write_text(base + '\n[skills_setup]\n"skills/anim" = "echo boom >&2; exit 1"\n')
        with self.assertRaises(project.ProjectError) as cm:
            project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.assertIn("boom", str(cm.exception))
        self.assertFalse(Layout(self.repo).dir.exists())         # nothing half-initialised
        sh(self.repo, "worktree", "prune")
        self.cfg_path.write_text(base + '\n[skills_setup]\n"skills/anim" = "touch installed"\n')
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.assertTrue((Layout(self.repo).dir / "skills" / "anim" / "installed").exists())
        self.assertFalse((skill / "installed").exists())         # the source is untouched

    def test_scratch_dir_is_never_committed(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        wt = Layout(self.repo).task_wt("P1")
        gitops.ensure_worktree(self.repo, wt, "factory/task/P1", base="factory/integration")
        (wt / ".factory-scratch").mkdir()
        (wt / ".factory-scratch" / "shot.png").write_text("x")
        self.assertFalse(gitops.commit_all(wt, "nothing to commit"))

    def test_init_refuses_uncommitted_goal(self):
        (self.repo / "other.md").write_text("x")
        with self.assertRaises(project.ProjectError):
            project.init(self.repo, "other.md", self.cfg_path, phases=[])


if __name__ == "__main__":
    unittest.main()
