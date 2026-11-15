"""Changing a running factory: reconfigure (FE-006), sync-base (FE-007), clean --discard-integration (FE-008)."""

import re
import shutil
import unittest

from factory import config, gitops, presence, project
from factory.layout import Layout
from factory.supervisor import Supervisor

from tests import test_end_to_end as e2e   # module import: its tests must not run twice


class RunAdminTest(unittest.TestCase):
    setUp = e2e.EndToEndTest.setUp
    tearDown = e2e.EndToEndTest.tearDown
    state = e2e.EndToEndTest.state

    def lay(self):
        return Layout(self.repo)

    def init(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])

    def new_config(self, edit):
        """A copy of the test configuration (with its contracts and skills), changed by `edit(text)`."""
        d = self.tmp / f"cfg{len(list(self.tmp.glob('cfg*')))}"
        shutil.copytree(self.cfg_path.parent, d)
        path = d / "factory.toml"
        path.write_text(edit(path.read_text()))
        return path

    def sup(self, role):
        s = Supervisor(self.repo, role, f"{role}-1", log=lambda m: None)
        self.addCleanup(s.close)
        return s

    # ---- reconfigure ------------------------------------------------------------

    def test_reconfigure_shows_then_applies_and_supervisors_reload(self):
        self.init()
        coder = self.sup("coder")
        before = coder.role.timeout_minutes

        def faster_coder(t):
            head, _, rest = t.partition("[roles.coder]")
            return head + "[roles.coder]" + re.sub(r"timeout_minutes = \d+", "timeout_minutes = 7", rest, count=1)

        new = self.new_config(faster_coder)
        with open(new.parent / "contracts" / "coder.md", "a") as fh:
            fh.write("\n- Respect the ports range.\n")
        dry = "\n".join(project.reconfigure(self.repo, new, dry_run=True))
        self.assertIn(f"roles.coder.timeout_minutes : {before} → 7", dry)
        self.assertIn("contracts/coder.md : modifié", dry)
        self.assertEqual(config.load(self.lay().config).roles["coder"].timeout_minutes, before)    # untouched
        report = project.reconfigure(self.repo, new)
        self.assertIn("configuration remplacée", report[0])
        self.assertEqual(config.load(self.lay().config).roles["coder"].timeout_minutes, 7)
        self.assertIn("ports range", (self.lay().dir / "contracts" / "coder.md").read_text())
        self.assertEqual(len(list((self.lay().dir / "config-history").glob("*.toml"))), 1)
        self.assertIn("configuration remplacée", self.state()["events"][-1]["note"])
        self.assertTrue(coder._reload_config())
        self.assertEqual(coder.role.timeout_minutes, 7)
        self.assertEqual(project.reconfigure(self.repo, new), ["aucun changement"])

    def test_a_supervisor_whose_role_was_removed_stops(self):
        self.init()
        auditor = self.sup("security-auditor")

        def drop_role(t):
            t = re.sub(r"\[roles\.security-auditor\].*?(?=\n\[)", "", t, flags=re.S)
            return re.sub(r"^security-auditor = \d+\n", "", t, flags=re.M)

        project.reconfigure(self.repo, self.new_config(drop_role))
        self.assertFalse(auditor._reload_config())

    def test_reconfigure_refuses_what_the_run_is_built_on(self):
        self.init()
        new = self.new_config(lambda t: t.replace('integration_branch = "factory/integration"',
                                                  'integration_branch = "factory/other"'))
        with self.assertRaisesRegex(project.ProjectError, "integration_branch"):
            project.reconfigure(self.repo, new)
        self.assertEqual(config.load(self.lay().config).integration_branch, "factory/integration")
        self.assertFalse((self.lay().dir / ".reconfigure").exists())

    # ---- sync-base --------------------------------------------------------------

    def commit_on_main(self, name, text):
        (self.repo / name).write_text(text)
        e2e.sh(self.repo, "add", name)
        e2e.sh(self.repo, "commit", "-qm", f"add {name}")

    def test_sync_base_brings_main_into_the_integration(self):
        self.init()
        self.commit_on_main("opencode.json", "{}\n")
        msg = project.sync_base(self.repo, None, run_checks=False)
        self.assertIn("main mergé dans factory/integration", msg)
        self.assertTrue((self.lay().integration_wt / "opencode.json").exists())
        self.assertIn("synchronisée avec main", self.state()["events"][-1]["note"])
        self.assertIn("déjà dans", project.sync_base(self.repo, "main", run_checks=False))

    def test_sync_base_is_undone_when_the_integration_checks_fail_or_it_conflicts(self):
        self.init()
        integ = self.lay().integration_wt
        head = gitops.head(integ)
        self.commit_on_main("notes.md", "x\n")                    # the test checks need *.txt files: they fail
        with self.assertRaisesRegex(gitops.GitError, "échoue une fois main mergé"):
            project.sync_base(self.repo, None)
        self.assertEqual(gitops.head(integ), head)
        (integ / "goal.md").write_text("integration side\n")
        e2e.sh(integ, "commit", "-qam", "integration edit")
        self.commit_on_main("goal.md", "main side\n")
        head = gitops.head(integ)
        with self.assertRaisesRegex(gitops.GitError, "conflit"):
            project.sync_base(self.repo, None, run_checks=False)
        self.assertEqual(gitops.head(integ), head)
        self.assertTrue(gitops.is_clean(integ))

    def test_sync_base_refuses_committed_environment_paths_unless_forced(self):
        self.init()
        integ = self.lay().integration_wt
        head = gitops.head(integ)
        (self.repo / ".gitignore").write_text(".env.local\n")
        e2e.sh(self.repo, "add", ".gitignore")
        e2e.sh(self.repo, "commit", "-qm", "ignore")
        project.sync_base(self.repo, None, run_checks=False)
        head = gitops.head(integ)
        (self.repo / "node_modules").symlink_to(integ)        # the FE-029 mistake: a link to the integration's
        (self.repo / ".env.local").write_text("X=1\n")
        e2e.sh(self.repo, "add", "-f", "node_modules", ".env.local")
        e2e.sh(self.repo, "commit", "-qm", "oops")
        with self.assertRaisesRegex(gitops.GitError, r"chemins d'environnement.*\.env\.local, node_modules"):
            project.sync_base(self.repo, None, run_checks=False)
        self.assertEqual(gitops.head(integ), head)
        self.assertIn("mergé", project.sync_base(self.repo, None, run_checks=False, force=True))

    # ---- clean --discard-integration and init's warning ----------------------------

    def test_discard_integration_keeps_a_recoverable_ref(self):
        self.init()
        self.sup("planner").run_once()
        with self.assertRaisesRegex(project.ProjectError, "exige --force"):
            project.clean(self.repo, discard_integration=True)
        pres = presence.Presence(self.lay().agents, "coder-1", "coder")
        pres.acquire()
        with self.assertRaisesRegex(project.ProjectError, "factory stop"):
            project.clean(self.repo, force=True, discard_integration=True)
        pres.release()
        report = "\n".join(project.clean(self.repo, force=True, discard_integration=True))
        self.assertFalse(gitops.branch_exists(self.repo, "factory/integration"))
        self.assertIn("refs/factory-archive/", report)
        [archive] = (self.repo / ".factory-runs").iterdir()
        branch, sha = (archive / "integration.ref").read_text().split()[:2]
        self.assertEqual(gitops.git(self.repo, "rev-parse", f"refs/factory-archive/{archive.name}").stdout.strip(), sha)
        self.assertEqual(project.stale_integration(self.repo, self.cfg_path), 0)
        self.init()                                                # fresh start, nothing reused

    def test_init_warns_when_it_would_reuse_an_old_integration(self):
        self.init()
        integ = self.lay().integration_wt
        (integ / "old.md").write_text("old run\n")
        e2e.sh(integ, "add", "old.md")
        e2e.sh(integ, "commit", "-qm", "old run work")
        project.clean(self.repo, force=True)
        self.assertEqual(project.stale_integration(self.repo, self.cfg_path), 1)


if __name__ == "__main__":
    unittest.main()
