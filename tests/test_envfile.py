import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from factory import envfile


class ParseTest(unittest.TestCase):
    def test_formats(self):
        text = ("# comment\n\nA=1\nexport B = two words  # trailing\nC='lit #\\n'\n"
                'D="x\\n\\"y\\"" # c\nE=\nF=a#b\n')
        self.assertEqual(envfile.parse(text), {"A": "1", "B": "two words", "C": "lit #\\n",
                                               "D": 'x\n"y"', "E": "", "F": "a#b"})

    def test_invalid(self):
        for bad in ("NOEQUALS", "1A=x", "A='open", 'A="open'):
            with self.subTest(bad=bad), self.assertRaises(envfile.EnvFileError):
                envfile.parse(bad)


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def test_existing_variable_wins_and_missing_file_is_fine(self):
        self.assertEqual(envfile.load(self.root, {}), [])
        (self.root / ".env").write_text("A=file\nB=file\n")
        env = {"A": "shell"}
        self.assertEqual(envfile.load(self.root, env), ["B"])
        self.assertEqual(env, {"A": "shell", "B": "file"})

    def test_tracked_env_is_refused(self):
        (self.root / ".env").write_text("A=1\n")
        subprocess.run(["git", "add", ".env"], cwd=self.root, check=True)
        with self.assertRaises(envfile.EnvFileError):
            envfile.load(self.root, {})

    def test_deny_args_only_when_the_file_exists(self):
        tpl = ("--disallowedTools", "Read(/{path})")
        self.assertEqual(envfile.deny_args(tpl, self.root), [])
        (self.root / ".env").write_text("")
        self.assertEqual(envfile.deny_args(tpl, self.root),
                         ["--disallowedTools", f"Read(/{(self.root / '.env').resolve()})"])
        self.assertEqual(envfile.deny_args((), self.root), [])


if __name__ == "__main__":
    unittest.main()
