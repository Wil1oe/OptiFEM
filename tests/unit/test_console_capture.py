"""T-249 (G-097): the Apply console rule is live again, and baseline-relative.

FreeCAD 1.1 removed FreeCAD.Console.AddObserver; ConsoleCapture's observer
raised AttributeError, the error was swallowed and nothing was captured, so
the makeElementFace rule never fired. Now ConsoleCapture reads FreeCAD's own
'Console' observer output from the process' stdout/stderr descriptors, and
the rule blocks only on makeElementFace lines the unchanged model did not
already print (console_baseline). Hermetic: a fake FreeCAD module whose
console writes to the real file descriptors like FreeCADCmd does.
"""

import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import geometry_check  # noqa: E402

FACE = ("<TopoShape> TopoShapeExpansion.cpp(4847): makeElementFace: resulting "
        "face is invalid")


class FakeConsole:
    """FreeCAD 1.1 console: no AddObserver; GetStatus/SetStatus on observers;
    the 'Console' observer writes warnings/errors to fd 2, messages to fd 1."""

    def __init__(self, observers=("Console",), wrn=False):
        self.status = {name: {"Log": False, "Msg": True, "Wrn": wrn, "Err": True}
                       for name in observers}
        self.set_calls = []

    def GetStatus(self, observer, kind):
        return self.status.get(observer, {}).get(kind)

    def SetStatus(self, observer, kind, value):
        self.set_calls.append((observer, kind, value))
        self.status[observer][kind] = value

    def _emit(self, fd, kind, text):
        if self.status.get("Console", {}).get(kind):
            os.write(fd, text.encode())

    def PrintWarning(self, text):
        self._emit(2, "Wrn", text)

    def PrintError(self, text):
        self._emit(2, "Err", text)

    def PrintMessage(self, text):
        self._emit(1, "Msg", text)


class FakeDoc:
    def __init__(self, console, lines_per_recompute):
        self.console = console
        self.lines = list(lines_per_recompute)
        self.touched = []
        self.recomputes = 0

    def getObject(self, name):
        doc = self

        class Obj:
            Name = name

            def touch(self):
                doc.touched.append(name)
        return Obj() if name else None

    def recompute(self):
        self.recomputes += 1
        for line in self.lines:
            self.console.PrintWarning(line + "\n")


def fake_freecad(console):
    module = types.ModuleType("FreeCAD")
    module.Console = console
    return mock.patch.dict(sys.modules, {"FreeCAD": module})


class TestCaptureModes(unittest.TestCase):
    def test_freecad_11_console_is_captured_from_the_descriptors(self):
        console = FakeConsole(wrn=False)
        with fake_freecad(console):
            capture = geometry_check.ConsoleCapture()
            with capture:
                console.PrintWarning(FACE + "\n")
                console.PrintError("Recompute......\n\t\t(25 %)\t\r")
                console.PrintMessage("probe message\n")
        self.assertEqual(capture.mode, "fd")
        self.assertTrue(capture.available)
        self.assertIn(FACE, capture.lines)
        self.assertIn("probe message", capture.lines)
        self.assertNotIn("Recompute......", capture.lines)
        self.assertFalse(any("%)" in line for line in capture.lines))
        # warnings were enabled for the capture and the old status restored
        self.assertIn(("Console", "Wrn", True), console.set_calls)
        self.assertEqual(console.status["Console"]["Wrn"], False)

    def test_descriptors_are_restored(self):
        before = (os.fstat(1).st_ino, os.fstat(2).st_ino)
        console = FakeConsole()
        with fake_freecad(console):
            with geometry_check.ConsoleCapture():
                console.PrintWarning("x\n")
        self.assertEqual((os.fstat(1).st_ino, os.fstat(2).st_ino), before)

    def test_no_console_observer_means_unavailable(self):
        console = FakeConsole(observers=("ReportOutput",))
        with fake_freecad(console):
            capture = geometry_check.ConsoleCapture()
            with capture:
                console.PrintWarning(FACE + "\n")
        self.assertIsNone(capture.mode)
        self.assertFalse(capture.available)
        self.assertEqual(capture.lines, [])

    def test_old_freecad_observer_api_still_works(self):
        observers = []

        class OldConsole:
            def AddObserver(self, observer):
                observers.append(observer)

            def RemoveObserver(self, observer):
                observers.remove(observer)

        with fake_freecad(OldConsole()):
            capture = geometry_check.ConsoleCapture()
            with capture:
                observers[0].Warning(FACE)
                observers[0].PrintError("broken sketch")
        self.assertEqual(capture.mode, "observer")
        self.assertEqual(capture.lines, [FACE, "broken sketch"])
        self.assertEqual(observers, [])

    def test_without_freecad_nothing_is_captured(self):
        with mock.patch.dict(sys.modules, {"FreeCAD": None}):
            capture = geometry_check.ConsoleCapture()
            with capture:
                pass
        self.assertFalse(capture.available)


class TestBaselineRule(unittest.TestCase):
    def validate(self, after, before):
        return geometry_check.validate_document(
            object(), [], after, baseline=None, console_baseline=before)

    def test_preexisting_face_warning_does_not_block(self):
        result = self.validate([FACE], [FACE])
        self.assertTrue(result["valid"], result)
        entry = [w for w in result["warnings"] if w.get("pre_existing")][0]
        self.assertEqual(entry["message"],
                         "pre-existing: makeElementFace: resulting face is invalid")
        self.assertEqual(result["console_baseline"], [FACE])

    def test_a_new_face_problem_blocks(self):
        result = self.validate([FACE, FACE], [FACE])
        self.assertFalse(result["valid"])
        self.assertIn("makeElementFace", result["reason"])

    def test_without_a_baseline_the_absolute_rule_holds(self):
        result = geometry_check.validate_document(object(), [], [FACE])
        self.assertFalse(result["valid"])

    def test_console_baseline_recomputes_the_touched_objects(self):
        console = FakeConsole()
        doc = FakeDoc(console, [FACE])
        with fake_freecad(console):
            lines = geometry_check.console_baseline(doc, ["Sketch", None, "Pad001"])
        self.assertEqual(doc.touched, ["Sketch", "Pad001"])
        self.assertEqual(doc.recomputes, 1)
        self.assertIn(FACE, lines)

    def test_no_baseline_when_the_console_cannot_be_read(self):
        console = FakeConsole(observers=())
        doc = FakeDoc(console, [FACE])
        with fake_freecad(console):
            self.assertIsNone(geometry_check.console_baseline(doc, ["Pad001"]))
        self.assertEqual(doc.recomputes, 0)
        self.assertIsNone(geometry_check.console_baseline(None, ["Pad001"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
