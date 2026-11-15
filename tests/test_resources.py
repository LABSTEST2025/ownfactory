"""Machine resources and lost attempts: install/check limits, port slots, dead supervisors, integration
reinstall only on dependency change, missing result reminder, CLI that never started
(FE-018, FE-024, FE-026, FE-017, FE-019)."""

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import cli, errors, presence, project, slots, tasks
from factory.layout import Layout
from factory.state import Blackboard
from factory.supervisor import Supervisor

from tests import test_end_to_end as e2e   # module import: its tests must not run twice

PKG_PARENT = str(Path(__file__).resolve().parent.parent)


class ResourcesTest(unittest.TestCase):
    setUp = e2e.EndToEndTest.setUp
    tearDown = e2e.EndToEndTest.tearDown
    state = e2e.EndToEndTest.state
    set_factory = e2e.EndToEndTest.set_factory
    errors = e2e.EndToEndTest.errors

    def sup(self, role, agent_id=None):
        s = Supervisor(self.repo, role, agent_id or f"{role}-1", log=lambda m: None)
        self.addCleanup(s.close)
        return s

    def task(self, tid="P1"):
        return tasks.get(self.state(), tid)

    def lay(self):
        return Layout(self.repo)

    def init(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])

    def add_provider_line(self, line):
        text = self.cfg_path.read_text().replace('skills_flag = "--skill"\n', f'skills_flag = "--skill"\n{line}\n', 1)
        self.cfg_path.write_text(text)

    # ---- slots ----------------------------------------------------------------

    def test_limited_slots_and_port_slots(self):
        d = self.tmp / "slots"
        with slots.limited(d, "install", 2) as a, slots.limited(d, "install", 2) as b:
            self.assertEqual((a, b), (0, 1))
            self.assertIsNone(slots._try(d / "install-0.lock"))       # taken by another holder
        with slots.limited(d, "install", 0) as none:
            self.assertIsNone(none)                                   # no limit
        first, second = slots.Slot(d, "port"), slots.Slot(d, "port")
        self.assertEqual((first.index, second.index), (0, 1))
        first.release()
        again = slots.Slot(d, "port")
        self.assertEqual(again.index, 0)                              # smallest free one again
        again.release()
        second.release()

    def test_each_supervisor_gets_its_own_port_range_also_in_post_worktree(self):
        seen = self.tmp / "ports"
        self.set_factory(post_worktree=f"echo $FACTORY_SLOT $FACTORY_PORT_BASE $FACTORY_PORT_SPAN >> {seen}")
        self.init()
        a, b = self.sup("planner"), self.sup("coder")
        self.assertNotEqual(a._slot_env()["FACTORY_PORT_BASE"], b._slot_env()["FACTORY_PORT_BASE"])
        a.run_once()
        self.assertEqual(seen.read_text().split(), [a._slot_env()["FACTORY_SLOT"], a._slot_env()["FACTORY_PORT_BASE"], "100"])

    # ---- activity shown by `factory status` (FE-028) -----------------------------

    def test_status_shows_installs_and_merges_outside_the_agent(self):
        seen = self.tmp / "presence.json"
        info = self.lay().agents / "planner-1.json"
        self.set_factory(post_worktree=f"cp {info} {seen}")
        self.init()
        sup = self.sup("planner")
        sup.start()
        sup.run_once()
        during = json.loads(seen.read_text())
        self.assertEqual((during["activity"], during["activity_task"]),
                         ("installation (post_worktree) dans le worktree", "P1"))
        with sup._merge_lock("merge dans l'intégration", "P1-a"):
            line = [l for l in project.supervisors_lines(self.repo) if "planner-1" in l][0]
            self.assertIn("P1-a : merge dans l'intégration depuis", line)
        line = [l for l in project.supervisors_lines(self.repo) if "planner-1" in l][0]
        self.assertIn("en attente de travail", line)

    # ---- post_worktree killed (FE-018) ------------------------------------------

    def test_killed_post_worktree_hands_the_task_back_and_reinstalls(self):
        self.set_factory(post_worktree="echo npm ERR! Killed; exit 137")
        self.init()
        sup = self.sup("planner")
        for n in (1, 2):
            sup._local_pause = 0
            sup.run_once()
            p1 = self.task()
            self.assertEqual((p1["status"], p1["attempt"], p1["env_failures"]), (tasks.TODO, 0, n))
            self.assertFalse(self.lay().task_wt("P1").exists())       # reinstalled from scratch next time
        self.assertFalse(sup.run_once())                              # paused: the machine recovers first
        sup._local_pause = 0
        sup.run_once()
        self.assertEqual(self.task()["status"], tasks.BLOCKED)        # max_attempts kills: a human looks

    def test_failing_post_worktree_still_blocks(self):
        self.set_factory(post_worktree="echo 'missing tool'; exit 1")
        self.init()
        self.sup("planner").run_once()
        self.assertEqual(self.task()["status"], tasks.BLOCKED)

    # ---- dead supervisors (FE-018) -----------------------------------------------

    def test_tasks_of_a_dead_supervisor_are_handed_back_without_waiting_for_the_lease(self):
        self.init()
        code = (f"from factory import presence; import time; "
                f"p = presence.Presence({str(self.lay().agents)!r}, 'planner-9', 'planner'); p.acquire(); time.sleep(60)")
        holder = subprocess.Popen([sys.executable, "-c", code], env=os.environ | {"PYTHONPATH": PKG_PARENT})
        self.addCleanup(lambda: holder.poll() is None and holder.kill())
        deadline = time.monotonic() + 10
        while not presence.is_alive(self.lay().agents, "planner-9"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        with Blackboard(self.lay().state).modify() as s:
            tasks.claim_work(s, ("plan",), "planner-9")
        self.sup("reviewer").run_once()
        self.assertEqual(self.task()["status"], tasks.IN_PROGRESS)    # alive: left alone
        holder.kill()
        holder.wait()
        self.sup("reviewer").run_once()
        p1 = self.task()
        self.assertEqual((p1["status"], p1["attempt"]), (tasks.TODO, 0))
        self.assertIn("planner-9 mort", self.state()["events"][-1]["note"])

    def test_up_restarts_a_supervisor_that_dies_but_not_forever(self):
        self.init()

        def run(wait_codes):
            procs = [mock.Mock(**{"wait.return_value": c}) for c in wait_codes]
            with mock.patch.object(cli, "subprocess") as sp, mock.patch.object(cli, "RESTART_DELAY_S", 0):
                sp.TimeoutExpired = subprocess.TimeoutExpired
                sp.Popen.side_effect = procs + [mock.Mock(**{"wait.return_value": 1})] * 10
                cli.main(["--root", str(self.repo), "up", "--roles", "planner=1"])
            return sp.Popen.call_count

        self.assertEqual(run([-9, 0]), 2)                     # killed (OOM): restarted once, then done
        self.assertEqual(run([0]), 1)                         # normal end: not restarted
        self.assertEqual(run([1] * 10), 1 + cli.RESTARTS_PER_HOUR)   # crash loop: given up

    # ---- integration reinstall only when dependencies change (FE-026) ------------

    def test_integration_reinstalls_only_when_dependencies_change(self):
        runs = self.tmp / "installs"
        (self.repo / "package.json").write_text('{"name": "x"}\n')
        e2e.sh(self.repo, "add", ".")
        e2e.sh(self.repo, "commit", "-qm", "deps")
        self.set_factory(post_worktree=f"pwd >> {runs}")
        self.init()
        planner, coder, reviewer = self.sup("planner"), self.sup("coder"), self.sup("reviewer")
        planner.run_once()
        reviewer.run_once()
        project.proceed(self.repo, "P1")
        for _ in range(12):
            if tasks.all_merged(self.state()):
                break
            reviewer.run_once() or coder.run_once()
        self.assertTrue(tasks.all_merged(self.state()))
        integ = [l for l in runs.read_text().splitlines() if l.endswith("_integration")]
        self.assertEqual(len(integ), 1)                       # two code merges, one install
        integ_wt = self.lay().integration_wt
        (integ_wt / "package.json").write_text('{"name": "x", "dependencies": {"y": "1"}}\n')
        e2e.sh(integ_wt, "commit", "-qam", "new dependency")
        self.assertTrue(reviewer._prepare_integration())
        self.assertEqual(len([l for l in runs.read_text().splitlines() if l.endswith("_integration")]), 2)

    # ---- missing result file (FE-017) --------------------------------------------

    def test_agent_that_forgot_its_result_is_asked_once_in_its_session(self):
        self.add_provider_line('resume_args = ["--resumed"]')
        self.init()
        prompts_dir = self.tmp / "prompts"
        prompts_dir.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_FORGET_RESULT": "1", "FAKE_PROMPT_DIR": str(prompts_dir)}):
            self.sup("planner").run_once()
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TO_REVIEW, 1))
        self.assertIn("--resumed", (prompts_dir / "P1.planner.argv").read_text().split("\n"))
        self.assertIn("RESULT FILE MISSING", (prompts_dir / "P1.planner.txt").read_text())
        self.assertEqual(len(list(self.lay().logs.glob("P1.planner.a1.*.relance.log"))), 1)

    def test_without_resume_args_a_missing_result_costs_the_attempt(self):
        self.init()
        with mock.patch.dict(os.environ, {"FAKE_FORGET_RESULT": "1"}):
            self.sup("planner").run_once()
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TODO, 1))
        self.assertEqual(len(self.errors(kind="invalid_result")), 1)

    # ---- CLI that never started (FE-019) -----------------------------------------

    def test_cli_that_never_started_costs_no_attempt_nor_review(self):
        self.init()
        planner = self.sup("planner")
        with mock.patch.dict(os.environ, {"FAKE_NO_START": "1"}):
            planner.run_once()
        self.assertEqual((self.task()["status"], self.task()["attempt"]), (tasks.TODO, 0))
        [err] = self.errors(kind="agent_start_failed")
        self.assertIn("did not start within", err["message"])
        self.assertEqual(err["family"], "environnement")
        self.assertFalse(planner.run_once())                  # backing off
        planner._local_pause = 0
        planner.run_once()
        reviewer = self.sup("reviewer")
        with mock.patch.dict(os.environ, {"FAKE_SILENT": "1"}):
            reviewer.run_once()
        p1 = self.task()
        self.assertEqual((p1["status"], p1["review_failures"]), (tasks.TO_REVIEW, 0))
        self.assertIn("sans rien écrire", self.errors(kind="agent_start_failed")[-1]["message"])
        self.assertEqual(reviewer._start_failures, 1)
        self.assertIn("agent_start_failed", errors.KINDS)


if __name__ == "__main__":
    unittest.main()
