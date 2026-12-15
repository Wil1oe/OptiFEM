#!/usr/bin/env python3
"""Offscreen constructor smoke for the S2 panels (PySide2 or PySide6).

Run on a machine with Qt:

    QT_QPA_PLATFORM=offscreen freecadcmd -c "import runpy; runpy.run_path('tests/manual/qt_smoke.py', run_name='__main__')"

Builds StudyPanel, ParametersPanel, and PartsPanel against a fake document so a
Qt API mismatch (for example QTableWidget.setItemWidget) fails here instead of
in the operator's session.
"""

import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for candidate in (ROOT / "Mod", ROOT):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))


class Constraint:
    def __init__(self, name, value):
        self.Name = name
        self.Type = "Distance"
        self.Value = value


class Sketch:
    TypeId = "Sketcher::SketchObject"

    def __init__(self):
        self.Name = "Sketch"
        self.Constraints = [Constraint("boss_dia", 6.0)]
        self.PropertiesList = []

    def getDatum(self, index):
        return self.Constraints[int(index)].Value

    def setDatum(self, index, value):
        self.Constraints[int(index)].Value = value

    def setExpression(self, path, expression):
        self.expressions = getattr(self, "expressions", {})
        self.expressions[path] = expression


class Sheet:
    TypeId = "Spreadsheet::Sheet"

    def __init__(self):
        self.Name = "Params"
        self.cells = {"wall": 8.0}
        self.aliases = ["wall"]
        self.PropertiesList = []

    def getAliases(self):
        return list(self.aliases)

    def getCellFromAlias(self, alias):
        return "B1" if alias in self.aliases else None

    def getUsedCells(self):
        return list(self.cells)

    def getAlias(self, cell):
        index = list(self.cells).index(cell) if cell in self.cells else -1
        if 0 <= index < len(self.aliases):
            return self.aliases[index]
        return None

    def setAlias(self, cell, alias):
        index = list(self.cells).index(cell) if cell in self.cells else -1
        while len(self.aliases) <= index:
            self.aliases.append(None)
        self.aliases[index] = alias

    def get(self, key):
        return self.cells[key]

    def set(self, key, value):
        try:
            self.cells[key] = float(value)
        except (TypeError, ValueError):
            self.cells[key] = value


class Box:
    TypeId = "Part::Feature"

    def __init__(self):
        self.Name = "Plate"
        self.Length = 10.0
        self.expressions = {}
        self.PropertiesList = ["Length"]

    def setExpression(self, prop, expression):
        self.expressions[prop] = expression

    def getTypeIdOfProperty(self, prop):
        return "App::PropertyLength"


class Feature:
    def __init__(self, name, type_id, group=None, tip=None):
        self.Name = name
        self.TypeId = type_id
        self.Shape = None
        self.PropertiesList = []
        self.Group = group or []
        if tip is not None:
            self.Tip = tip


class Doc:
    def __init__(self):
        self.pad = Feature("Pad", "PartDesign::Pad")
        self.body = Feature("Body", "PartDesign::Body", [self.pad], self.pad)
        self.Objects = [Sheet(), Sketch(), Box(), self.pad, self.body]
        self.Name = "fake"

    def getObject(self, name):
        for obj in self.Objects:
            if obj.Name == name:
                return obj
        return None

    def addObject(self, type_id, name):
        obj = Sheet()
        obj.Name = name
        obj.TypeId = type_id
        obj.cells = {}
        obj.aliases = []
        self.Objects.append(obj)
        return obj

    def recompute(self):
        return True


