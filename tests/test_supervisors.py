"""Supervisor lifecycle: one live supervisor per id, clean stop, resume after a crash (FE-003, FE-021)."""

import contextlib
import io
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import cli, presence, project, results, supervisor, tasks
from factory.layout import Layout
from factory.supervisor import Stopping, Supervisor

from tests import test_end_to_end as e2e   # module import: its tests must not run twice

PKG_PARENT = str(Path(__file__).resolve().parent.parent)


class SupervisorLifecycleTest(unittest.TestCase):
    setUp = e2e.EndToEndTest.setUp
    tearDown = e2e.EndToEndTest.tearDown
    state = e2e.EndToEndTest.state

    def task(self, tid="P1"):
        return tasks.get(self.state(), tid)

    def lay(self):
        return Layout(self.repo)

    def spawn(self, agent_id="planner-1", **env):
        """A real `factory agent planner` process, as `factory up` starts it."""
        e = os.environ | {"PYTHONPATH": PKG_PARENT, **env}
        cmd = [sys.executable, "-m", "factory", "--root", str(self.repo), "agent", "planner", "--id", agent_id, "--poll", "0.2"]
        proc = subprocess.Popen(cmd, env=e, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def wait_for(self, cond, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = cond()
            if value:
                return value
            time.sleep(0.1)
        self.fail("condition jamais remplie")

    def agent_pid(self, agent_id="planner-1"):
        rec = [r for r in presence.records(self.lay().agents) if r["id"] == agent_id]
        return rec and rec[0].get("agent_pid")

    def started(self, agent_id="planner-1", role="planner"):
        sup = Supervisor(self.repo, role, agent_id, log=lambda m: None)
        self.addCleanup(sup.close)
        sup.start()
        return sup

    # ---- one supervisor per id ----------------------------------------------

    def test_a_second_supervisor_with_the_same_id_is_refused(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.started()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--root", str(self.repo), "agent", "planner", "--id", "planner-1", "--once"]), 2)
            self.assertEqual(self.task()["status"], tasks.TODO)
            self.assertEqual(cli.main(["--root", str(self.repo), "agent", "planner", "--id", "planner-2", "--once"]), 0)

    def test_up_skips_live_ids_and_can_start_chosen_roles(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.started("coder-1", "coder")

        def launched(*argv):
            with mock.patch.object(cli, "subprocess") as sp:
                sp.Popen.return_value.wait.return_value = 0
                self.assertEqual(cli.main(["--root", str(self.repo), "up", *argv]), 0)
            return [c.args[0][c.args[0].index("--id") + 1] for c in sp.Popen.call_args_list]

        ids = launched()
        self.assertNotIn("coder-1", ids)
        self.assertIn("planner-1", ids)
        self.assertEqual(launched("--roles", "coder=3,reviewer=1"), ["coder-2", "coder-3", "reviewer-1"])
        self.assertEqual(cli.main(["--root", str(self.repo), "up", "--roles", "nope=1"]), 2)

    # ---- clean stop ---------------------------------------------------------

    def test_stop_kills_the_agent_and_hands_the_task_back_without_an_attempt(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        proc = self.spawn(FAKE_SLEEP="60")
        agent = self.wait_for(self.agent_pid)
        self.assertEqual(self.task()["status"], tasks.IN_PROGRESS)
        self.assertEqual(cli.main(["--root", str(self.repo), "stop", "--wait", "30"]), 0)
        self.assertEqual(proc.wait(timeout=10), 0)
        p1 = self.task()
        self.assertEqual((p1["status"], p1["attempt"], p1["claimed_by"]), (tasks.TODO, 0, None))
        self.assertIsNone(presence.process_start(agent))            # the agent's group is gone too
        self.assertEqual(presence.records(self.lay().agents), [])  # clean exit: no entry left
        self.assertIn("superviseur arrêté (SIGTERM)", self.state()["events"][-1]["note"])

    def test_stop_after_task_lets_the_running_task_finish(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        proc = self.spawn(FAKE_SLEEP="1.5")
        self.wait_for(self.agent_pid)
        self.assertEqual(cli.main(["--root", str(self.repo), "stop", "--after-task"]), 0)
        self.assertEqual(proc.wait(timeout=30), 0)
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TO_REVIEW, 1))

    def test_ctrl_c_on_up_stops_its_supervisors_cleanly(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        e = os.environ | {"PYTHONPATH": PKG_PARENT, "FAKE_SLEEP": "60"}
        up = subprocess.Popen([sys.executable, "-m", "factory", "--root", str(self.repo), "up", "--roles", "planner=1"],
                              env=e, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: up.poll() is None and up.kill())
        agent = self.wait_for(self.agent_pid)
        up.send_signal(signal.SIGINT)
        self.assertEqual(up.wait(timeout=30), 130)
        self.assertIsNone(presence.process_start(agent))
        self.assertEqual(presence.records(self.lay().agents), [])
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TODO, 0))

    def test_stop_with_nothing_running(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.assertEqual(cli.main(["--root", str(self.repo), "stop"]), 0)

    # ---- restart after a supervisor died ------------------------------------

    def test_restart_resumes_from_the_result_the_orphan_agent_wrote(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        proc = self.spawn(FAKE_SLEEP="1")
        self.wait_for(self.agent_pid)
        proc.send_signal(signal.SIGKILL)              # no chance to clean up: the agent goes on alone
        proc.wait()
        result = self.lay().task_wt("P1") / results.RESULT_FILE
        self.wait_for(result.exists)
        self.assertEqual(self.task()["status"], tasks.IN_PROGRESS)
        self.assertFalse(presence.records(self.lay().agents)[0]["alive"])
        self.assertIn("superviseur absent", project.status_text(self.repo))
        self.started()
        p1 = self.task()
        self.assertEqual((p1["status"], p1["attempt"]), (tasks.TO_REVIEW, 1))   # processed, not redone
        self.assertEqual(len(p1["output"]), 2)
        self.assertFalse(result.exists())

    def test_restart_kills_the_orphan_agent_and_hands_the_task_back(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        proc = self.spawn(FAKE_SLEEP="60")
        agent = self.wait_for(self.agent_pid)
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        self.assertIsNotNone(presence.process_start(agent))
        self.started()
        self.assertIsNone(presence.process_start(agent))
        p1 = self.task()
        self.assertEqual((p1["status"], p1["attempt"]), (tasks.TODO, 0))

    def test_forced_stop_while_processing_keeps_the_result_for_the_restart(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        sup = Supervisor(self.repo, "planner", "planner-1", log=lambda m: None)
        with mock.patch.object(Supervisor, "_process_work", side_effect=Stopping("SIGINT")), \
                self.assertRaises(Stopping):
            sup.run_once()
        self.assertEqual(self.task()["status"], tasks.IN_PROGRESS)
        self.assertTrue(self.lay().result_stash("P1").exists())
        self.started()
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TO_REVIEW, 1))
        self.assertFalse(self.lay().result_stash("P1").exists())

    def test_interrupted_merge_is_undone(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.started().run_once()                                 # P1 planned
        reviewer = Supervisor(self.repo, "reviewer", "reviewer-1", log=lambda m: None)
        integ = self.lay().integration_wt
        before = supervisor.gitops.head(integ)
        real_move = tasks.move

        def move(state, task, to, *a, **k):   # forced stop after `git merge`, before MERGED is recorded
            if to == tasks.MERGED:
                raise Stopping("SIGTERM")
            return real_move(state, task, to, *a, **k)

        with mock.patch.object(tasks, "move", side_effect=move), self.assertRaises(Stopping):
            reviewer.run_once()
        self.assertEqual(supervisor.gitops.head(integ), before)
        self.assertEqual(self.task()["status"], tasks.APPROVED)   # any supervisor merges it later
        reviewer.run_once()
        self.assertEqual(self.task()["status"], tasks.MERGED)

    # ---- process groups -----------------------------------------------------

    def test_timeout_kills_the_commands_children_too(self):
        t0 = time.monotonic()
        ok, out = supervisor.run_shell("sleep 30 & sleep 30", self.tmp, timeout_s=1)
        self.assertFalse(ok)
        self.assertIn("timeout", out)
        self.assertLess(time.monotonic() - t0, 10)


if __name__ == "__main__":
    unittest.main()
