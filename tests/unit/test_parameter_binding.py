"""T-094/T-097: parameter table Active binding (offscreen, id-based).

The Fixed column is gone (T-097): fixed status is derived, so Active is the only
per-row toggle. This suite keeps the T-094 guarantees for that control -
programmatic set, mouse click, keyboard toggle, rebuild, reorder, save/reload -
and asserts the table has no Fixed column.
"""

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

BINDING = None
try:
    from PySide2 import QtCore, QtGui, QtWidgets
    BINDING = "PySide2"
except Exception:
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
        BINDING = "PySide6"
    except Exception:
        QtCore = QtGui = QtWidgets = None

try:
    from PySide2 import QtTest
except Exception:
    try:
        from PySide6 import QtTest
    except Exception:
        QtTest = None

NAMES = ["Pad.Length", "Pad001.Length", "Pad002.Length", "Plate.Width", "Bracket.Height"]
GROUPS = ["Pad", "Pad001", "Pad002", "Plate", "Bracket"]
ACTIVE = 7
GROUP = 8
VALUE = 9


def _check_indicator_point(table, rect):
    """Centre of the cell's check indicator, as the style lays it out.

    T-214: a click must land on the indicator. Qt only toggles a checkable
    item when the release is inside the indicator rect, and for a text-less
    cell that rect sits at the left, not at the cell centre (the old target,
    which never toggled under the snap's PySide6 offscreen platform).
    """
    option = QtWidgets.QStyleOptionViewItem()
    option.rect = rect
    option.state = QtWidgets.QStyle.State_Enabled
    option.features = QtWidgets.QStyleOptionViewItem.HasCheckIndicator
    option.checkState = QtCore.Qt.Checked
    indicator = table.style().subElementRect(
        QtWidgets.QStyle.SE_ItemViewItemCheckIndicator, option, table)
    if indicator.isValid() and rect.contains(indicator.center()):
        return indicator.center()
    return QtCore.QPoint(rect.left() + 8, rect.center().y())


def click_cell(table, row, column):
    rect = table.visualRect(table.model().index(row, column))
    pos = _check_indicator_point(table, rect)
    if QtTest is not None:
        QtTest.QTest.mouseClick(table.viewport(), QtCore.Qt.LeftButton,
                                QtCore.Qt.NoModifier, pos)
        return
    press = QtGui.QMouseEvent(QtCore.QEvent.MouseButtonPress,
                              QtCore.QPointF(pos), QtCore.Qt.LeftButton,
                              QtCore.Qt.LeftButton, QtCore.Qt.NoModifier)
    release = QtGui.QMouseEvent(QtCore.QEvent.MouseButtonRelease,
                                QtCore.QPointF(pos), QtCore.Qt.LeftButton,
                                QtCore.Qt.NoButton, QtCore.Qt.NoModifier)
    QtWidgets.QApplication.sendEvent(table.viewport(), press)
    QtWidgets.QApplication.sendEvent(table.viewport(), release)


def key_space(table):
    if QtTest is not None:
        QtTest.QTest.keyClick(table, QtCore.Qt.Key_Space)
        return
    event = QtGui.QKeyEvent(QtCore.QEvent.KeyPress, QtCore.Qt.Key_Space,
                            QtCore.Qt.NoModifier)
    QtWidgets.QApplication.sendEvent(table, event)


