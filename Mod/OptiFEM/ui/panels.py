"""Qt panels for the S2 UI slice.

Imported only from InitGui (or a panel factory) so that core modules and the
headless tests never need Qt. Every widget is a thin shell over ui/model.py.
"""

import os
import time

try:  # FreeCAD 1.x ships PySide6; 0.21 ships PySide2.
    from PySide6 import QtCore, QtGui, QtWidgets
except Exception:  # pragma: no cover - depends on the FreeCAD build
    from PySide2 import QtCore, QtGui, QtWidgets

from OptiFEM.core import contacts as contacts_core
from OptiFEM.ui import contacts_model, model

PANEL_TITLE = "OptiFEM"


def _button(text, slot):
    button = QtWidgets.QPushButton(text)
    button.clicked.connect(slot)
    return button


SURFACE_LABELS = {"Plane": "plane", "Cylinder": "cylinder", "Cone": "cone",
                  "Sphere": "sphere", "Torus": "torus"}


def surface_label(kind):
    return SURFACE_LABELS.get(kind, str(kind or "").lower() or "surface")


def describe_face_surface(document, part, sub):
    """Surface type of a picked face ('cylinder'), or '' when unknown."""
    try:
        face = document.getObject(part).Shape.getElement(sub)
    except Exception:
        return ""
    surface = getattr(face, "Surface", None)
    type_id = str(getattr(surface, "TypeId", "") or type(surface).__name__)
    for key in SURFACE_LABELS:
        if key in type_id:
            return surface_label(key)
    return ""


def describe_target(picked, count=None):
    """'Body.Face1 (cylinder, 74 nodes)' for the pick label and target cell."""
    part = (picked or {}).get("part", "")
    sub = (picked or {}).get("sub", "")
    surface = (picked or {}).get("surface", "")
    text = "%s.%s" % (part, sub) if sub else str(part or "(whole part)")
    if surface:
        text += " (%s)" % surface
    if count:
        text += ", %d nodes" % int(count)
    return text


