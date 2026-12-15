#!/usr/bin/env python3
"""S3 contact bootstrap on the generated fixtures (FreeCAD required)."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

try:
    import FreeCAD  # noqa: F401
except Exception:
    FreeCAD = None

from OptiFEM.core import contacts  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "contacts"


@unittest.skipIf(FreeCAD is None, "FreeCAD is not available")
class TestContactFixtures(unittest.TestCase):
    def open(self, name):
        path = FIXTURES / name
        if not path.is_file():
            self.skipTest("fixture missing: %s" % path)
        return FreeCAD.openDocument(str(path))

    def close(self, doc):
        FreeCAD.closeDocument(doc.Name)

    def test_touching_blocks(self):
        doc = self.open("two_blocks.FCStd")
        try:
            graph = contacts.propose_pairs(doc)
        finally:
            self.close(doc)
        self.assertEqual(graph.parts, ["BlockA", "BlockB"])
        pair = graph.pairs[0]
        self.assertEqual(pair.type, "contact")
        self.assertGreaterEqual(pair.confidence, 0.9)
        self.assertFalse(pair.flagged)

    def test_plate_shaft_clearance(self):
        doc = self.open("plate_shaft.FCStd")
        try:
            graph = contacts.propose_pairs(doc)
        finally:
            self.close(doc)
        pair = graph.pairs[0]
        self.assertEqual(pair.type, "contact")
        self.assertFalse(pair.flagged)

    def test_moved_variant_is_flagged_not_silent(self):
        doc = self.open("moved.FCStd")
        try:
            graph = contacts.propose_pairs(doc)
        finally:
            self.close(doc)
        pair = graph.pairs[0]
        self.assertTrue(pair.flagged)
        self.assertLess(pair.confidence, contacts.DEFAULT_MIN_CONFIDENCE)
        self.assertEqual(graph.above(0.5), [])


if __name__ == "__main__":
    # freecadcmd -c puts its code string in sys.argv; do not let unittest parse it.
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
