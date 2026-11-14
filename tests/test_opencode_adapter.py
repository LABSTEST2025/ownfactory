"""The opencode adapter: one generated configuration per role carries its skills, keeps the agent away from
.env and from interactive questions (FE-004, FE-005, FE-012); the env template stays out of the checkout (FE-009)."""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from factory import adapters, config, doctor, project
from factory.layout import Layout
from factory.supervisor import Supervisor

from tests import test_end_to_end as e2e   # module import: its tests must not run twice


class OpencodeAdapterTest(unittest.TestCase):
    setUp = e2e.EndToEndTest.setUp
    tearDown = e2e.EndToEndTest.tearDown

    def use_adapter(self):
        text = self.cfg_path.read_text().replace('skills_flag = "--skill"\n', 'skills_flag = "--skill"\nadapter = "opencode"\n', 1)
        self.cfg_path.write_text(text)

    def test_generated_configuration_of_a_role(self):
        base = self.tmp / "frozen"
        for name in ("refactoring", "release-it"):
            (base / "skills" / name).mkdir(parents=True)
            (base / "skills" / name / "SKILL.md").write_text(f"---\nname: Pretty {name}\ndescription: d\n---\n")
        d = adapters.opencode_config_dir(self.tmp / ".factory", base, "coder", ("skills/refactoring", "skills/release-it"))
        cfg = json.loads((d / "opencode.json").read_text())
        self.assertEqual(cfg["skills"], [str((base / "skills").resolve())])
        rules = cfg["agents"]["factory-coder"]["permissions"]
        self.assertIn({"action": "question", "resource": "*", "effect": "deny"}, rules)
        self.assertIn({"action": "read", "resource": "*.env", "effect": "deny"}, rules)
        skill_rules = [r for r in rules if r["action"] == "skill"]
        self.assertEqual(skill_rules[0], {"action": "skill", "resource": "*", "effect": "deny"})
        self.assertEqual([r["resource"] for r in skill_rules[1:]], ["refactoring", "release-it"])   # ids: folder names
        mtime = (d / "opencode.json").stat().st_mtime_ns
        adapters.opencode_config_dir(self.tmp / ".factory", base, "coder", ("skills/refactoring", "skills/release-it"))
        self.assertEqual((d / "opencode.json").stat().st_mtime_ns, mtime)                  # unchanged: not rewritten
        self.assertEqual(adapters.opencode_command(["opencode", "run", "--auto"], "coder"),
                         ["opencode", "run", "--auto", "--standalone", "--agent", "factory-coder"])
        self.assertEqual(adapters.opencode_command(["opencode", "run", "--standalone", "--agent", "mine"], "coder"),
                         ["opencode", "run", "--standalone", "--agent", "mine"])

    def test_agents_run_with_the_generated_configuration(self):
        self.use_adapter()
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        with mock.patch.dict(os.environ, {"FAKE_PROMPT_DIR": str(prompts)}):
            Supervisor(self.repo, "planner", "planner-1", log=lambda m: None).run_once()
        argv = (prompts / "P1.planner.argv").read_text().splitlines()
        self.assertEqual(argv[-3:], ["--standalone", "--agent", "factory-planner"])
        self.assertNotIn("--skill", argv)                                  # skills come from the config dir
        self.assertIn("OPENCODE_CONFIG_DIR", (prompts / "P1.planner.env").read_text().split())
        generated = json.loads((Layout(self.repo).dir / "opencode" / "planner" / "opencode.json").read_text())
        self.assertIn("factory-planner", generated["agents"])

    def test_config_accepts_skills_through_the_adapter_only(self):
        self.use_adapter()
        cfg = config.load(self.cfg_path)
        self.assertEqual(cfg.adapters, {"fake": "opencode"})
        bad = self.cfg_path.read_text().replace('adapter = "opencode"', 'adapter = "other"')
        self.cfg_path.write_text(bad)
        with self.assertRaisesRegex(config.ConfigError, "adapter"):
            config.load(self.cfg_path)

    def test_doctor_warns_about_a_provider_that_can_read_the_env_file(self):
        found = doctor.check_providers(config.load(self.cfg_path), do_probe=False)
        self.assertTrue(any(f.level == doctor.WARN and ".env" in f.message for f in found))
        self.use_adapter()
        found = doctor.check_providers(config.load(self.cfg_path), do_probe=False)
        self.assertFalse(any(".env" in f.message for f in found))

    def test_env_template_stays_out_of_the_checkout(self):
        project.init(self.repo, "goal.md", self.cfg_path, phases=[])
        self.assertFalse((self.repo / ".env.example").exists())
        self.assertTrue((Layout(self.repo).dir / "env.example").is_file())
        self.assertEqual(e2e.subprocess.run(["git", "status", "--porcelain"], cwd=self.repo, capture_output=True,
                                            text=True).stdout, "")


if __name__ == "__main__":
    unittest.main()
