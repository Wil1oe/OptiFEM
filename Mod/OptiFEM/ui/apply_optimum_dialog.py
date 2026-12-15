"""T-192 Apply optimum preview dialog.

Qt is imported lazily so the Run tab stays import-safe without a display; the
caller passes the rows produced by core.apply_optimum.preview.
"""


def _qt():
    try:
        from PySide6 import QtCore, QtWidgets
    except Exception:  # pragma: no cover - PySide2 hosts
        from PySide2 import QtCore, QtWidgets
    return QtCore, QtWidgets


FIXED_NOTE = "Fixed parameters are not applied unless you tick them."
FIXED_SUFFIX = " (fixed)"
FIXED_TOOLTIP = ("Fixed in the study: unticked by default. Fixed parameters "
                 "are never written; ticking one makes Apply refuse with the "
                 "parameter name.")
MUTED = "#808080"


def _cell(value):
    if value is None:
        return ""
    return "%.6g" % value if isinstance(value, float) else str(value)


def build(parent, rows):
    """Build (not exec) the preview dialog; returns a dict of its widgets.

    Fixed rows are shown unticked (unless the row says selected), still
    tickable, named '<id> (fixed)' with a tooltip and muted text, and a note
    under the table says they are not applied unless ticked. The dialog is
    sized to its table by ui.table_sizing.fit_dialog.
    """
    from OptiFEM.ui import table_sizing
    QtCore, QtWidgets = _qt()
    try:
        from PySide6 import QtGui
    except Exception:  # pragma: no cover - PySide2 hosts
        from PySide2 import QtGui
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle("Apply optimum")
    layout = QtWidgets.QVBoxLayout(dialog)
    table = QtWidgets.QTableWidget(len(rows), 6, dialog)
    table.setHorizontalHeaderLabels(
        ["Apply", "Parameter", "Current", "Optimum", "Delta", "Unit"])
    table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
    muted = QtGui.QBrush(QtGui.QColor(MUTED))
    for index, row in enumerate(rows):
        fixed = bool(row.get("fixed"))
        check = QtWidgets.QTableWidgetItem()
        check.setFlags(QtCore.Qt.ItemIsUserCheckable | QtCore.Qt.ItemIsEnabled)
        default = not fixed
        check.setCheckState(QtCore.Qt.Checked if row.get("selected", default)
                            else QtCore.Qt.Unchecked)
        if fixed:
            check.setToolTip(FIXED_TOOLTIP)
        table.setItem(index, 0, check)
        current = row.get("current")
        if current is None and row.get("unset"):
            current = "unset"
        name = _cell(row.get("parameter"))
        if fixed:
            name += FIXED_SUFFIX
        values = [name, _cell(current), _cell(row.get("optimum")),
                  _cell(row.get("delta")), _cell(row.get("unit"))]
        for column, value in enumerate(values, start=1):
            item = QtWidgets.QTableWidgetItem(value)
            item.setFlags(QtCore.Qt.ItemIsEnabled)
            if fixed:
                item.setForeground(muted)
                item.setToolTip(FIXED_TOOLTIP)
            table.setItem(index, column, item)
    layout.addWidget(table)
    fixed_note = None
    if any(row.get("fixed") for row in rows):
        fixed_note = QtWidgets.QLabel(FIXED_NOTE)
        fixed_note.setStyleSheet("color: %s;" % MUTED)
        layout.addWidget(fixed_note)
    inactive = [row.get("parameter") for row in rows
                if row.get("active") is False]
    note = None
    if inactive:
        note = QtWidgets.QLabel(
            "Inactive parameter(s) will be applied anyway: "
            + ", ".join(str(name) for name in inactive))
        note.setWordWrap(True)
        note.setStyleSheet("color: #a06000;")
        layout.addWidget(note)
    error = QtWidgets.QLabel("")
    error.setWordWrap(True)
    layout.addWidget(error)
    buttons = QtWidgets.QDialogButtonBox(
        QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    size = table_sizing.fit_dialog(dialog, table, parent=parent)
    return {"dialog": dialog, "table": table, "buttons": buttons,
            "error": error, "fixed_note": fixed_note, "inactive_note": note,
            "size": size}


def selected_rows(table, rows):
    """Rows with 'selected' taken from the Apply column; nothing dropped."""
    QtCore, _QtWidgets = _qt()
    selected = []
    for index, row in enumerate(rows):
        item = table.item(index, 0)
        chosen = dict(row)
        chosen["selected"] = (item is not None and
                              item.checkState() == QtCore.Qt.Checked)
        selected.append(chosen)
    return selected


def ask(parent, rows, handler):
    """Show the preview; Apply calls handler.submit and reports the result.

    Returns the apply result, or None when cancelled. Never a silent no-op:
    every refusal or exception is shown in a modal with the exact message.
    """
    from OptiFEM.core.apply_optimum import ApplyBlocked, ApplyError
    QtCore, QtWidgets = _qt()
    built = build(parent, rows)
    dialog, table = built["dialog"], built["table"]
    buttons, error = built["buttons"], built["error"]
    outcome = {"result": None}

    def critical(message):
        QW = QtWidgets
        error.setText("Apply optimum: " + message)
        QW.QMessageBox.critical(dialog, "OptiFEM",
                                "Apply optimum: " + message)

    def confirm_override(message, title):
        QW = QtWidgets
        box = QW.QMessageBox(dialog)
        box.setWindowTitle("OptiFEM")
        box.setText("Apply optimum: " + message)
        box.setStandardButtons(QW.QMessageBox.Yes | QW.QMessageBox.No)
        return box.exec() == QW.QMessageBox.Yes

    def on_accept():
        selected = selected_rows(table, rows)
        try:
            result = handler.submit(selected)
        except ApplyBlocked as exc:
            if not exc.overridable:
                critical(str(exc))
                return
            if not confirm_override(
                    "Guard refusal:\n%s\n\nApply anyway (backup kept)?"
                    % exc, "Apply anyway"):
                return
            if not confirm_override(
                    "This bypasses the guard and writes the study.\n"
                    "A backup is always made first.\n\nConfirm override?",
                    "Confirm override"):
                return
            try:
                result = handler.submit(selected, override=True)
            except ApplyError as inner:
                critical(str(inner))
                return
            except Exception as inner:  # never swallow an unexpected error
                critical("%s: %s" % (type(inner).__name__, inner))
                return
        except ApplyError as exc:
            critical(str(exc))
            return
        except Exception as exc:  # never swallow an unexpected error
            critical("%s: %s" % (type(exc).__name__, exc))
            return
        QW = QtWidgets
        model = result.get("model") or {}
        summary = ("%s.\n\nBackup: %s"
                   % (result.get("message")
                      or ("Applied %d parameter(s)"
                          % len(result.get("parameters") or [])),
                      result.get("backup")))
        if model.get("ok") is False:
            QW.QMessageBox.warning(
                dialog, "OptiFEM",
                "Apply optimum: study written, model NOT updated: %s\n\n%s"
                % (model.get("reason") or "binding failure", summary))
        elif model.get("ok") is None:
            QW.QMessageBox.information(
                dialog, "OptiFEM",
                "Apply optimum: study updated; model not changed: %s\n\n%s"
                % (model.get("reason") or "no document", summary))
        else:
            QW.QMessageBox.information(dialog, "OptiFEM",
                                       "Apply optimum: model updated.\n\n"
                                       + summary)
        outcome["result"] = result
        error.setText("")
        dialog.accept()

    buttons.accepted.connect(on_accept)
    dialog.exec()
    return outcome["result"]
