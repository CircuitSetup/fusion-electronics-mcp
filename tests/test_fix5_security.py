"""Audit fixes: rule files only in allowed folders, AUTO SAVE / LOAD only in the temp folder."""
import os
import tempfile
import unittest

from fusion_mcp import server as S

from isolated_profile import isolated_profile
from test_server import load_addin


class RuleFileFolderTest(unittest.TestCase):
    def test_refuses_folder_outside_the_allowed_ones(self):
        with self.assertRaises(ValueError):
            S._save_rule_file("x", "<eagle/>", os.path.join(os.path.abspath(os.sep), "Windows", "x"))

    def test_writes_to_the_rules_folder(self):
        with tempfile.TemporaryDirectory() as fixture, isolated_profile(fixture):
            p = S._save_rule_file("fix5 test", "<eagle/>", None)
            self.assertEqual(os.path.dirname(p), os.path.realpath(os.path.join(fixture, "rules")))
            self.assertTrue(os.path.isfile(p))


class AutoFileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.A = load_addin()

    def test_temp_folder_allowed(self):
        p = os.path.join(tempfile.gettempdir(), "fusion-mcp-auto-x", "job.ctl").replace("\\", "/")
        self.assertTrue(self.A._auto_file_ok(f"AUTO LOAD '{p}';"))

    def test_other_paths_refused(self):
        self.assertFalse(self.A._auto_file_ok("AUTO SAVE 'C:/Users/someone/Desktop/x.ctl';"))
        self.assertFalse(self.A._auto_file_ok("AUTO LOAD;"))

    def test_plain_auto_allowed(self):
        self.assertTrue(self.A._auto_file_ok("AUTO 'GND' 'VCC';"))
        self.assertTrue(self.A._auto_file_ok("AUTO;"))


if __name__ == "__main__":
    unittest.main()
