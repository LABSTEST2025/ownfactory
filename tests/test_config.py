import shutil
import tempfile
import unittest
from pathlib import Path

from factory import config


class PhaseConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(config.DEFAULTS_DIR, self.tmp / "cfg")
        self.path = self.tmp / "cfg" / "factory.toml"
        self.text = self.path.read_text()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def load_with(self, old, new):
        self.assertIn(old, self.text)
        self.path.write_text(self.text.replace(old, new, 1))
        return config.load(self.path)

    def test_defaults(self):
        cfg = config.load(self.path)
        self.assertEqual(cfg.task_kinds, ("analysis", "prd", "ux", "architecture", "plan", "code"))
        self.assertEqual(cfg.gate("prd"), "manual")
        self.assertEqual(cfg.gate("analysis"), "auto")
        self.assertEqual(cfg.gate("plan"), cfg.plan_to_code)
        self.assertEqual([p.name for p in cfg.select_phases(["architecture", "prd"])], ["prd", "architecture"])
        self.assertEqual(cfg.select_phases([]), [])

    def test_invalid_phases(self):
        cases = [
            ('artifact = "docs/factory/prd.md"', 'artifact = "README.md"'),          # outside docs_dir
            ('artifact = "docs/factory/prd.md"', 'artifact = "docs/factory/../x.md"'),
            ('gate = "manual"             # l\'humain valide le QUOI', 'gate = "sometimes"'),
            ('[phases.ux]', '[phases.plan]'),                                         # reserved name
            ('works_on = ["prd"]', 'works_on = ["code"]'),                            # prd has no doer
        ]
        for old, new in cases:
            with self.subTest(new=new), self.assertRaises(config.ConfigError):
                self.load_with(old, new)

    def test_no_phase_declared_keeps_the_direct_pipeline(self):
        text = self.text.split("[phases.analysis]")[0] + "[providers" + self.text.split("[providers", 1)[1]
        text = text.replace('works_on = ["analysis", "prd", "ux", "architecture", "plan", "code"]', 'works_on = ["plan", "code"]')
        for role in ("analyst", "pm", "ux-designer", "architect"):
            text = text.split(f"[roles.{role}]")[0] + "[roles." + text.split(f"[roles.{role}]")[1].split("[roles.", 1)[1]
            text = text.replace(f"{role} = 1\n", "")
        self.path.write_text(text)
        cfg = config.load(self.path)
        self.assertEqual(cfg.task_kinds, ("plan", "code"))
        with self.assertRaises(config.ConfigError):
            cfg.select_phases(["prd"])


if __name__ == "__main__":
    unittest.main()
