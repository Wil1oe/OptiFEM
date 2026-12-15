"""T-176: shipped scripts must not contain hardcoded machine paths."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Assembled from fragments so this scanner does not flag its own source.
FORBIDDEN = (
    ("home directory", re.compile("/" + "home/[A-Za-z0-9_.-]+")),
    ("opt tree", re.compile("/" + "opt" + "/")),
    ("freecad snap", re.compile("/" + "snap" + "/" + "freecad" + "/")),
    ("multiarch libdir", re.compile("/" + "usr/lib/" + "x86_64" + "-linux-gnu")),
)

SHIPPED = (
    "install.sh", "uninstall.sh",
    "run_study.py", "worker.py", "runner/childcmd.py",
    "tools/compile_latex.py", "tools/optifem-doctor.py",
)


def shipped_files():
    paths = [ROOT / name for name in SHIPPED]
    paths.extend(sorted((ROOT / "Mod" / "OptiFEM").rglob("*.py")))
    return [path for path in paths if path.is_file()]


class TestNoHardcodedPaths(unittest.TestCase):
    def test_shipped_scripts_have_no_machine_paths(self):
        problems = []
        for path in shipped_files():
            text = path.read_text(encoding="utf-8", errors="replace")
            for label, pattern in FORBIDDEN:
                for match in pattern.finditer(text):
                    line = text.count("\n", 0, match.start()) + 1
                    problems.append("%s:%d: %s (%s)" % (
                        path.relative_to(ROOT).as_posix(), line,
                        match.group(0), label))
        self.assertEqual(problems, [], "\n".join(problems))

    def test_scan_covers_the_shipped_scripts(self):
        names = {path.relative_to(ROOT).as_posix() for path in shipped_files()}
        for required in ("install.sh", "uninstall.sh",
                         "Mod/OptiFEM/core/paraview.py", "run_study.py"):
            self.assertIn(required, names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
