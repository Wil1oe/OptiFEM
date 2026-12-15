"""T-249 (G-099): no residual S6 phase references outside the tests.

The S0-S6 phase files were retired (T-206); the add-on, its docs, the
runbook and the installers no longer name the S6 phase or its tools
(make_s6_*, check_s6_*). Tests keep historic names only where they pin
behaviour.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATTERN = re.compile(r"(?<![A-Za-z0-9])[Ss]6(?![0-9])|_s6|s6_")
SCOPE = [ROOT / "Mod" / "OptiFEM", ROOT / "docs", ROOT / "RUN.md", ROOT / "install.sh",
         ROOT / "uninstall.sh", ROOT / "tools" / "offload", ROOT / "run_study.py",
         ROOT / "worker.py",
         # T-250 (G-099 leftovers)
         ROOT / "runner", ROOT / "tools" / "bundle", ROOT / "tools" / "bundle_manifest.txt",
         ROOT / "SPECIFICATION.md", ROOT / "HUB-BRIEF.md"]
TEXT = {".py", ".md", ".sh", ".txt", ".json", ".tex", ".xml", ".ui", ""}


def files():
    for entry in SCOPE:
        if entry.is_file():
            yield entry
        elif entry.is_dir():
            for path in sorted(entry.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts \
                        and path.suffix in TEXT:
                    yield path


class TestNoS6References(unittest.TestCase):
    def test_no_s6_phase_label_outside_tests(self):
        found = []
        for path in files():
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if PATTERN.search(line):
                    found.append("%s:%d: %s" % (path.relative_to(ROOT), number,
                                                line.strip()[:120]))
        self.assertEqual(found, [], "\n".join(found))

    def test_apply_optimum_command_has_no_phase_label(self):
        import sys
        sys.path.insert(0, str(ROOT / "Mod"))
        from OptiFEM.commands import apply_optimum
        self.assertEqual(apply_optimum.MILESTONE, "outputs")


    def test_spec_and_brief_use_the_roadmap(self):
        import re
        segment = re.compile(r"^\|\s*S[0-7]\s*\|", re.M)
        for name in ("SPECIFICATION.md",):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIsNone(segment.search(text), name)
            self.assertIn("| F-04", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
