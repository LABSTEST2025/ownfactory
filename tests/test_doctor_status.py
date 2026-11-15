"""`factory doctor` (FE-025) and what `factory status` tells about waiting tasks (FE-022)."""

import contextlib
import io
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from factory import cli, config, doctor, project, runlog, tasks
from factory.layout import Layout
from factory.supervisor import Supervisor

from tests import test_end_to_end as e2e   # module import: its tests must not run twice


class DoctorTest(unittest.TestCase):
    setUp = e2e.EndToEndTest.setUp
    tearDown = e2e.EndToEndTest.tearDown
    set_factory = e2e.EndToEndTest.set_factory

    def cfg(self):
        return config.load(self.cfg_path)

    def levels(self, findings, topic):
        return [(f.level, f.message) for f in findings if f.topic == topic]

    def test_programs_of_a_command_line(self):
        cmd = """set -e
# a comment naming notatool
exec 9>"$HOME/lock"
flock 9
FOO=1 timeout 300 npx vitest run 2>&1 | tee out.log >&2
if [ -f uv.lock ]; then (cd agent && uv sync --frozen); fi
h=$(sha256sum package-lock.json | cut -d" " -f1)
nice -n 5 ./scripts/check.sh && make check || echo failed"""
        self.assertEqual(doctor.programs(cmd),
                         ["flock", "npx", "tee", "uv", "sha256sum", "cut", "./scripts/check.sh", "make"])

    def test_missing_tool_in_the_checks_is_blocking(self):
        self.set_factory(checks="no-such-linter --all && ls", post_worktree="no-such-installer")
        found = doctor.check_tools(self.cfg(), self.repo)
        self.assertEqual([lvl for lvl, _ in self.levels(found, "outils")], [doctor.FAIL] * 3)   # checks twice (integration)
        self.assertIn("no-such-linter", self.levels(found, "outils")[0][1])
        self.assertEqual(doctor.exit_code(found), 2)

    def test_missing_agent_cli_is_blocking(self):
        self.cfg_path.write_text(self.cfg_path.read_text().replace(
            f'command = ["{e2e.sys.executable}", "{e2e.FAKE}"]', 'command = ["no-such-agent-cli"]'))
        found = doctor.check_providers(self.cfg(), do_probe=False)
        self.assertEqual(found[0].level, doctor.FAIL)
        self.assertIn("no-such-agent-cli", found[0].message)

    def test_memory_need_and_warning(self):
        need, how = doctor.memory_need(self.cfg())
        self.assertGreater(need, 0)
        self.assertIn("agent(s)", how)
        with mock.patch.object(doctor, "meminfo", return_value={"MemAvailable": 100, "SwapTotal": 0, "SwapFree": 0}):
            found = doctor.check_machine(self.cfg(), self.repo)
            self.assertIn("aucun swap", " ".join(f.message for f in found))
            self.assertTrue(any(f.level == doctor.WARN and "mémoire disponible" in f.message for f in found))
            project.init(self.repo, "goal.md", self.cfg_path, phases=[])
            self.assertIn("⚠ mémoire disponible 0.1 Go", project.status_text(self.repo))
        with mock.patch.object(doctor, "meminfo", return_value={"MemAvailable": 10**6, "SwapTotal": 10**6, "SwapFree": 10**6}):
            self.assertNotIn("mémoire disponible", project.status_text(self.repo))

    def test_probe_calls_the_provider(self):
        cfg = self.cfg()
        cases = {
            "cat >/dev/null; echo OK": doctor.OK,
            "cat >/dev/null; echo \"You've hit your usage limit\"; exit 1": doctor.FAIL,
            "exit 0": doctor.FAIL,                                    # silent: never started
            "cat >/dev/null; echo 'claude did not start within 30 seconds'; exit 1": doctor.FAIL,
        }
        for script, level in cases.items():
            cfg.providers["fake"] = ["bash", "-c", script]
            self.assertEqual(doctor.probe(cfg, "fake").level, level, script)

    def test_up_refuses_blocking_findings_unless_skipped(self):
        self.set_factory(checks="no-such-linter")
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        with mock.patch.object(cli, "subprocess") as sp, contextlib.redirect_stderr(io.StringIO()):
            sp.TimeoutExpired = subprocess.TimeoutExpired
            sp.Popen.return_value.wait.return_value = 0
            self.assertEqual(cli.main(["--root", str(self.repo), "up"]), 2)
            self.assertFalse(sp.Popen.called)
            self.assertEqual(cli.main(["--root", str(self.repo), "up", "--skip-doctor"]), 0)
            self.assertTrue(sp.Popen.called)
        self.assertEqual(cli.main(["--root", str(self.repo), "doctor"]), 2)