@unittest.skipUnless(BINDING, "PySide2/PySide6 not available for offscreen UI tests")
class ParameterBindingCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        from OptiFEM.ui import model, panels
        self.model = model
        self.panels = panels
        self.controller = self.make_controller()
        self.panel = panels.ParametersPanel(self.controller)
        self.table = self.panel.table
        self.assertEqual(self.table.rowCount(), len(NAMES))

    def make_controller(self):
        class FakeController(self.model.ParametersController):
            def refresh(self):
                return self.rows

        controller = FakeController(None)
        for name, group in zip(NAMES, GROUPS):
            controller.rows.append(self.model.ParameterRow(
                name=name,
                binding={"kind": "property", "object": name.split(".")[0],
                         "property": name.split(".")[1]},
                type="continuous", unit="mm", min=16.0, max=24.0, group=group))
        controller.revision += 1
        return controller

    def state(self):
        return [row.active for row in self.controller.rows]

    def toggle(self, row, column=ACTIVE, checked=True):
        item = self.table.item(row, column)
        item.setCheckState(QtCore.Qt.Checked if checked else QtCore.Qt.Unchecked)
        QtWidgets.QApplication.processEvents()

    def test_no_fixed_column(self):
        headers = [self.table.horizontalHeaderItem(i).text()
                   for i in range(self.table.columnCount())]
        self.assertNotIn("Fixed", headers)
        self.assertEqual(headers, self.panels.ParametersPanel.COLUMNS)

    def test_fixed_status_is_read_only_text(self):
        self.controller.rows[1].min = None          # no range -> auto fixed
        self.controller.rows[1].infer_fixed()
        self.panel.refresh()
        self.assertTrue(self.controller.rows[1].fixed)
        self.assertIn("no range", self.table.item(1, 2).text())
        self.assertFalse(self.table.item(1, ACTIVE).flags()
                         & QtCore.Qt.ItemIsEditable)

    def test_active_toggles_only_that_row(self):
        for index in range(len(NAMES)):
            before = self.state()
            self.toggle(index, ACTIVE, checked=False)
            after = self.state()
            for position, active in enumerate(after):
                self.assertEqual(active, before[position] and position != index,
                                 "row %d active toggle leaked to row %d" % (index, position))
            self.toggle(index, ACTIVE, checked=True)
            self.assertEqual(self.state(), before)

    def test_click_toggle(self):
        click_cell(self.table, 2, ACTIVE)
        QtWidgets.QApplication.processEvents()
        self.assertFalse(self.controller.rows[2].active)
        self.assertTrue(self.controller.rows[1].active)
        self.assertTrue(self.controller.rows[3].active)

    def test_keyboard_toggle(self):
        self.table.setCurrentCell(3, ACTIVE)
        self.table.setFocus()
        key_space(self.table)
        QtWidgets.QApplication.processEvents()
        self.assertFalse(self.controller.rows[3].active, self.state())
        self.assertTrue(self.controller.rows[0].active)

    def test_rebuild_then_toggle(self):
        self.panel.refresh()
        self.toggle(2, ACTIVE, checked=False)
        self.assertFalse(self.controller.rows[2].active)
        self.assertTrue(self.controller.rows[0].active)
        self.assertTrue(self.controller.rows[1].active)

    def test_reorder_does_not_misroute(self):
        self.panel.refresh()
        self.controller.rows.reverse()     # stale table vs new controller order
        self.toggle(1, ACTIVE, checked=False)   # visual row 1 was built for Pad001
        by_name = {row.name: row for row in self.controller.rows}
        self.assertFalse(by_name["Pad001.Length"].active,
                         "visual row 1 must write its own parameter id")
        self.assertTrue(by_name[NAMES[2]].active, "no positional fallback")

    def test_save_reload_persists_per_id(self):
        self.toggle(2, ACTIVE, checked=False)
        study = [row.to_study() for row in self.controller.rows]
        for item, name in zip(study, NAMES):
            self.assertEqual(item["id"], name)
            self.assertIn("fixed", item)
        reloaded = self.make_controller()
        reloaded.from_study(study)
        by_name = {row.name: row for row in reloaded.rows}
        self.assertFalse(by_name["Pad002.Length"].active)
        self.assertTrue(by_name["Pad.Length"].active)
        panel = self.panels.ParametersPanel(reloaded)
        for index, name in enumerate(NAMES):
            self.assertEqual(panel.table.item(index, 0).text(), name)
            self.assertEqual(panel.table.item(index, GROUP).text(), GROUPS[index])

    def test_name_and_group_columns_do_not_shift(self):
        self.toggle(1, ACTIVE, checked=False)
        self.panel.refresh()
        for index, name in enumerate(NAMES):
            self.assertEqual(self.table.item(index, 0).text(), name)
            self.assertEqual(self.table.item(index, GROUP).text(), GROUPS[index])


if __name__ == "__main__":
    unittest.main(verbosity=2)
