"""T-172: the package contains no phase-token names and the four root files."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "run" + "tab"
ROOT_FILES = ("RUN.md", "run.sh", "install.sh", "uninstall.sh")
TREES = ("Mod", "tests", "tools", "reports")
TEXT_SUFFIXES = (".py", ".sh", ".md", ".json", ".txt", ".xml", ".csv",
                 ".inp", ".dat", ".cfg", ".ini")


class TestPackageNaming(unittest.TestCase):
    def test_root_package_files_exist(self):
        for name in ROOT_FILES:
            self.assertTrue((ROOT / name).is_file(), name)

    def test_no_phase_token_in_names_or_text(self):
        offenders = []
        files = []
        for name in ROOT_FILES:
            files.append(ROOT / name)
        for tree in TREES:
            files.extend(path for path in (ROOT / tree).rglob("*") if path.is_file())
        for path in files:
            relative = path.relative_to(ROOT).as_posix()
            if "__pycache__" in relative or relative.endswith((".pyc", ".pyo", ".zip")):
                continue
            if TOKEN in relative.lower():
                offenders.append(relative + " [name]")
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if TOKEN in text.lower():
                offenders.append(relative + " [content]")
        self.assertEqual(offenders, [], offenders)


if __name__ == "__main__":
    unittest.main()