class StudyPanel(QtWidgets.QWidget):
    """Name, base document, units, working directory, seed, save/load."""

    def __init__(self, controller=None, parameters=None, parts=None, loads=None,
                 contacts=None, parent=None):
        super().__init__(parent)
        self.controller = controller or model.StudyController()
        self.parameters = parameters
        self.parts = parts
        self.loads = loads
        self.contacts = contacts
        form = QtWidgets.QFormLayout(self)
        self.name = QtWidgets.QLineEdit(self.controller.state.name)
        self.document = QtWidgets.QLineEdit(self.controller.state.base_document)
        self.units = QtWidgets.QLabel(", ".join("%s=%s" % item for item in
                                                self.controller.state.units.items()))
        self.working_dir = QtWidgets.QLineEdit(self.controller.state.working_dir)
        self.seed = QtWidgets.QSpinBox()
        self.seed.setRange(-(2 ** 31), 2 ** 31 - 1)
        self.seed.setValue(int(self.controller.state.seed))
        form.addRow("Name", self.name)
        form.addRow("Base document", self.document)
        form.addRow("Units (fixed)", self.units)
        work_row = QtWidgets.QHBoxLayout()
        work_row.addWidget(self.working_dir)
        work_row.addWidget(_button("Browse…", self.browse_working_dir))
        form.addRow("Working directory", work_row)
        form.addRow("Seed", self.seed)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(_button("Save study.json", self.save))
        buttons.addWidget(_button("Save As…", self.save_as))
        buttons.addWidget(_button("Load study.json", self.load))
        form.addRow(buttons)
        self.status = QtWidgets.QLabel("")
        form.addRow(self.status)
        self._base_user_set = bool(self.controller.state.base_document) and \
            self.controller.state.base_document != model.DEFAULT_BASE
        self.document.textEdited.connect(self._mark_base_user_set)
        self.apply()
        self.autofill_base()
        self._model_path = ""
        self._dirty = False
        self._suppress_autosave = False
        self._workdir_user_set = False
        self._doc_poll = QtCore.QTimer(self)
        self._doc_poll.setInterval(1500)
        self._doc_poll.timeout.connect(self._on_document_change)
        self._doc_poll.start()
        self._autosave = QtCore.QTimer(self)
        self._autosave.setSingleShot(True)
        self._autosave.setInterval(500)
        self._autosave.timeout.connect(self.autosave_now)
        self._revisions = self._revision_snapshot()
        self._revision_poll = QtCore.QTimer(self)
        self._revision_poll.setInterval(1000)
        self._revision_poll.timeout.connect(self._check_revisions)
        self._revision_poll.start()
        self.name.textEdited.connect(lambda _text: self._mark_dirty())
        self.working_dir.textEdited.connect(self._mark_workdir_user_set)
        self.seed.valueChanged.connect(lambda _value: self._mark_dirty())

    def _revision_snapshot(self):
        return tuple(getattr(controller, "revision", 0)
                     for controller in (self.parameters, self.parts, self.loads)
                     if controller is not None)

    def _check_revisions(self):
        snapshot = self._revision_snapshot()
        if snapshot != self._revisions:
            self._revisions = snapshot
            self._mark_dirty()

    def _mark_workdir_user_set(self, _text):
        self._workdir_user_set = True
        self._mark_dirty()

    def _active_document_path(self):
        try:
            import FreeCADGui as Gui
            view = Gui.activeDocument()
            doc = view.Document if view is not None else None
        except Exception:
            return ""
        if doc is None:
            return ""
        return str(getattr(doc, "FileName", "") or "")

    def _refresh_fields(self):
        self.name.setText(self.controller.state.name)
        self.document.setText(self.controller.state.base_document)
        self.working_dir.setText(self.controller.state.working_dir)
        self.seed.setValue(int(self.controller.state.seed))

    def _on_document_change(self):
        """Default the working dir and discover study.json next to the model."""
        path = self._active_document_path()
        self.autofill_base()
        if not path or path == self._model_path:
            return
        self._model_path = path
        folder = model.model_folder(path)
        if folder and not self._workdir_user_set:
            try:
                self.controller.set_working_dir(folder)
                self.working_dir.setText(self.controller.state.working_dir)
            except model.UiError:
                pass
        if self._dirty:
            self.status.setText("Not auto-loading study.json: unsaved edits")
            return
        self._suppress_autosave = True
        try:
            result = self.controller.load_for_model(path, self.parameters,
                                                   self.parts, self.loads,
                                                   self.contacts)
        except Exception as exc:
            self.status.setText("study.json: %s" % exc)
            return
        finally:
            self._suppress_autosave = False
        if result["status"] == "loaded":
            self._refresh_fields()
            self._revisions = self._revision_snapshot()
            self._dirty = False
            self.status.setText("Loaded %s" % result["path"])
        elif result["status"] == "mismatch":
            self.status.setText("study.json base document does not match; skipped")

    def _mark_dirty(self):
        if self._suppress_autosave:
            return
        self._dirty = True
        if not self.controller.state.path:
            return
        self._autosave.start()

    def autosave_now(self):
        if self.parameters is None and self.parts is None and self.loads is None:
            return None
        path, error = self.controller.autosave(
            self.controller.state.path,
            self.parameters.to_study() if self.parameters else None,
            self.parts.to_study() if self.parts else None,
            self.loads.to_study() if self.loads else None,
            self.contacts.to_contacts() if self.contacts else None)
        if error:
            self.status.setText("Not saved: %s" % error)
        else:
            self._dirty = False
            self.status.setText("Saved %s" % time.strftime("%H:%M:%S"))
        return path

    def browse_working_dir(self):
        """Pick a directory; cancel leaves the field unchanged."""
        current = self.working_dir.text().strip()
        start = current if os.path.isdir(current) else os.path.expanduser("~")
        path = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Choose working directory", start)
        if not path:
            return
        try:
            value = self.controller.set_working_dir(path)
            self.working_dir.setText(value)
            self.status.setText("working directory: %s" % value)
        except model.UiError as exc:
            self.status.setText(str(exc))

    def _mark_base_user_set(self, _text):
        self._base_user_set = True

    def _active_document_name(self):
        try:
            import FreeCADGui as Gui
            view = Gui.activeDocument()
            if view is None:
                return ""
            doc = view.Document
            return str(getattr(doc, "FileName", "") or doc.Name)
        except Exception:
            return ""

    def autofill_base(self):
        """Fill an empty or placeholder base document from the active document."""
        text = self.document.text().strip()
        if self._base_user_set or (text and text != model.DEFAULT_BASE):
            return False
        name = self._active_document_name()
        if not name:
            return False
        if self.controller.autofill_base(name):
            self.document.setText(name)
            self._base_user_set = True
            self.status.setText("base document set to %s" % name)
            return True
        return False

    def showEvent(self, event):
        super().showEvent(event)
        self.autofill_base()

    def apply(self):
        """Push the form into the controller; False means the form is invalid."""
        try:
            self.controller.update(name=self.name.text(),
                                   base_document=self.document.text(),
                                   working_dir=self.working_dir.text(),
                                   seed=self.seed.value())
            self.status.setText(self.controller.summary())
            return True
        except model.UiError as exc:
            self.status.setText(str(exc))
            return False

    def save(self):
        """Save in place; a missing or unwritable path falls back to Save As."""
        if not self.apply():
            self.status.setText("cannot save: fix the study fields first")
            return
        path = self.controller.state.path
        if not path:
            self.status.setText("no study.json path yet: choose Save As…")
            self.save_as()
            return
        if os.path.isfile(path) and not os.access(path, os.W_OK):
            self.status.setText("%s is read-only: choose Save As…" % path)
            self.save_as()
            return
        self._write(path)

    def save_as(self):
        default = self.controller.default_save_path(self._model_path)
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save study as", default,
                                                        "Study (*.json)")
        if not path:
            return
        self._write(path)

    def _write(self, path):
        try:
            self.controller.save(path, self.parameters.to_study() if self.parameters else None,
                                 self.parts.to_study() if self.parts else None,
                                 self.loads.to_study() if self.loads else None,
                                 self.contacts.to_contacts() if self.contacts else None)
            result = getattr(self.controller, "last_save", {}) or {}
            written = result.get("written") or []
            fixed = result.get("skipped_fixed") or []
            blank = result.get("skipped_blank") or []
            self.status.setText(
                "saved %s written=%d skipped_fixed=%d skipped_blank=%d"
                % (path, len(written), len(fixed), len(blank)))
            self._revisions = self._revision_snapshot()
            self._dirty = False
        except Exception as exc:
            self.status.setText("save failed: %s" % exc)

    def load(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Load study", "",
                                                        "Study (*.json)")
        if not path:
            return
        try:
            self.controller.load(path, self.parameters, self.parts, self.loads,
                                 self.contacts)
            self._base_user_set = True
            self._workdir_user_set = True
            self._dirty = False
            self._revisions = self._revision_snapshot()
            self._refresh_fields()
            self.status.setText("loaded %s" % path)
        except Exception as exc:
            self.status.setText("load failed: %s" % exc)


