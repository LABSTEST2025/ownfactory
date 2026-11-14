"""Human commands that change the state without hand edits: release, resume, note, unpause (FE-020, FE-023, FE-013)."""

import contextlib
import io
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from factory import cli, gitops, presence, project, tasks
from factory.layout import Layout
from factory.state import Blackboard
from factory.supervisor import Stopping, Supervisor

from tests import test_end_to_end as e2e   # module import: its tests must not run twice

PKG_PARENT = str(Path(__file__).resolve().parent.parent)


class HumanCommandsTest(unittest.TestCase):
    setUp = e2e.EndToEndTest.setUp
    tearDown = e2e.EndToEndTest.tearDown
    state = e2e.EndToEndTest.state
    set_factory = e2e.EndToEndTest.set_factory

    def sup(self, role, agent_id=None):
        return Supervisor(self.repo, role, agent_id or f"{role}-1", log=lambda m: None)

    def task(self, tid="P1"):
        return tasks.get(self.state(), tid)

    def lay(self):
        return Layout(self.repo)

    def cli(self, *argv):
        with contextlib.redirect_stderr(io.StringIO()):
            return cli.main(["--root", str(self.repo), *argv])

    def init(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])

    def claim(self, agent_id="planner-1"):
        """P1 claimed by a supervisor that is not running (it died)."""
        with Blackboard(self.lay().state).modify() as s:
            tasks.claim_work(s, ("plan",), agent_id)

    def interrupted_with_result(self):
        """P1 claimed by planner-1, which died after its agent wrote a valid result."""
        with mock.patch.object(Supervisor, "_process_work", side_effect=Stopping("SIGKILL")), \
                self.assertRaises(Stopping):
            self.sup("planner").run_once()

    # ---- release ------------------------------------------------------------

    def test_release_an_orphan_task_without_counting_the_attempt(self):
        self.init()
        self.claim()
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.IN_PROGRESS, 1))
        self.assertEqual(self.cli("release", "P1", "--note", "npm tué par la machine"), 0)
        p1 = self.task()
        self.assertEqual((p1["status"], p1["attempt"], p1["claimed_by"]), (tasks.TODO, 0, None))
        self.assertEqual(p1["feedback"][-1]["kind"], "note")
        self.assertEqual(self.state()["events"][-1]["by"], "human")

    def test_release_refuses_a_task_its_supervisor_still_runs(self):
        self.init()
        self.claim()
        pres = presence.Presence(self.lay().agents, "planner-1", "planner")
        pres.acquire()
        self.addCleanup(pres.release)
        with self.assertRaisesRegex(project.ProjectError, "factory stop --id planner-1"):
            project.release(self.repo, "P1")
        self.assertEqual(self.task()["status"], tasks.IN_PROGRESS)

    def test_a_written_result_is_resumed_not_thrown_away(self):
        self.init()
        self.interrupted_with_result()
        with self.assertRaisesRegex(project.ProjectError, "factory resume P1"):
            project.release(self.repo, "P1")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli("resume", "P1"), 0)
        p1 = self.task()
        self.assertEqual((p1["status"], p1["attempt"]), (tasks.TO_REVIEW, 1))
        self.assertEqual(len(p1["output"]), 2)
        self.assertEqual(self.cli("resume", "P1"), 2)                 # nothing left to resume

    def test_release_can_drop_a_written_result(self):
        self.init()
        self.interrupted_with_result()
        project.release(self.repo, "P1", drop_result=True)
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TODO, 0))
        self.assertFalse(self.lay().result_stash("P1").exists())

    def test_blocked_at_merge_goes_back_to_approved_and_merges(self):
        self.init()
        self.sup("planner").run_once()
        with mock.patch.object(gitops, "merge_branch", return_value=(False, "conflit simulé")):
            self.sup("reviewer").run_once()
        self.assertEqual(self.task()["status"], tasks.BLOCKED)
        self.assertEqual(self.cli("release", "P1", "--to", "review", "--fresh-worktree"), 2)   # review reads it
        project.release(self.repo, "P1", to="approved")
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.APPROVED, 1))
        self.sup("reviewer").run_once()
        self.assertEqual(self.task()["status"], tasks.MERGED)

    def test_rejected_work_cannot_be_released_as_approved_but_can_be_reviewed_again(self):
        self.init()
        with mock.patch.dict(os.environ, {"FAKE_ALWAYS_REJECT": "1"}):
            for _ in range(3):
                self.sup("planner").run_once()
                self.sup("reviewer").run_once()
        self.assertEqual(self.task()["status"], tasks.BLOCKED)
        with self.assertRaises(tasks.TransitionError):
            project.release(self.repo, "P1", to="approved")
        project.release(self.repo, "P1", to="review")
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TO_REVIEW, 3))
        self.sup("reviewer").run_once()
        self.assertEqual(self.task()["status"], tasks.MERGED)

    def test_release_after_a_failed_post_worktree_rebuilds_the_worktree(self):
        marker = self.tmp / "installed"
        self.set_factory(post_worktree=f"test -e {marker}")
        self.init()
        self.sup("planner").run_once()
        self.assertEqual(self.task()["status"], tasks.BLOCKED)
        wt = self.lay().task_wt("P1")
        self.assertTrue(wt.exists())
        marker.touch()                                         # the human fixed the environment
        self.assertIn("worktree supprimé", "\n".join(project.release(self.repo, "P1")))
        self.assertFalse(wt.exists())
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TODO, 0))
        self.sup("planner").run_once()                         # post_worktree runs again, and passes
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TO_REVIEW, 1))

    # ---- note ---------------------------------------------------------------

    def test_notes_reach_the_doer_and_the_reviewer(self):
        self.init()
        prompts_dir = self.tmp / "prompts"
        prompts_dir.mkdir()
        self.assertEqual(self.cli("note", "P1", "-m", "découper par domaine"), 0)
        self.assertEqual(self.cli("note", "--global", "-m", "les specs importent les URLs depuis ./ports"), 0)
        with mock.patch.dict(os.environ, {"FAKE_PROMPT_DIR": str(prompts_dir)}):
            self.sup("planner").run_once()
            self.sup("reviewer").run_once()
        for who in ("planner", "reviewer"):
            text = (prompts_dir / f"P1.{who}.txt").read_text()
            self.assertIn("Instruction from the human (after attempt 0) — binding\ndécouper par domaine", text)
            self.assertIn("Standing instructions from the human", text)
            self.assertIn("./ports", text)

    def test_note_all_pending_and_merged_tasks(self):
        self.init()
        self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        project.proceed(self.repo, "P1")
        self.assertEqual(self.cli("note", "P1", "-m", "trop tard"), 2)          # merged: `revise` or `followup`
        project.note(self.repo, [], "ports configurables", all_pending=True)
        pending = [t for t in self.state()["tasks"] if t["kind"] == "code"]
        self.assertTrue(pending)
        for t in pending:
            self.assertEqual(t["feedback"][-1]["reason"], "ports configurables")
        self.assertEqual(self.cli("note", "-m", "à qui ?"), 2)

    def test_note_restart_relaunches_the_running_agent_with_the_note(self):
        self.init()
        prompts_dir = self.tmp / "prompts"
        prompts_dir.mkdir()
        env = os.environ | {"PYTHONPATH": PKG_PARENT, "FAKE_SLEEP": "60", "FAKE_PROMPT_DIR": str(prompts_dir)}
        proc = subprocess.Popen([sys.executable, "-m", "factory", "--root", str(self.repo), "agent", "planner",
                                 "--id", "planner-1", "--poll", "0.2"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())

        def agent():
            recs = presence.records(self.lay().agents)
            return recs and recs[0].get("agent_pid")

        def wait_for(cond, timeout=20):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if v := cond():
                    return v
                time.sleep(0.1)
            self.fail("condition jamais remplie")

        first = wait_for(agent)
        report = project.note(self.repo, ["P1"], "reprends avec les ports", restart=True)
        self.assertIn("relancée", "\n".join(report))
        second = wait_for(lambda: (a := agent()) and a != first and a)
        self.assertIsNone(presence.process_start(first))
        self.assertIn("relancée par l'humain", " ".join(e["note"] for e in self.state()["events"]))
        self.assertEqual(self.task()["attempt"], 1)                    # the interrupted attempt was not counted
        wait_for(lambda: "reprends avec les ports" in (prompts_dir / "P1.planner.txt").read_text())
        self.assertEqual(self.cli("stop", "--wait", "30"), 0)
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertIsNone(presence.process_start(second))

    # ---- unpause ------------------------------------------------------------

    def test_unpause_lifts_a_provider_pause(self):
        self.init()
        with Blackboard(self.lay().state).modify() as s:
            tasks.pause_provider(s, "fake", datetime.now(timezone.utc) + timedelta(hours=5))
        self.assertIn("factory unpause fake", project.status_text(self.repo))
        self.assertEqual(self.cli("unpause", "other"), 2)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli("unpause"), 0)
        self.assertEqual(tasks.active_pauses(self.state()), {})
        self.assertIn("pause du provider fake levée", self.state()["events"][-1]["note"])
        self.assertTrue(self.sup("planner").run_once())                 # agents run again at once


if __name__ == "__main__":
    unittest.main()
