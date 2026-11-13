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
        self.assertEqual(cfg.phases["architecture"].required_markers, ("verification", "import-rules"))
        self.assertEqual(cfg.phases["prd"].required_markers, ())

    def test_invalid_phases(self):
        cases = [
            ('artifact = "docs/factory/prd.md"', 'artifact = "README.md"'),          # outside docs_dir
            ('artifact = "docs/factory/prd.md"', 'artifact = "docs/factory/../x.md"'),
            ('gate = "manual"             # l\'humain valide le QUOI', 'gate = "sometimes"'),
            ('[phases.ux]', '[phases.plan]'),                                         # reserved name
            ('works_on = ["prd"]', 'works_on = ["code"]'),                            # prd has no doer
            ('required_markers = ["verification", "import-rules"]', 'required_markers = ["Bad Name"]'),
            ('required_markers = ["verification", "import-rules"]', 'required_markers = "verification"'),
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


class SkillsConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg_dir = self.tmp / "cfg"
        shutil.copytree(config.DEFAULTS_DIR, self.cfg_dir)
        skill = self.cfg_dir / "skills" / "ui"
        (skill / ".git").mkdir(parents=True)
        (skill / ".git" / "HEAD").write_text("x")
        (skill / "node_modules").mkdir()
        (skill / "SKILL.md").write_text("---\nname: ui\ndescription: d\n---\nbody\n")
        (skill / "references").mkdir()
        (skill / "references" / "a.md").write_text("ref")
        self.path = self.cfg_dir / "factory.toml"
        self.text = self.path.read_text()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def with_skills(self, skills='["skills/ui"]', text=None):
        text = (text or self.text).replace('contract = "contracts/pm.md"',
                                          f'contract = "contracts/pm.md"\nskills = {skills}')
        self.path.write_text(text)

    def test_freeze_copies_skills_and_builds_the_command(self):
        self.with_skills()
        cfg = config.freeze(self.path, self.tmp / "frozen")
        frozen = self.tmp / "frozen" / "skills" / "ui"
        self.assertEqual((frozen / "references" / "a.md").read_text(), "ref")
        self.assertFalse((frozen / ".git").exists())
        self.assertFalse((frozen / "node_modules").exists())
        cmd = cfg.agent_command(cfg.roles["pm"])
        self.assertEqual(cmd[-2:], ["--plugin-dir", str(frozen.resolve())])
        self.assertNotIn("--plugin-dir", cfg.agent_command(cfg.roles["planner"]))

    def test_default_skills(self):
        cfg = config.load(self.path)
        self.assertEqual(cfg.roles["ux-designer"].skills, ("skills/ux-mockups", "skills/frontend-design"))
        self.assertEqual(cfg.roles["coder"].skills, ("skills/frontend-design", "skills/a-philosophy-of-software-design",
                                                     "skills/refactoring", "skills/working-effectively-with-legacy-code",
                                                     "skills/release-it"))
        self.assertIn("skills/clean-architecture", cfg.roles["architect"].skills)
        self.assertIn("skills/clean-architecture", cfg.roles["reviewer"].skills)
        self.assertEqual(cfg.roles["planner"].skills, ())
        self.assertIn("--plugin-dir", cfg.agent_command(cfg.roles["ux-designer"]))

    def test_skills_setup_must_target_a_used_skill(self):
        self.with_skills(text=self.text + '\n[skills_setup]\n"skills/ui" = "true"\n')
        self.assertEqual(config.load(self.path).skills_setup, {"skills/ui": "true"})
        self.path.write_text(self.text + '\n[skills_setup]\n"skills/other" = "true"\n')
        with self.assertRaises(config.ConfigError):
            config.load(self.path)

    def test_invalid_skills(self):
        cases = [
            ('["skills/missing"]', None),                                        # no SKILL.md
            ('["../outside"]', None),
            ('"skills/ui"', None),                                               # not a list
            ('["skills/ui"]', self.text.replace('skills_flag = "--plugin-dir"', "")),   # provider can't load skills
        ]
        for skills, text in cases:
            with self.subTest(skills=skills), self.assertRaises(config.ConfigError):
                self.with_skills(skills, text)
                config.load(self.path)


class ReviewChainAndEnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(config.DEFAULTS_DIR, self.tmp / "cfg")
        self.path = self.tmp / "cfg" / "factory.toml"
        self.text = self.path.read_text().replace('[reviews]\ncode = ["reviewer"]\n', '') + ('\n[roles.security]\nkind = "reviewer"\nworks_on = ["code"]\n'
                                             'provider = "claude"\ncontract = "contracts/reviewer.md"\n')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def load(self, extra=""):
        self.path.write_text(self.text + extra)
        return config.load(self.path)

    def test_default_chain_is_every_covering_reviewer_in_order(self):
        cfg = self.load()
        self.assertEqual(cfg.reviews["code"], ("reviewer", "security-auditor", "security"))
        self.assertEqual(cfg.reviews["plan"], ("reviewer",))
        self.assertEqual(self.load('\n[reviews]\ncode = ["security"]\n').reviews["code"], ("security",))

    def test_invalid_chains(self):
        for extra in ('\n[reviews]\nplan = ["security"]\n',          # security does not review plans
                      '\n[reviews]\ncode = []\n',
                      '\n[reviews]\ncode = ["reviewer", "reviewer"]\n',
                      '\n[reviews]\nnope = ["reviewer"]\n'):
            with self.subTest(extra=extra), self.assertRaises(config.ConfigError):
                self.load(extra)

    def test_role_inputs(self):
        cfg = self.load()
        self.assertEqual(cfg.roles["reviewer"].inputs_for("code"), ())
        text = self.text.replace('contract = "contracts/reviewer.md"\ntimeout_minutes = 45',
                                 'contract = "contracts/reviewer.md"\ntimeout_minutes = 45\ninputs = { code = ["ocr review"] }', 1)
        self.path.write_text(text)
        self.assertEqual(config.load(self.path).roles["reviewer"].inputs_for("code"), ("ocr review",))
        for bad in ('inputs = { nope = ["x"] }', 'inputs = { code = "x" }'):
            self.path.write_text(self.text.replace('contract = "contracts/reviewer.md"\ntimeout_minutes = 45',
                                                   'contract = "contracts/reviewer.md"\ntimeout_minutes = 45\n' + bad, 1))
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                config.load(self.path)

    def test_scrub_env(self):
        cfg = self.load()
        env = {"PATH": "/bin", "OPENROUTER_API_KEY": "x", "GH_TOKEN": "y", "CLAUDE_CODE_OAUTH_TOKEN": "z",
               "ANTHROPIC_API_KEY": "w", "AWS_SECRET_ACCESS_KEY": "v", "db_password": "u"}
        self.assertEqual(config.scrub_env(env, cfg.secret_env), {"PATH": "/bin"})
        self.assertEqual(config.scrub_env(env, cfg.secret_env, cfg.env_allow["claude"]),
                         {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "z", "ANTHROPIC_API_KEY": "w"})


if __name__ == "__main__":
    unittest.main()


class AuditConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copytree(config.DEFAULTS_DIR, self.tmp / "cfg")
        self.path = self.tmp / "cfg" / "factory.toml"
        self.text = self.path.read_text()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults(self):
        a = config.load(self.path).audit
        self.assertTrue(a.enabled)
        self.assertEqual((a.role, a.profile, a.budget), ("security-auditor", "quick", 0))
        self.assertEqual(len(a.validate), 2)
        self.assertIn("contracts/security-audit.md", config.load(self.path).referenced_files())

    def test_absent_section_disables_the_audit(self):
        start = self.text.index("[security_audit]")
        end = self.text.index("# Chaîne de revue")
        self.path.write_text(self.text[:start] + self.text[end:])
        self.assertFalse(config.load(self.path).audit.enabled)

    def test_invalid(self):
        for old, new in [('profile = "quick"', 'profile = "huge"'), ('role = "security-auditor"', 'role = "ghost"'),
                         ("timeout_minutes = 240", "timeout_minutes = 0"), ("enabled = true", 'enabled = "yes"'),
                         ("enabled = true", "enabled = true\nbugdet = 3")]:
            self.path.write_text(self.text.replace(old, new, 1))
            with self.subTest(new=new), self.assertRaises(config.ConfigError):
                config.load(self.path)
