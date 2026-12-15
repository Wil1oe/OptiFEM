"""S7e bundle guard: referenced files and operator script modes."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_bundle", ROOT / "tools" / "check_bundle.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def newest_bundle():
    candidates = sorted((ROOT / "dist").glob("optifem-s7-*.zip"),
                        key=lambda item: item.stat().st_mtime)
    return candidates[-1] if candidates else None


class TestBundleCompleteness(unittest.TestCase):
    def test_bundle_contains_files_tests_reference(self):
        archive = newest_bundle()
        if archive is None:
            self.skipTest("no built s7 bundle in dist/")
        self.assertEqual(guard.main(["--zip", str(archive)]), 0,
                         "bundle %s is missing files or script modes" % archive)


if __name__ == "__main__":
    unittest.main(verbosity=2)
