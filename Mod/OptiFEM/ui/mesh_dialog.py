"""T-222 mesh settings confirmation: from -> to, verify mesh, estimate,
and the re-run acknowledgement when existing results would go stale.

Qt is imported lazily; describe() is plain text so tests need no display.
The dialog is sized to its text and capped at ~90% of the screen like the
T-218 dialogs.
"""

from OptiFEM.core import mesh_advisor, mesh_settings

TITLE = "Apply mesh settings"
REVERT_TITLE = "Revert to default mesh"
ACK_TEXT = "I understand the existing results must be re-run"


def _qt():
    try:
        from PySide6 import QtWidgets
    except Exception:  # pragma: no cover - PySide2 hosts
        from PySide2 import QtWidgets
    return QtWidgets


def describe(plan, advice=None):
    """Confirmation text for a core.mesh_apply.plan() result."""
    lines = []
    if plan.get("revert"):
        lines.append("Remove the mesh key from study.json; runs use the default "
                     "mesh (%s)." % mesh_settings.text(mesh_settings.DEFAULT_MESH))
    else:
        lines.append("Write study.json mesh = %s (only this key changes)."
                     % mesh_settings.text(plan.get("to")))
    lines.append("Current: %s" % mesh_settings.text(plan.get("from")))
    lines.append("New: %s" % mesh_settings.text(plan.get("to")))
    verify = plan.get("verify_mesh") or mesh_settings.verify_mesh(
        {"mesh": plan.get("to")}, use_override=False)
    lines.append("Verify mesh: %s" % mesh_settings.text(verify))
    if advice:
        lines.extend(mesh_advisor.estimate_lines(advice.get("estimate")))
        band = advice.get("accuracy_band") or {}
        if band.get("text"):
            lines.append(band["text"])
        for row in advice.get("warnings") or []:
            lines.append("WARNING: %s" % row["text"])
    if plan.get("needs_ack"):
        lines.append("")
        lines.append(plan.get("message") or "")
    lines.append("")
    lines.append("A copy of study.json is kept in the OptiFEM backups folder; "
                 "the change is logged to mesh-settings.log.")
    return "\n".join(lines)


def build(parent, plan, advice=None):
    """Build (not exec) the dialog; returns its widgets."""
    from OptiFEM.ui import table_sizing
    QtWidgets = _qt()
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle(REVERT_TITLE if plan.get("revert") else TITLE)
    layout = QtWidgets.QVBoxLayout(dialog)
    label = QtWidgets.QLabel(describe(plan, advice))
    label.setWordWrap(True)
    layout.addWidget(label)
    ack = None
    if plan.get("needs_ack"):
        label.setStyleSheet("")
        ack = QtWidgets.QCheckBox(ACK_TEXT)
        ack.setStyleSheet("color: #a06000;")
        layout.addWidget(ack)
    buttons = QtWidgets.QDialogButtonBox(dialog)
    accept = buttons.addButton("Revert" if plan.get("revert") else "Apply",
                               QtWidgets.QDialogButtonBox.AcceptRole)
    cancel = buttons.addButton(QtWidgets.QDialogButtonBox.Cancel)
    cancel.setDefault(True)
    accept.setAutoDefault(False)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if ack is not None:
        accept.setEnabled(False)
        ack.toggled.connect(accept.setEnabled)
    dialog.adjustSize()
    available = None
    try:
        available = table_sizing.available_geometry(parent or dialog)
    except Exception:
        available = None
    hint = dialog.sizeHint()
    size = table_sizing.fit_size([max(hint.width() - 40, 0)], [], extra_height=hint.height(),
                                 available=available, min_width=440, scrollbar=0)
    dialog.resize(size["width"], size["height"])
    return {"dialog": dialog, "label": label, "ack": ack, "accept": accept,
            "cancel": cancel, "size": size}


def ask(parent, plan, advice=None):
    """(accepted, acknowledged). Stale results need the checkbox ticked."""
    QtWidgets = _qt()
    built = build(parent, plan, advice)
    accepted = built["dialog"].exec() == QtWidgets.QDialog.Accepted
    acknowledged = bool(built["ack"].isChecked()) if built["ack"] is not None else False
    return accepted, acknowledged


__all__ = ["describe", "build", "ask", "TITLE", "REVERT_TITLE", "ACK_TEXT"]
