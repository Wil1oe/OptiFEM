"""T-096: fixed/fixture BC - controller, deck, warning, offscreen UI."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck  # noqa: E402
from OptiFEM.ui import model  # noqa: E402

import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("run_study_t096", ROOT / "run_study.py")
run_study = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(run_study)


class TestController(unittest.TestCase):
    def test_fixed_requires_dof_and_target(self):
        controller = model.LoadController()
        with self.assertRaises(model.UiError):
            controller.add(type="fixed", part="Pad", sub="Face6")
        with self.assertRaises(model.UiError):
            controller.add(type="fixed", part="Pad", sub="", dof=["ux"])
        row = controller.add(type="fixed", part="Pad", sub="Face6", dof=["uz", "ux"])
        self.assertEqual(row.type, "fixed")
        self.assertEqual(row.dof, ("ux", "uz"))

    def test_roundtrip_persists_fixed(self):
        controller = model.LoadController()
        controller.add(type="fixed", part="Pad", sub="Face6", dof=["ux", "uy", "uz"],
                       value=0.0, name="wall")
        controller.add(type="force", part="Pad", sub="Face1", magnitude=100.0)
        study = [row.to_study() for row in controller.rows]
        fixed = study[0]
        self.assertEqual(fixed["type"], "fixed")
        self.assertEqual(fixed["dof"], ["ux", "uy", "uz"])
        self.assertIn("value", fixed)
        reloaded = model.LoadController()
        reloaded.from_study(study)
        self.assertEqual(reloaded.rows[0].dof, ("ux", "uy", "uz"))
        self.assertEqual(reloaded.rows[0].type, "fixed")

    def test_old_study_loads(self):
        controller = model.LoadController()
        controller.from_study([{"id": "LC1", "type": "force", "target": {"part": "Pad", "sub": "Face1"},
                                "magnitude": 10.0}])
        self.assertEqual(controller.rows[0].type, "force")
        self.assertEqual(controller.rows[0].dof, ())


class TestDeckBoundary(unittest.TestCase):
    def mesh(self):
        mesh = deck.Mesh(nodes={}, elements={})
        for index in range(8):
            mesh.nodes[index + 1] = deck.Node(index + 1, float(index), 0.0,
                                               0.0 if index < 4 else 10.0)
        mesh.elements[1] = deck.Element(1, "C3D8", (1, 2, 3, 4, 5, 6, 7, 8))
        mesh.node_sets["FIX"] = {1, 2, 3, 4}
        return mesh

    def test_boundary_lines_for_fixed_dofs(self):
        text = deck.build({"title": "t",
                           "materials": {"M": {"E": 210000, "nu": 0.3, "density": 7.85e-9}},
                           "steps": [{"loads": [],
                                      "boundaries": [{"node_set": "FIX", "dof": [1, 2, 3],
                                                      "value": 0.0}]}],
                           "pretensions": [], "surfaces": [], "beam_bolt": None},
                          mesh=self.mesh())
        self.assertIn("*BOUNDARY", text)
        for nid in (1, 2, 3, 4):
            self.assertIn("%d, 1, 1, 0" % nid, text)
            self.assertIn("%d, 3, 3, 0" % nid, text)


class TestWarning(unittest.TestCase):
    def test_detects_fixed_condition(self):
        self.assertTrue(run_study._has_fixed_condition(
            {"loads": [{"type": "fixed", "dof": ["ux"]}]}))
        self.assertTrue(run_study._has_fixed_condition(
            {"constraints": [{"node_set": "FIX", "dof": [1]}]}))
        self.assertFalse(run_study._has_fixed_condition(
            {"loads": [{"type": "force"}], "constraints": []}))

    def test_warning_when_under_constrained(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            path.write_text(json.dumps({"loads": [{"type": "force"}], "constraints": []}))
            buffer = io.StringIO()
            with redirect_stderr(buffer):
                run_study._warn_if_under_constrained(str(path))
            self.assertIn("under-constrained", buffer.getvalue())
            path.write_text(json.dumps({"loads": [{"type": "fixed", "dof": ["ux"]}]}))
            buffer = io.StringIO()
            with redirect_stderr(buffer):
                run_study._warn_if_under_constrained(str(path))
            self.assertEqual(buffer.getvalue(), "")


try:
    from PySide2 import QtCore, QtWidgets
    BINDING = "PySide2"
except Exception:
    try:
        from PySide6 import QtCore, QtWidgets
        BINDING = "PySide6"
    except Exception:
        BINDING = None


@unittest.skipUnless(BINDING, "PySide2/PySide6 not available for offscreen UI tests")
class TestFixedUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def panel(self):
        from OptiFEM.ui import panels
        return panels.LoadsPanel(model.LoadController())

    def test_add_button_gating_and_add_fixed(self):
        from OptiFEM.ui import panels
        panel = self.panel()
        self.assertFalse(panel.fixed_button.isEnabled())
        panel.accept_pick("Pad", "Face6")
        self.assertTrue(panel.fixed_button.isEnabled())
        dialog = panels.LoadDialog("fixed", panel.picked)
        for name, box in dialog.dof_boxes.items():
            box.setChecked(name in ("ux", "uy"))
        values = dialog.values()
        dialog.deleteLater()
        self.assertEqual(values["dof"], ["ux", "uy"])
        panel.controller.add(type="fixed", **values)
        panel.refresh()
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 2).text(), "fixed")
        self.assertIn("ux", panel.table.item(0, 7).text())
        panel.controller.remove(panel.controller.rows[0].case_id)
        panel.refresh()
        self.assertEqual(panel.table.rowCount(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