class ParameterPicker(QtWidgets.QDialog):
    """List spreadsheet aliases, sketch constraints, and numeric properties."""

    def __init__(self, refs, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add parameter from model")
        self.refs = list(refs)
        layout = QtWidgets.QVBoxLayout(self)
        self.list = QtWidgets.QListWidget()
        for ref in self.refs:
            item = QtWidgets.QListWidgetItem("%s  (%s)  %s" % (ref.name, ref.kind, ref.key))
            item.setData(QtCore.Qt.UserRole, ref)
            self.list.addItem(item)
        layout.addWidget(self.list)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok
                                             | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected(self):
        item = self.list.currentItem()
        return item.data(QtCore.Qt.UserRole) if item else None


class DerivedDialog(QtWidgets.QDialog):
    """Expression and name with autocomplete and an inline error."""

    def __init__(self, entries=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add derived parameter")
        layout = QtWidgets.QFormLayout(self)
        self.expression = QtWidgets.QLineEdit()
        self.expression.setPlaceholderText("wall*2")
        self._names = {}
        labels = []
        for entry in entries or []:
            if isinstance(entry, dict):
                name = entry.get("name", "")
                label = entry.get("label") or name
            else:
                name = label = str(entry)
            if not name:
                continue
            self._names[label] = name
            labels.append(label)
        if labels:
            completer = QtWidgets.QCompleter(sorted(labels), self.expression)
            completer.setCaseSensitivity(QtCore.Qt.CaseInsensitive)
            completer.setCompletionMode(QtWidgets.QCompleter.PopupCompletion)
            completer.setFilterMode(QtCore.Qt.MatchContains)
            completer.activated[str].connect(self._insert_name)
            self.expression.setCompleter(completer)
            popup = completer.popup()
            if popup is not None:
                longest = max(len(label) for label in labels)
                popup.setMinimumWidth(max(380, longest * 9 + 48))
        self.name = QtWidgets.QLineEdit()
        layout.addRow("Expression", self.expression)
        layout.addRow("Name", self.name)
        self.error = QtWidgets.QLabel("")
        self.error.setStyleSheet("color: #b00020;")
        layout.addRow(self.error)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok
                                             | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.validate)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        self.expression.setFocus()

    def _insert_name(self, label):
        """Insert the clean parameter name, never the 'name — source' label."""
        name = self._names.get(label, label.split(" — ")[0].strip())
        self.expression.setText(name)
        self.expression.setFocus()

    def validate(self):
        expression = self.expression.text().strip()
        if not expression:
            self.error.setText("Expression is required.")
            self.expression.setFocus()
            return
        if not self.name.text().strip():
            self.error.setText("Name is required.")
            self.name.setFocus()
            return
        self.accept()

    def values(self):
        return self.name.text().strip(), self.expression.text().strip()


class ParametersPanel(QtWidgets.QWidget):
    """Parameter table plus a mini spreadsheet for the bound cells."""

    COLUMNS = ["Name", "Binding", "Type", "Min", "Max", "Step/Values", "Unit",
               "Active", "Group", "Value"]

    def __init__(self, controller=None, document=None, parent=None):
        super().__init__(parent)
        self.controller = controller or model.ParametersController(document)
        layout = QtWidgets.QVBoxLayout(self)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(_button("Add from model", self.add_from_model))
        buttons.addWidget(_button("Add derived", self.add_derived))
        self.promote_button = _button("Add to spreadsheet", self.promote_to_spreadsheet)
        buttons.addWidget(self.promote_button)
        buttons.addWidget(_button("Remove", self.remove))
        layout.addLayout(buttons)
        self.table = QtWidgets.QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.cellChanged.connect(self.on_cell_changed)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setMaximumSectionSize(260)
        header.setStretchLastSection(False)
        self.table.setHorizontalScrollMode(QtWidgets.QAbstractItemView.ScrollPerPixel)
        self.table.verticalHeader().setVisible(False)
        self.table.setSizePolicy(QtWidgets.QSizePolicy.Expanding,
                                 QtWidgets.QSizePolicy.Expanding)
        self.table.setMinimumHeight(140)
        layout.addWidget(self.table, 3)
        grid_hint = QtWidgets.QLabel(
            "Mini spreadsheet: each row is one parameter bound to a FreeCAD Spreadsheet. "
            "Cell 'B1' is a spreadsheet cell, and an alias (for example 'wall') is a name "
            "for that cell. Editing the Value column writes the real Spreadsheet cell; the "
            "parameter table above and any sketch or model using it update on recompute.")
        grid_hint.setWordWrap(True)
        grid_hint.setMinimumHeight(44)
        grid_hint.setSizePolicy(QtWidgets.QSizePolicy.Preferred,
                                QtWidgets.QSizePolicy.Minimum)
        grid_hint.setToolTip("An alias is a stable name for a cell, so 'wall' means "
                             "Params.B1. Typing a new value here calls document.write_parameter "
                             "and refreshes the table.")
        layout.addWidget(grid_hint)
        self.grid = QtWidgets.QTableWidget(0, 4)
        self.grid.setMinimumHeight(90)
        self.grid.setHorizontalHeaderLabels(["Spreadsheet", "Cell", "Alias", "Value"])
        self.grid.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        self.grid.verticalHeader().setVisible(False)
        self.grid.setSizePolicy(QtWidgets.QSizePolicy.Expanding,
                                QtWidgets.QSizePolicy.Expanding)
        self.grid.cellChanged.connect(self.on_grid_changed)
        layout.addWidget(self.grid, 2)
        self.status = QtWidgets.QLabel("")
        layout.addWidget(self.status)
        self._document_name = None
        self._revision = 0
        # One-shot discovery: a document is populated once, on open/import.
        self._populated = set()
        self.autopopulate(force=True)

    def _active_document(self):
        try:
            import FreeCADGui as Gui
            return Gui.activeDocument().Document
        except Exception:
            return None

    def showEvent(self, event):
        super().showEvent(event)
        self.autopopulate()

    def autopopulate(self, force=False):
        """Populate the table once per document, then only redraw.

        Refresh, save, tab switch, and reload must never re-add rows: a deleted
        parameter stays deleted and edits survive. Only an explicit force (study
        import) or a new document name discovers parameters again.
        """
        if self.controller.revision != self._revision:
            self._revision = self.controller.revision
            self.refresh()
            return
        document = self._active_document()
        name = getattr(document, "Name", None) if document is not None else None
        if not force and name in self._populated:
            return
        self._document_name = name
        if document is not None:
            self.controller.doc = document
        try:
            self.controller.refresh()
            self._populated.add(name)
            self.status.setText("%d parameter(s) from %s"
                                % (len(self.controller.rows), name or "no document"))
        except Exception as exc:
            self.status.setText("cannot list parameters: %s" % exc)
        self._revision = self.controller.revision
        self.refresh()

    @staticmethod
    def _mix(foreground, background, alpha):
        return QtGui.QColor(
            int(foreground.red() * alpha + background.red() * (1.0 - alpha)),
            int(foreground.green() * alpha + background.green() * (1.0 - alpha)),
            int(foreground.blue() * alpha + background.blue() * (1.0 - alpha)))

    @classmethod
    def _luminance(cls, color):
        def channel(value):
            value = value / 255.0
            return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        return (0.2126 * channel(color.red()) + 0.7152 * channel(color.green())
                + 0.0722 * channel(color.blue()))

    @classmethod
    def _contrast(cls, first, second):
        high = max(cls._luminance(first), cls._luminance(second))
        low = min(cls._luminance(first), cls._luminance(second))
        return (high + 0.05) / (low + 0.05)

    def _fixed_brush(self):
        """Muted but readable foreground, derived from the widget palette.

        Starts at 62% of the palette text colour over the table background and
        lightens/darkens until the contrast is at least 3.2:1, so the row reads
        on both light and dark themes without a hard-coded grey.
        """
        palette = self.table.palette()
        text = palette.color(QtGui.QPalette.Active, QtGui.QPalette.Text)
        background = palette.color(QtGui.QPalette.Base)
        if background.alpha() == 0:
            background = palette.color(QtGui.QPalette.Window)
        for alpha in (0.62, 0.70, 0.78, 0.86, 0.92, 1.0, 0.55, 0.48, 0.40,
                      0.32, 0.25, 0.18, 0.12):
            candidate = self._mix(text, background, alpha)
            if self._contrast(candidate, background) >= 3.2:
                return QtGui.QBrush(candidate)
        return QtGui.QBrush(text)

    def refresh(self):
        self.table.blockSignals(True)
        rows = self.controller.table()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            values = [row["name"], row["binding"],
                      self.controller._type_label(row),
                      row["min"], row["max"], row["step"],
                      row["unit"], row["active"], row["group"],
                      row["value"]]
            for column, value in enumerate(values):
                if column == 7:
                    item = QtWidgets.QTableWidgetItem()
                    item.setFlags(QtCore.Qt.ItemIsUserCheckable | QtCore.Qt.ItemIsEnabled)
                    item.setCheckState(QtCore.Qt.Checked if value else QtCore.Qt.Unchecked)
                else:
                    item = QtWidgets.QTableWidgetItem("" if value is None else str(value))
                    if column not in (0, 9):
                        item.setFlags(item.flags() | QtCore.Qt.ItemIsEditable)
                if column in (0, 9) or not row["editable"]:
                    item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
                if row.get("fixed"):
                    # Palette-aware: italic + muted palette foreground, no hard
                    # coded grey (unreadable on a dark theme).
                    font = item.font()
                    font.setItalic(True)
                    item.setFont(font)
                    item.setForeground(self._fixed_brush())
                if column == 2 and row.get("fixed"):
                    item.setToolTip("Not sampled: %s. Fill the missing fields to "
                                    "make it a free parameter." % row["fixed_reason"])
                # Stable parameter id: handlers must never infer the parameter
                # from the visual row index (rows can be rebuilt or reordered).
                item.setData(QtCore.Qt.UserRole, row["name"])
                self.table.setItem(index, column, item)
            combo = QtWidgets.QComboBox()
            combo.addItems(model.PARAMETER_TYPES)
            combo.setCurrentText(row["type"])
            if row.get("fixed"):
                combo.setToolTip("auto-fixed: %s" % row["fixed_reason"])
            combo.currentTextChanged.connect(
                lambda text, name=row["name"]: self.on_type_changed(name, text))
            self.table.setCellWidget(index, 2, combo)
        widths = self.controller.column_width_hints()
        for column, width in enumerate(widths):
            self.table.setColumnWidth(column, width)
        self.table.blockSignals(False)
        self._revision = self.controller.revision
        self.refresh_grid()

    def on_type_changed(self, name, type_name):
        try:
            self.controller.edit(name, type=type_name)
            self.status.setText("%s is now %s" % (name, type_name))
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def refresh_grid(self):
        self.grid.blockSignals(True)
        cells = [row for row in self.controller.rows
                 if row.binding.get("kind") == "spreadsheet"]
        self.grid.setRowCount(len(cells))
        for index, row in enumerate(cells):
            binding = row.binding
            cell = binding.get("cell") or "(cell not set)"
            alias = binding.get("alias") or ""
            self.grid.setItem(index, 0, QtWidgets.QTableWidgetItem(
                str(binding.get("object", ""))))
            self.grid.setItem(index, 1, QtWidgets.QTableWidgetItem(cell))
            self.grid.setItem(index, 2, QtWidgets.QTableWidgetItem(alias or "no alias"))
            value_item = QtWidgets.QTableWidgetItem(str(row.value))
            value_item.setToolTip("Editing this writes %s.%s through core/document.py"
                                  % (binding.get("object", ""), cell))
            self.grid.setItem(index, 3, value_item)
        self.grid.blockSignals(False)

    def add_from_model(self):
        doc = self.controller.doc
        if doc is None:
            self.status.setText("no document is open")
            return
        from OptiFEM.core import document as document_mod
        picker = ParameterPicker(document_mod.list_parameters(doc), self)
        if picker.exec() != QtWidgets.QDialog.Accepted:
            return
        ref = picker.selected()
        try:
            self.controller.add_from_model(ref)
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def add_derived(self):
        dialog = DerivedDialog(self.controller.expression_catalog(), self)
        if dialog.exec() != QtWidgets.QDialog.Accepted:
            return
        name, expression = dialog.values()
        try:
            self.controller.add_derived(name, expression)
            self.status.setText("added derived parameter %s" % name)
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def promote_to_spreadsheet(self):
        selected = self.table.currentRow()
        rows = self.controller.table()
        if selected < 0 or selected >= len(rows):
            self.status.setText("select a parameter first")
            return
        name = rows[selected]["name"]
        try:
            row = self.controller.promote_to_spreadsheet(name)
            self.status.setText("%s now writes %s.%s (alias %s)"
                                % (name, row.binding["object"], row.binding["cell"],
                                   row.binding["alias"]))
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def remove(self):
        selected = self.table.currentRow()
        rows = self.controller.table()
        if selected < 0 or selected >= len(rows):
            return
        try:
            self.controller.remove(rows[selected]["name"])
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def parameter_name_at(self, row):
        """Resolve the stable parameter id stored on the row's items."""
        for column in (0, 7, 8, 9):
            item = self.table.item(row, column)
            if item is not None:
                name = item.data(QtCore.Qt.UserRole)
                if name:
                    return name
        return None

    def on_cell_changed(self, row, column):
        name = self.parameter_name_at(row)
        if not name:
            return
        item = self.table.item(row, column)
        if item is None:
            return
        if column == 9:
            return
        checked = item.checkState() == QtCore.Qt.Checked
        text = item.text().strip()
        fields = {3: "min", 4: "max", 6: "unit", 8: "group"}
        try:
            if column == 7:
                self.controller.set_active(name, checked)
            elif column in fields:
                value = text if column == 6 else (float(text) if text else None)
                self.controller.edit(name, **{fields[column]: value})
            elif column == 5:
                if (self.controller.get(name) or model.ParameterRow("", {})).type in ("discrete", "categorical"):
                    self.controller.edit(name, values=[v.strip() for v in text.split(",") if v.strip()])
                else:
                    self.controller.edit(name, step=float(text))
            elif column == 2:
                self.controller.edit(name, type=text)
        except (model.UiError, ValueError) as exc:
            self.status.setText(str(exc))
        self.refresh()

    def on_grid_changed(self, row, column):
        if column != 3:
            return
        cells = [entry for entry in self.controller.rows
                 if entry.binding.get("kind") == "spreadsheet"]
        if row < 0 or row >= len(cells):
            return
        item = self.grid.item(row, 3)
        if item is None:
            return
        try:
            value = float(item.text())
            self.controller.set_value(cells[row].name, value)
            self.status.setText("wrote %s = %s" % (cells[row].name, value))
            self.refresh()
        except (model.UiError, ValueError) as exc:
            self.status.setText(str(exc))


class MaterialDialog(QtWidgets.QDialog):
    """Import a CSV, preview it, assign to a part, choose the axis."""

    def __init__(self, materials=None, part=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Materials")
        self.materials = materials or model.MaterialsController()
        self.part = part
        layout = QtWidgets.QVBoxLayout(self)
        line = QtWidgets.QHBoxLayout()
        self.path = QtWidgets.QLineEdit(self.materials.source)
        line.addWidget(self.path)
        line.addWidget(_button("Browse", self.browse))
        line.addWidget(_button("Import", self.import_csv))
        layout.addLayout(line)
        self.table = QtWidgets.QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Name", "Model", "E", "Density", "Friction"])
        layout.addWidget(self.table)
        form = QtWidgets.QFormLayout()
        self.material = QtWidgets.QComboBox()
        self.material.addItems(self.materials.names())
        self.axis = QtWidgets.QComboBox()
        self.axis.addItems(list(model.materials_mod.AXES))
        self.material.currentTextChanged.connect(self.update_axis_state)
        form.addRow("Assign material", self.material)
        form.addRow("Orthotropic axis", self.axis)
        layout.addLayout(form)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok
                                             | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    def browse(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Materials CSV", "",
                                                        "CSV (*.csv)")
        if path:
            self.path.setText(path)

    def import_csv(self):
        try:
            self.materials.import_csv(self.path.text())
            self.refresh()
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Materials", str(exc))

    def refresh(self):
        rows = self.materials.preview()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            values = [row["name"], row["model"], row["E"], row["density"], row["friction"]]
            for column, value in enumerate(values):
                self.table.setItem(index, column,
                                   QtWidgets.QTableWidgetItem("" if value is None else str(value)))
        self.material.clear()
        self.material.addItems(self.materials.names())
        if self.part is not None and self.part.material:
            position = self.material.findText(self.part.material)
            if position >= 0:
                self.material.setCurrentIndex(position)

    def update_axis_state(self, name=None):
        data = self.materials.get(name if name is not None else self.material.currentText())
        self.axis.setEnabled(bool(data and data.get("model") == "orthotropic"))
        if data and data.get("model") == "orthotropic":
            self.axis.setToolTip("Choose how the orthotropic axes follow the part")
        else:
            self.axis.setToolTip("Axis applies only to orthotropic materials")

    def selection(self):
        return self.material.currentText(), self.axis.currentText()


class ContactOverrideDialog(QtWidgets.QDialog):
    def __init__(self, row, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Override contact pair")
        layout = QtWidgets.QFormLayout(self)
        self.type = QtWidgets.QComboBox()
        self.type.addItems(contacts_core.CONTACT_TYPES)
        self.type.setCurrentText(row.type)
        self.face_a = QtWidgets.QLineEdit(row.face_a)
        self.face_b = QtWidgets.QLineEdit(row.face_b)
        self.friction = QtWidgets.QDoubleSpinBox()
        self.friction.setRange(0.0, 2.0)
        self.friction.setDecimals(3)
        self.friction.setSpecialValueText("default")
        if row.friction is not None:
            self.friction.setValue(float(row.friction))
        layout.addRow("Type", self.type)
        layout.addRow("Face A", self.face_a)
        layout.addRow("Face B", self.face_b)
        layout.addRow("Friction", self.friction)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok
                                             | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def values(self):
        return {"type": self.type.currentText(),
                "face_a": self.face_a.text().strip(),
                "face_b": self.face_b.text().strip(),
                "friction": self.friction.value() or None}


class ContactsPanel(QtWidgets.QWidget):
    """Contact proposals with confidence flagging, overrides, and freeze."""

    COLUMNS = ["Part A", "Part B", "Type", "Friction", "Confidence", "Status"]

    def __init__(self, controller=None, document=None, parent=None):
        super().__init__(parent)
        self.controller = controller or contacts_model.ContactsController()
        self.document = document
        layout = QtWidgets.QVBoxLayout(self)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(_button("Re-detect", self.redetect))
        buttons.addWidget(_button("Override…", self.override))
        self.accept_button = _button("Accept contacts", self.accept)
        buttons.addWidget(self.accept_button)
        buttons.addWidget(_button("Unlock", self.unlock))
        layout.addLayout(buttons)
        self.summary = QtWidgets.QLabel("")
        layout.addWidget(self.summary)
        self.table = QtWidgets.QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setMaximumSectionSize(260)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.itemSelectionChanged.connect(self.highlight_selected)
        layout.addWidget(self.table)
        self.status = QtWidgets.QLabel("")
        layout.addWidget(self.status)
        self.refresh()

    @staticmethod
    def flagged_colors(palette=None):
        """Warning colours with explicit contrast for light and dark palettes."""
        palette = palette or QtWidgets.QApplication.palette()
        dark = palette.window().color().lightness() < 128
        if dark:
            return QtGui.QColor(120, 92, 0), QtGui.QColor(255, 249, 196)
        return QtGui.QColor(255, 249, 196), QtGui.QColor(32, 32, 32)

    def _active_document(self):
        try:
            import FreeCADGui as Gui
            return Gui.activeDocument().Document
        except Exception:
            return None

    def refresh(self):
        rows = self.controller.table()
        self.table.setRowCount(len(rows))
        self.table.blockSignals(True)
        for index, row in enumerate(rows):
            values = [row["a"], row["b"], row["type"],
                      "" if row["friction"] is None else row["friction"],
                      "%.2f" % row["confidence"], row["status"]]
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem("" if value is None else str(value))
                item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
                if row["status"] == "flagged":
                    background, foreground = self.flagged_colors()
                    item.setBackground(QtGui.QBrush(background))
                    item.setForeground(QtGui.QBrush(foreground))
                self.table.setItem(index, column, item)
        self.table.blockSignals(False)
        low = len(self.controller.low_confidence())
        state = "frozen" if self.controller.frozen else "proposed"
        self.summary.setText("%d pair(s), %d low-confidence, graph %s"
                             % (len(rows), low, state))
        self.accept_button.setEnabled(not self.controller.frozen)

    def _row(self):
        index = self.table.currentRow()
        rows = sorted(self.controller.rows, key=lambda row: (row.a, row.b))
        if index < 0 or index >= len(rows):
            return None
        return rows[index]

    def highlight_selected(self):
        row = self._row()
        if row is None:
            return
        targets = self.controller.highlight_targets(row)
        if not targets:
            self.status.setText("no face evidence for this pair")
            return
        try:
            import FreeCADGui as Gui
            view = Gui.activeDocument()
        except Exception:
            self.status.setText("no 3D view; %s not highlighted" % (row.a,))
            return
        if view is None:
            self.status.setText("no active document; selection not highlighted")
            return
        try:
            Gui.Selection.clearSelection(view.Document.Name)
            for part, face in targets:
                Gui.Selection.addSelection(view.Document.Name, part, face)
            self.status.setText("highlighted %s / %s" % (row.a, row.b))
        except Exception as exc:
            self.status.setText("highlight failed: %s" % exc)

    def accept(self):
        try:
            when = self.controller.accept()
            self.status.setText("contacts accepted; graph frozen at %s" % when)
            self.refresh()
        except contacts_model.ContactsError as exc:
            self.status.setText(str(exc))

    def unlock(self):
        self.controller.unlock()
        self.status.setText("graph unlocked; re-detection allowed")
        self.refresh()

    def override(self):
        row = self._row()
        if row is None:
            self.status.setText("select a pair first")
            return
        dialog = ContactOverrideDialog(row, self)
        if dialog.exec() != QtWidgets.QDialog.Accepted:
            return
        try:
            self.controller.set_override(row.a, row.b, **dialog.values())
            self.status.setText("override saved for %s / %s" % (row.a, row.b))
            self.refresh()
        except contacts_model.ContactsError as exc:
            self.status.setText(str(exc))

    def redetect(self):
        document = self.document or self._active_document()
        if document is None:
            self.status.setText("open a document before re-detecting")
            return
        if self.controller.frozen:
            self.status.setText("graph is frozen; unlock before re-detecting")
            return
        try:
            graph = contacts_core.propose_pairs(document)
            self.controller.redetect(graph)
            self.status.setText("re-detected %d candidate(s)" % len(self.controller.rows))
            self.refresh()
        except Exception as exc:
            self.status.setText("re-detection failed: %s" % exc)


class PickDialog(QtWidgets.QDialog):
    """Non-modal pick: select in the 3D view, then press Use selection."""

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.setWindowTitle("Pick a face or point")
        self.setWindowModality(QtCore.Qt.NonModal)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(QtWidgets.QLabel(
            "1. Select a face or vertex in the 3D view. "
            "2. Press Use selection; Add force and Add weight then enable."))
        self.error = QtWidgets.QLabel("")
        self.error.setStyleSheet("color: #b00020;")
        layout.addWidget(self.error)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok
                                             | QtWidgets.QDialogButtonBox.Cancel)
        buttons.button(QtWidgets.QDialogButtonBox.Ok).setText("Use selection")
        buttons.accepted.connect(self.use_selection)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def use_selection(self):
        if self.panel.capture_selection():
            self.accept()
        else:
            self.error.setText(self.panel.status.text() or "Nothing is selected.")


class LoadsPanel(QtWidgets.QWidget):
    """Force and weight cases with face/point picking and stable references."""

    COLUMNS = ["Case", "Name", "Type", "Part", "Target", "Magnitude", "Unit",
               "Direction", "Moment", "Tag"]

    def __init__(self, controller=None, document=None, parent=None):
        super().__init__(parent)
        self.controller = controller or model.LoadController()
        self.document = document
        layout = QtWidgets.QVBoxLayout(self)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(_button("Pick face/point", self.pick))
        self.force_button = _button("Add force", lambda: self.add_case("force"))
        self.weight_button = _button("Add weight", lambda: self.add_case("weight"))
        self.fixed_button = _button("Add fixed / fixture", lambda: self.add_case("fixed"))
        self.force_button.setEnabled(False)
        self.weight_button.setEnabled(False)
        self.fixed_button.setEnabled(False)
        buttons.addWidget(self.force_button)
        buttons.addWidget(self.weight_button)
        buttons.addWidget(self.fixed_button)
        buttons.addWidget(_button("Remove", self.remove))
        layout.addLayout(buttons)
        self.selection_label = QtWidgets.QLabel(
            "Pick a face or point first; Add force and Add weight stay disabled until then.")
        layout.addWidget(self.selection_label)
        self.table = QtWidgets.QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setMaximumSectionSize(260)
        self.table.verticalHeader().setVisible(False)
        self.table.setSizePolicy(QtWidgets.QSizePolicy.Expanding,
                                 QtWidgets.QSizePolicy.Expanding)
        layout.addWidget(self.table)
        self.status = QtWidgets.QLabel("")
        layout.addWidget(self.status)
        self.picked = None
        self._revision = self.controller.revision
        self._poll = QtCore.QTimer(self)
        self._poll.setInterval(1500)
        self._poll.timeout.connect(self.autopopulate)
        self._poll.start()
        self.refresh()

    def _active_document(self):
        try:
            import FreeCADGui as Gui
            return Gui.activeDocument().Document
        except Exception:
            return None

    def autopopulate(self):
        """Normalise stored targets to final solids when loads change."""
        if self.controller.revision == self._revision:
            return
        self._revision = self.controller.revision
        document = self.document or self._active_document()
        self.controller.normalize_parts(document)
        self.refresh()

    def _clear_pick(self):
        self.picked = None
        self.force_button.setEnabled(False)
        self.weight_button.setEnabled(False)
        self.fixed_button.setEnabled(False)
        self.selection_label.setText("Pick a face or point first; Add force, Add weight and "
                                     "Add fixed stay disabled until then.")

    def accept_pick(self, part, sub):
        """Store a fresh target and highlight it in the active document."""
        if not part or not sub:
            self._clear_pick()
            self.status.setText("Pick a face or point first.")
            return None
        if sub.startswith("Edge"):
            self._clear_pick()
            self.status.setText(
                "target %s.%s is an edge; select a face instead" % (part, sub))
            return None
        kind = "point" if sub.startswith("Vertex") else "face"
        document = self.document or self._active_document()
        part = self.controller.resolve_part_name(document, part)
        surface = ""
        if kind == "face" and document is not None:
            surface = describe_face_surface(document, part, sub)
        self.picked = {"part": str(part), "sub": str(sub), "kind": kind,
                       "surface": surface}
        doc_name = None
        try:
            import FreeCADGui as Gui
            view = Gui.activeDocument()
            doc_name = view.Document.Name if view is not None else None
            if doc_name:
                Gui.Selection.clearSelection(doc_name)
                Gui.Selection.addSelection(doc_name, self.picked["part"], self.picked["sub"])
        except Exception:
            pass
        self.force_button.setEnabled(True)
        self.weight_button.setEnabled(True)
        self.fixed_button.setEnabled(True)
        self.selection_label.setText("Picked %s" % describe_target(self.picked))
        self.status.setText("")
        return self.picked

    def capture_selection(self):
        """Read the current 3D selection from the active document."""
        try:
            import FreeCADGui as Gui
            view = Gui.activeDocument()
        except Exception:
            self.status.setText("The GUI is not available; picking needs the 3D view.")
            return False
        if view is None:
            self.status.setText("Open a document before picking a face or point.")
            return False
        doc = view.Document
        self._clear_pick()
        try:
            selection = Gui.Selection.getSelectionEx(doc.Name)
        except Exception as exc:
            self.status.setText("cannot read the selection: %s" % exc)
            return False
        if not selection:
            self.status.setText("Pick a face or point first.")
            return False
        selected = selection[0]
        sub = (selected.SubElementNames or [""])[0]
        if not sub:
            self.status.setText("The selection has no face or point; pick a face or vertex.")
            return False
        self.accept_pick(selected.ObjectName, sub)
        return True

    def pick(self):
        """Start a pick: select in the 3D view, then confirm in the dialog."""
        try:
            import FreeCADGui as Gui
            view = Gui.activeDocument()
        except Exception:
            self.status.setText("The GUI is not available; picking needs the 3D view.")
            return
        if view is None:
            self._clear_pick()
            self.status.setText("Open a document before picking a face or point.")
            return
        self._clear_pick()
        self.status.setText("Select a face or point in the 3D view, then press Use selection.")
        dialog = PickDialog(self)
        dialog.show()
        self._pick_dialog = dialog

    def add_case(self, type_name):
        if not self.picked:
            self.status.setText("Pick a face or point first.")
            return
        dialog = LoadDialog(type_name, self.picked, self)
        if dialog.exec() != QtWidgets.QDialog.Accepted:
            return
        values = dialog.values()
        values["surface"] = self.picked.get("surface", "")
        try:
            self.controller.add(type=type_name, **values)
            self._clear_pick()
            self.status.setText("added %s load; pick again for the next case" % type_name)
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def remove(self):
        selected = self.table.currentRow()
        rows = self.controller.table()
        if selected < 0 or selected >= len(rows):
            return
        try:
            self.controller.remove(rows[selected]["id"])
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def refresh(self):
        rows = self.controller.table()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            target = describe_target({"part": row["part"], "sub": row["sub"],
                                      "surface": row.get("surface", "")})
            values = [row["id"], row["name"], row["type"], row["part"], target,
                      row["magnitude"], row["unit"], row["direction"],
                      "" if row["moment"] is None else row["moment"], row["tag"]]
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem("" if value is None else str(value))
                item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
                self.table.setItem(index, column, item)


class LoadDialog(QtWidgets.QDialog):
    def __init__(self, type_name, picked=None, parent=None):
        super().__init__(parent)
        self.type_name = type_name
        titles = {"force": "Add force load", "weight": "Add weight load",
                  "fixed": "Add fixed / fixture"}
        self.setWindowTitle(titles.get(type_name, "Add load"))
        layout = QtWidgets.QFormLayout(self)
        self.name = QtWidgets.QLineEdit("")
        self.name.setPlaceholderText("optional, e.g. Payload")
        self.part = QtWidgets.QLineEdit((picked or {}).get("part", ""))
        self.sub = QtWidgets.QLineEdit((picked or {}).get("sub", ""))
        self.magnitude = QtWidgets.QDoubleSpinBox()
        self.magnitude.setRange(0.0, 1e12)
        self.magnitude.setDecimals(3)
        self.magnitude.setValue(1000.0 if type_name == "force" else 10.0)
        self.direction = QtWidgets.QLineEdit("0, 0, -1")
        self.edge = QtWidgets.QLineEdit("")
        self.moment = QtWidgets.QDoubleSpinBox()
        self.moment.setRange(0.0, 1e12)
        self.moment.setDecimals(3)
        self.moment.setSpecialValueText("none")
        self.tag = QtWidgets.QComboBox()
        self.tag.addItems(model.LOAD_TAGS)
        layout.addRow("Name (optional)", self.name)
        layout.addRow("Part", self.part)
        self.dof_boxes = {}
        self.value = QtWidgets.QDoubleSpinBox()
        self.value.setRange(-1e12, 1e12)
        self.value.setDecimals(6)
        if type_name == "fixed":
            layout.addRow("Face/point", self.sub)
            dof_row = QtWidgets.QHBoxLayout()
            for name in model.DOF_NAMES:
                box = QtWidgets.QCheckBox(name)
                box.setChecked(name in ("ux", "uy", "uz"))
                self.dof_boxes[name] = box
                dof_row.addWidget(box)
            layout.addRow("DOFs", dof_row)
            layout.addRow("Value (mm/rad)", self.value)
        if type_name == "force":
            layout.addRow("Face/point", self.sub)
        if type_name != "fixed":
            layout.addRow("Magnitude (%s)" % ("N" if type_name == "force" else "kg"),
                          self.magnitude)
            if type_name == "force":
                layout.addRow("Direction (x, y, z)", self.direction)
                layout.addRow("or edge", self.edge)
            layout.addRow("Moment (Nmm)", self.moment)
        layout.addRow("Tag", self.tag)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok
                                             | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def accept(self):
        if self.type_name == "fixed" and not any(
                box.isChecked() for box in self.dof_boxes.values()):
            QtWidgets.QMessageBox.warning(self, "Fixed / Fixture",
                                          "Select at least one DOF (ux/uy/uz/rx/ry/rz).")
            return
        super().accept()

    def values(self):
        if self.type_name == "fixed":
            return {"name": self.name.text().strip(),
                    "part": self.part.text().strip(),
                    "sub": self.sub.text().strip(),
                    "sub_kind": "point" if self.sub.text().startswith("Vertex") else "face",
                    "magnitude": 0.0, "direction": (0.0, 0.0, -1.0),
                    "edge": "", "moment": None, "tag": self.tag.currentText(),
                    "dof": [name for name, box in self.dof_boxes.items() if box.isChecked()],
                    "value": self.value.value()}
        direction = (0.0, 0.0, -1.0)
        text = self.direction.text().strip()
        if text:
            parts = [part for part in text.replace(";", ",").split(",") if part.strip()]
            if len(parts) != 3:
                raise model.UiError("direction needs three comma-separated numbers")
            direction = tuple(float(part) for part in parts)
        moment = self.moment.value() or None
        return {"name": self.name.text().strip(),
                "part": self.part.text().strip(),
                "sub": self.sub.text().strip(),
                "sub_kind": "point" if self.sub.text().startswith("Vertex") else "face",
                "magnitude": self.magnitude.value(),
                "direction": direction,
                "edge": self.edge.text().strip(),
                "moment": moment,
                "tag": self.tag.currentText()}


class PartsPanel(QtWidgets.QWidget):
    """Solids with role, material, friction, axis, and bolt preload."""

    COLUMNS = ["Part", "Role", "Material", "Friction", "Axis", "Preload mode", "Preload N"]

    def __init__(self, controller=None, document=None, materials=None, parent=None):
        super().__init__(parent)
        self.materials = materials or model.MaterialsController()
        self.controller = controller or model.PartsController(self.materials)
        self.document = document
        layout = QtWidgets.QVBoxLayout(self)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(_button("Refresh solids", self.refresh_solids))
        self.materials_button = _button("Materials (select a part)", self.open_materials)
        self.materials_button.setEnabled(False)
        buttons.addWidget(self.materials_button)
        layout.addLayout(buttons)
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setColumnCount(len(self.COLUMNS))
        self.tree.setHeaderLabels(self.COLUMNS)
        tree_header = self.tree.header()
        tree_header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        tree_header.setMaximumSectionSize(260)
        tree_header.setStretchLastSection(False)
        self.tree.setHorizontalScrollMode(QtWidgets.QAbstractItemView.ScrollPerPixel)
        self.tree.itemChanged.connect(self.on_item_changed)
        self.tree.currentItemChanged.connect(self.update_materials_button)
        layout.addWidget(self.tree)
        self.status = QtWidgets.QLabel("")
        layout.addWidget(self.status)
        self._document_name = None
        self._poll = QtCore.QTimer(self)
        self._poll.setInterval(1500)
        self._poll.timeout.connect(self.autopopulate)
        self._poll.start()
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.autopopulate(force=True)

    def _active_document(self):
        try:
            import FreeCADGui as Gui
            return Gui.activeDocument().Document
        except Exception:
            return None

    def autopopulate(self, force=False):
        """Populate the tree on open and whenever the active document changes."""
        document = self._active_document()
        self.document = document
        name = getattr(document, "Name", None) if document is not None else None
        if force or name != self._document_name or not self.controller.rows:
            self._document_name = name
            self.refresh_solids()

    def refresh(self):
        self.tree.blockSignals(True)
        rows = list(self.controller.rows.values())
        self.tree.clear()
        for row in rows:
            item = QtWidgets.QTreeWidgetItem([row.name, "", row.material or "",
                                              "" if row.friction is None else str(row.friction),
                                              row.axis,
                                              row.preload_mode or "",
                                              "" if row.preload_N is None else str(row.preload_N)])
            item.setData(0, QtCore.Qt.UserRole, row.name)
            self.tree.addTopLevelItem(item)
            combo = QtWidgets.QComboBox()
            combo.addItems(model.ROLES)
            combo.setCurrentText(row.role)
            combo.currentTextChanged.connect(
                lambda role, name=row.name: self.on_role_changed(name, role))
            self.tree.setItemWidget(item, 1, combo)
            bolt = row.role == "bolt"
            flags = item.flags()
            if bolt:
                flags |= QtCore.Qt.ItemIsEditable
            else:
                flags &= ~QtCore.Qt.ItemIsEditable
                for column in (5, 6):
                    item.setBackground(column, QtGui.QBrush(QtGui.QColor(235, 235, 235)))
                    item.setToolTip(column, "Preload applies only to bolt parts")
            item.setFlags(flags)
        widths = self.controller.column_width_hints()
        for column, width in enumerate(widths):
            self.tree.setColumnWidth(column, width)
        self.tree.blockSignals(False)
        self.update_materials_button()

    def update_materials_button(self, current=None, previous=None):
        selected = current if current is not None else self.tree.currentItem()
        enabled = selected is not None
        self.materials_button.setEnabled(enabled)
        self.materials_button.setText("Materials…" if enabled
                                      else "Materials (select a part)")

    def on_role_changed(self, name, role):
        try:
            row = self.controller.set_role(name, role)
            self.status.setText("%s is now %s" % (name, row.role))
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def refresh_solids(self):
        document = self.document or self._active_document()
        self.document = document
        if document is None:
            self.status.setText("no document is open")
            return
        from OptiFEM.core import parts as parts_mod
        try:
            solids = parts_mod.list_solids(document)
            self.controller.sync_solids(solids)
            self.status.setText("%d solid(s) from %s" % (len(solids), document.Name))
            self.refresh()
        except Exception as exc:
            self.status.setText("cannot list solids: %s" % exc)

    def open_materials(self):
        selected = self.tree.currentItem()
        if selected is None:
            self.status.setText("select a part first")
            return
        part = selected.data(0, QtCore.Qt.UserRole)
        try:
            row = self.controller.get(part)
        except model.UiError as exc:
            self.status.setText(str(exc))
            return
        dialog = MaterialDialog(self.materials, row, self)
        if dialog.exec() != QtWidgets.QDialog.Accepted:
            return
        name, axis = dialog.selection()
        try:
            row = self.materials.assign(self.controller, part, name or None, axis)
            self.status.setText("%s material: %s" % (part, row.material or "none"))
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))

    def on_item_changed(self, item, column):
        part = item.data(0, QtCore.Qt.UserRole)
        text = item.text(column)
        try:
            if column == 1:
                self.controller.set_role(part, text)
            elif column == 2:
                self.controller.set_material(part, text or None)
            elif column == 4:
                self.controller.set_axis(part, text)
            elif column == 5:
                self.controller.set_preload(part, mode=text or None)
            self.refresh()
        except model.UiError as exc:
            self.status.setText(str(exc))
            self.refresh()