def main():
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
    except Exception:
        from PySide2 import QtCore, QtGui, QtWidgets
    from OptiFEM.core.parts import PartRef
    from OptiFEM.core import contacts as contacts_core
    from OptiFEM.ui import contacts_model, model, panels

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    doc = Doc()

    parameters = model.ParametersController(doc)
    study = model.StudyController()
    materials = model.MaterialsController()
    materials.import_csv(ROOT / "tests" / "fixtures" / "materials" / "isotropic.csv")
    parts = model.PartsController(materials)

    loads = model.LoadController()
    study_panel = panels.StudyPanel(study, parameters, parts, loads)
    parameters_panel = panels.ParametersPanel(parameters, doc)
    parts_panel = panels.PartsPanel(parts, doc, materials)
    loads_panel = panels.LoadsPanel(loads, doc)

    parameters.refresh()
    # Fixed is derived: dropping the range auto-fixes the row, adding it back frees it.
    parameters.edit("wall", max=None)
    assert parameters.get("wall").fixed_reason == "no range"
    parameters.edit("wall", max=4.0)
    parameters.edit("wall", type="discrete", values=[6.0, 8.0])
    parameters_panel.refresh()
    parts.sync_solids([PartRef("Plate"), PartRef("Bolt")])
    parts.set_role("Bolt", "bolt")
    parts.set_material("Plate", "5083-H116")
    parts_panel.refresh()

    assert parameters_panel.table.rowCount() == len(parameters.rows)
    assert parts_panel.tree.topLevelItemCount() == 2

    # Type change must refresh the Step/Values cell immediately.
    for row_index in range(parameters_panel.table.rowCount()):
        if parameters_panel.table.item(row_index, 0).text() == "wall":
            widget = parameters_panel.table.cellWidget(row_index, 5)
            assert widget is None or "6" in widget.text() or "values" in widget.text()
            break

    # Working directory: valid folder accepted, non-directory rejected inline.
    with tempfile.TemporaryDirectory() as workdir:
        study.set_working_dir(workdir)
        study_panel.working_dir.setText(study.state.working_dir)
        assert study.state.working_dir == str(Path(workdir).resolve())
    try:
        study.set_working_dir("/definitely/not/a/directory")
        raise AssertionError("non-directory was accepted")
    except model.UiError:
        pass

    # Study load must mark the row fixed in the table itself, not just the model.
    s2_study = ROOT / "tests" / "fixtures" / "s2_ui" / "study.json"
    if s2_study.is_file():
        study.load(s2_study, parameters, parts)
        parameters_panel.autopopulate(force=True)
        checked = None
        for row_index in range(parameters_panel.table.rowCount()):
            if parameters_panel.table.item(row_index, 0).text() == "wall":
                checked = parameters_panel.table.item(row_index, 8).checkState()
                break
        assert checked == QtCore.Qt.Checked, "wall is not checked after study load"
    else:
        print("qt-smoke: skip study-load check: S0–S6 fixture removed by operator decision (tests/fixtures/s2_ui)", flush=True)

    # Loads: add force and weight, then verify the table and study round-trip.
    loads.add(type="force", part="Plate", sub="Face3", magnitude=1500.0,
              direction=(0.0, 0.0, -1.0), tag="factored")
    loads.add(type="weight", part="Bolt", magnitude=5.0)
    loads_panel.refresh()
    assert loads_panel.table.rowCount() == 2
    # Add buttons stay disabled until a fresh pick, then clear after use.
    assert not loads_panel.force_button.isEnabled()
    loads_panel.accept_pick("Plate", "Face3")
    assert loads_panel.force_button.isEnabled()
    loads_panel._clear_pick()
    assert not loads_panel.force_button.isEnabled()
    # A PartDesign feature resolves to its Body, not the hidden Pad.
    loads_panel.accept_pick("Pad", "Vertex2")
    assert loads_panel.picked["part"] == "Body", loads_panel.picked
    loads_panel._clear_pick()

    # Property -> spreadsheet promotion creates the sheet and rebinds the row.
    promoted = parameters.promote_to_spreadsheet("boss_dia")
    assert promoted.binding["kind"] == "spreadsheet", promoted.binding
    assert doc.getObject(promoted.binding["object"]) is not None
    exported = loads.to_study()
    restored = model.LoadController()
    restored.from_study(exported)
    assert [row.reference for row in restored.rows] == [row.reference for row in loads.rows]
    assert restored.rows[1].unit == "kg"

    # Materials button is inert until a part is selected.
    assert not parts_panel.materials_button.isEnabled()
    parts_panel.tree.setCurrentItem(parts_panel.tree.topLevelItem(0))
    assert parts_panel.materials_button.isEnabled()
    assert "Materials" in parts_panel.materials_button.text()

    # Autosave writes the full study, including parts and named loads.
    with tempfile.TemporaryDirectory() as study_dir:
        study.state.name = "qt-smoke"
        study.state.path = os.path.join(study_dir, "study.json")
        study_panel.autosave_now()
        assert os.path.isfile(study.state.path)
        saved = json.load(open(study.state.path, encoding="utf-8"))
        assert saved["parts"], "parts missing from autosave"
        assert saved["loads"] and saved["loads"][0].get("name")

    # Contacts review: table, low-confidence styling, freeze, safe highlight.
    graph = contacts_core.ContactGraph(
        parts=["Block", "Body"],
        pairs=[contacts_core.ContactPair(
                   a="Block", b="Body", type="contact", confidence=0.3,
                   evidence=contacts_core.ContactEvidence(distance=2.0,
                                                          face_a="Face1", face_b="Face2"),
                   flagged=True),
               contacts_core.ContactPair(
                   a="Block", b="Pad", type="contact", confidence=0.95,
                   evidence=contacts_core.ContactEvidence(distance=0.05,
                                                          face_a="Face3", face_b="Face4"))])
    contacts = contacts_model.ContactsController()
    contacts.from_graph(graph)
    contacts_panel = panels.ContactsPanel(contacts, doc)
    assert contacts_panel.table.rowCount() == 2
    cell = contacts_panel.table.item(0, 5)
    assert cell.text() == "flagged", cell.text()
    assert cell.background().color().name() == "#fff9c4"
    contacts_panel.table.selectRow(0)
    contacts_panel.highlight_selected()
    assert contacts_panel.status.text()
    # Dark mode: flagged rows keep explicit foreground/background contrast.
    dark = QtGui.QPalette()
    dark.setColor(QtGui.QPalette.Window, QtGui.QColor(30, 30, 30))
    dark.setColor(QtGui.QPalette.Base, QtGui.QColor(20, 20, 20))
    bg, fg = panels.ContactsPanel.flagged_colors(dark)
    assert bg != fg
    assert abs(bg.lightness() - fg.lightness()) > 60
    light_bg, light_fg = panels.ContactsPanel.flagged_colors()
    assert light_bg != light_fg
    flagged_item = contacts_panel.table.item(0, 5)
    assert flagged_item.text() == "flagged"
    assert flagged_item.foreground().color() != flagged_item.background().color()

    contacts_panel.accept()
    assert contacts.frozen
    assert contacts_panel.table.item(0, 5).text() == "accepted"
    contacts_panel.redetect()
    assert "frozen" in contacts_panel.status.text()

    # Model-folder workflow: discover study.json, load, never rewrite it.
    with tempfile.TemporaryDirectory() as folder:
        model_path = Path(folder) / "model.FCStd"
        model_path.write_bytes(b"<fcstd/>")
        discovery = model.StudyController()
        discovery.update(name="folder-smoke", base_document="model.FCStd")
        study_path = Path(folder) / "study.json"
        discovery.save(study_path)
        before = study_path.read_bytes()
        loaded = model.StudyController()
        result = loaded.load_for_model(str(model_path))
        assert result["status"] == "loaded", result
        assert loaded.default_save_path(str(model_path)) == str(study_path)
        assert study_path.read_bytes() == before, "auto-load rewrote study.json"

    # PartDesign: Body + Pad must render as one part, not two.
    pd_path = ROOT / "tests" / "fixtures" / "s2_ui" / "partdesign.FCStd"
    if pd_path.is_file():
        import FreeCAD
        pd_doc = FreeCAD.openDocument(str(pd_path))
        pd_parts = model.PartsController(materials)
        pd_panel = panels.PartsPanel(pd_parts, pd_doc, materials)
        pd_panel.refresh_solids()
        names = [pd_panel.tree.topLevelItem(i).text(0)
                 for i in range(pd_panel.tree.topLevelItemCount())]
        assert names == ["Body"], "PartDesign parts: %r" % (names,)
        FreeCAD.closeDocument(pd_doc.Name)
    app.processEvents()
    print("qt-smoke: PASS (%s)" % QtWidgets.QApplication.platformName(), flush=True)
    return 0


if __name__ == "__main__":
    result = 1
    try:
        result = main()
    except Exception:
        traceback.print_exc()
        print("qt-smoke: FAIL", flush=True)
    # FreeCAD's console may swallow SystemExit, so leave a durable marker too.
    (ROOT / "qt-smoke.result").write_text("PASS\n" if result == 0 else "FAIL\n",
                                          encoding="utf-8")
    sys.exit(result)
