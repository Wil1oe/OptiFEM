"""T-215/T-217 Restore original parameters confirmation: names how many
applies are undone and when the first one was, every value as
current -> original, the target document and any drift before anything is
written.

Qt is imported lazily; describe() is plain text so tests need no display.
"""

TITLE = "Restore original parameters"


def _qt():
    try:
        from PySide6 import QtWidgets
    except Exception:  # pragma: no cover - PySide2 hosts
        from PySide2 import QtWidgets
    return QtWidgets


def _fmt(value):
    if value is None:
        return "unset"
    if isinstance(value, float):
        return "%.6g" % value
    return str(value)


def _applies(count):
    return "%d %s" % (count, "apply" if count == 1 else "applies")


def describe(plan):
    """Confirmation text for a core.apply_optimum.restore_plan() result."""
    count = int(plan.get("undone") or plan.get("depth") or 1)
    first = plan.get("first_applied_at") or plan.get("applied_at") \
        or "unknown time"
    lines = ["Restore original parameters: undo %s since %s (newest optimum "
             "%s), back to the values before the first Apply optimum."
             % (_applies(count), first, plan.get("optimum_id") or "n/a")]
    remaining = int(plan.get("remaining") or 0)
    if remaining:
        lines.append("%s before that stay in the history." % _applies(remaining))
    lines.append("")
    lines.append("study.json (current -> original):")
    for row in plan.get("parameters") or []:
        unit = (" " + row["unit"]) if row.get("unit") else ""
        lines.append("  %s: %s -> %s%s" % (row.get("parameter"),
                                           _fmt(row.get("current")),
                                           _fmt(row.get("restored")), unit))
    document = plan.get("document") or {}
    status = document.get("status")
    name = document.get("name") or "?"
    if status in ("open", "opened"):
        lines.append("")
        lines.append("Document %s%s (current -> original):" % (
            name, (" (%s)" % document["file"]) if document.get("file") else ""))
        for row in plan.get("model_parameters") or []:
            lines.append("  %s.%s: %s -> %s" % (
                row.get("object"), row.get("property"),
                _fmt(row.get("current")), _fmt(row.get("restored"))))
    elif status == "closed":
        lines.append("")
        lines.append("Document %s is not open; it will be opened from %s and "
                     "reverted." % (name, document.get("open_path")))
    else:
        lines.append("")
        lines.append("Model not restored: %s" % (
            document.get("reason") or "no document"))
    warnings = list(plan.get("drift") or []) + [
        "model: " + item for item in plan.get("model_drift") or []]
    if warnings:
        lines.append("")
        lines.append("WARNING:")
        lines.extend("  " + item for item in warnings)
    lines.append("")
    lines.append("A copy of the current study.json is kept before restoring.")
    return "\n".join(lines)


def table_rows(plan):
    """(where, parameter, current, original, unit) for the table (T-218)."""
    rows = []
    for row in plan.get("parameters") or []:
        rows.append(("study.json", str(row.get("parameter")),
                     _fmt(row.get("current")), _fmt(row.get("restored")),
                     row.get("unit") or ""))
    document = plan.get("document") or {}
    if document.get("status") in ("open", "opened"):
        name = document.get("name") or "?"
        for row in plan.get("model_parameters") or []:
            rows.append((name, "%s.%s" % (row.get("object"),
                                          row.get("property")),
                         _fmt(row.get("current")), _fmt(row.get("restored")),
                         ""))
    return rows


def _split(text):
    """describe() text -> (text before the value lists, text after them).

    The value lists (study.json and open-document 'current -> original'
    blocks) are shown in the table instead.
    """
    head, tail = [], []
    seen_values = skipping = False
    for line in text.split("\n"):
        if line.endswith("(current -> original):"):
            seen_values = skipping = True
            continue
        if skipping and line.startswith("  "):
            continue
        skipping = False
        (tail if seen_values else head).append(line)
    return "\n".join(head).strip(), "\n".join(tail).strip()


def build(parent, plan):
    """Build (not exec) the confirmation dialog; returns its widgets.

    The values are a table (Where, Parameter, Current, Original, Unit)
    sized by ui.table_sizing.fit_dialog; the rest of describe() is shown as
    text above and below it.
    """
    from OptiFEM.ui import table_sizing
    QtWidgets = _qt()
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle(TITLE)
    layout = QtWidgets.QVBoxLayout(dialog)
    text = describe(plan)
    if plan.get("study_drift"):
        text = ("Your edits since the apply will be lost (a copy is kept).\n\n"
                + text)
    head, tail = _split(text)
    intro = QtWidgets.QLabel(head)
    intro.setWordWrap(True)
    layout.addWidget(intro)
    rows = table_rows(plan)
    table = QtWidgets.QTableWidget(len(rows), 5, dialog)
    table.setHorizontalHeaderLabels(
        ["Where", "Parameter", "Current", "Original", "Unit"])
    table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
    for index, row in enumerate(rows):
        for column, value in enumerate(row):
            table.setItem(index, column, QtWidgets.QTableWidgetItem(value))
    layout.addWidget(table)
    after = QtWidgets.QLabel(tail)
    after.setWordWrap(True)
    if plan.get("study_drift") or plan.get("drift") or plan.get("model_drift"):
        after.setStyleSheet("color: #a06000;")
    layout.addWidget(after)
    buttons = QtWidgets.QDialogButtonBox(dialog)
    label = "Restore anyway" if plan.get("study_drift") else "Restore"
    accept = buttons.addButton(label, QtWidgets.QDialogButtonBox.AcceptRole)
    cancel = buttons.addButton(QtWidgets.QDialogButtonBox.Cancel)
    cancel.setDefault(True)
    cancel.setAutoDefault(True)
    accept.setAutoDefault(False)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    size = table_sizing.fit_dialog(dialog, table, parent=parent)
    return {"dialog": dialog, "table": table, "accept": accept,
            "cancel": cancel, "intro": intro, "after": after, "size": size}


def confirm(parent, plan):
    """True when the operator accepts. Drift needs an explicit 'Restore anyway'."""
    QtWidgets = _qt()
    built = build(parent, plan)
    return built["dialog"].exec() == QtWidgets.QDialog.Accepted