class StatusWaitingTest(unittest.TestCase):
    setUp = e2e.EndToEndTest.setUp
    tearDown = e2e.EndToEndTest.tearDown
    state = e2e.EndToEndTest.state

    def sup(self, role):
        return Supervisor(self.repo, role, f"{role}-1", log=lambda m: None)

    def planned(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.sup("planner").run_once()
        self.sup("reviewer").run_once()
        project.proceed(self.repo, "P1")

    def test_status_shows_what_each_todo_task_waits_for(self):
        self.planned()
        rows = {line.split()[0]: line for line in project.status_text(self.repo).splitlines() if line.startswith("P1-")}
        self.assertIn(" prête ", rows["P1-a"])
        self.assertIn(" P1-a ", rows["P1-b"])
        self.assertIn("ATTEND", project.status_text(self.repo))

    def test_graph_gives_levels_and_the_critical_path(self):
        self.planned()
        s = self.state()
        self.assertEqual(tasks.remaining_levels(s), {"P1-a": 0, "P1-b": 1})
        self.assertEqual(tasks.critical_path(s), ["P1-a", "P1-b"])
        text = project.graph_text(self.repo)
        self.assertIn("Chemin critique (2) : P1-a → P1-b", text)
        self.assertIn("← P1-a", text)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--root", str(self.repo), "status", "--graph"]), 0)

    def test_titles_come_from_the_plan_or_lose_the_shared_preamble(self):
        items = tasks.validate_plan_items([
            {"id": "a", "title": "  Store   client ", "desc": "Plan: docs/plan.md (conventions). Client store.",
             "done_when": "x"},
            {"id": "b", "desc": "Plan: docs/plan.md (conventions). Server core.", "done_when": "x"},
            {"id": "c", "desc": "Plan: docs/plan.md (conventions). Agent fetcher.", "done_when": "x"},
        ])
        self.assertEqual(items[0]["title"], "Store client")
        state = {"tasks": [tasks.new_task(f"P1-{it['id']}", tasks.CODE, it["desc"], "x", "g", parent="P1",
                                          title=it["title"]) for it in items]}
        self.assertEqual(tasks.titles(state), {"P1-a": "Store client", "P1-b": "Server core.",
                                               "P1-c": "Agent fetcher."})
        with self.assertRaises(tasks.PlanError):
            tasks.validate_plan_items([{"id": "a", "title": "", "desc": "d", "done_when": "x"}])


if __name__ == "__main__":
    unittest.main()


class JournalTest(unittest.TestCase):
    """FE-030: the supervisors' journal exists whatever the terminal does with their output."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def test_entries_by_supervisor_rotation_and_follow(self):
        path = self.dir / "supervisors.log"
        runlog.append(path, runlog.stamp("coder-1", "P1-a : soumis\nsuite du message"))
        runlog.append(path, runlog.stamp("up", "coder-1 mort (code 1)"))
        self.assertEqual(runlog.tail(path, 0, "coder-1")[1], "suite du message")
        self.assertEqual(len(runlog.tail(path, 0, "up")), 1)
        with mock.patch.object(runlog, "MAX_BYTES", 10):
            runlog.append(path, runlog.stamp("reviewer-1", "merge"))
        self.assertTrue(path.with_name("supervisors.log.1").exists())
        self.assertEqual(len(runlog.tail(path, 0)), 4)                     # the rotated file is read too
        lines = runlog.follow(path, "reviewer-1", poll_s=0.01)
        threading.Timer(0.1, lambda: runlog.append(path, runlog.stamp("reviewer-1", "nouveau"))).start()
        self.assertTrue(next(lines).endswith("[reviewer-1] nouveau"))
        lines.close()
