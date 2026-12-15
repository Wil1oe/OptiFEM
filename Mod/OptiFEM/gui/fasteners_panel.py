"""Bolt pretension entry (T-255): one fastener in study.json "bolts".

The minimal GUI path to F-08: a group box in the Constraints tab that reads and writes the
study's first fastener row (core/fasteners.py format). Optimizer integration (varying the
preload or the bolt position) is not part of it.

The helpers are import-safe without Qt (and without FreeCAD); the group box is built on
demand with the Qt module the host provides.
"""

import json
from copy import deepcopy
from pathlib import Path

PRELOAD_KINDS = (("preload_N", "Preload force (N)"),
                 ("torque_Nm", "Tightening torque (N.m)"),
                 ("proof_fraction", "Fraction of proof load"))
MODE_ITEMS = (("beam", "Beam bolt (not meshed)"), ("solid", "Solid bolt body (meshed)"))
PRELOAD_KEYS = tuple(key for key, _title in PRELOAD_KINDS) + ("preload_mode",)
DEFAULT_FIELDS = {"enabled": False, "mode": "beam", "part": "", "diameter": 10.0,
                  "washer_diameter": 0.0, "hole_diameter": 0.0, "bearing_parts": [],
                  "preload_kind": "preload_N", "preload_value": 10000.0, "proof_MPa": 0.0,
                  "material": ""}
TOOLTIP = ("A bolt with pretension. Beam: a beam between the two bearing planes of the "
           "listed parts (the bolt is not meshed). Solid: a bolt body that is part of the "
           "model, cut across the shank and preloaded. The axis comes from the chosen "
           "part's cylinder.")


def _fastener_index(study):
    from OptiFEM.core import fasteners
    for index, item in enumerate((study or {}).get("bolts") or []):
        if fasteners.is_fastener(item):
            return index
    return None


def part_names(study):
    return [str(part.get("name")) for part in (study or {}).get("parts") or []
            if isinstance(part, dict) and part.get("name")]


def read_fields(study):
    """The GUI fields of the study's fastener (defaults, enabled False, when none)."""
    fields = deepcopy(DEFAULT_FIELDS)
    index = _fastener_index(study)
    if index is None:
        return fields
    row = study["bolts"][index]
    fields["enabled"] = True
    fields["mode"] = str(row.get("mode") or "beam")
    fields["part"] = str(row.get("part") if fields["mode"] == "solid" and row.get("part")
                         else row.get("axis_of") or "")
    for key in ("diameter", "washer_diameter", "hole_diameter", "proof_MPa"):
        if isinstance(row.get(key), (int, float)):
            fields[key] = float(row[key])
    fields["bearing_parts"] = [str(item) for item in row.get("bearing_parts") or []]
    fields["material"] = str(row.get("material") or "")
    for key, _title in PRELOAD_KINDS:
        if row.get(key) is not None:
            fields["preload_kind"] = key
            fields["preload_value"] = float(row[key])
            break
    return fields


def entry_from_fields(fields, existing=None):
    """The study.json row for the fields; keys the GUI does not manage (axis, position,
    name, cut_at, ...) are kept from `existing`. FastenerError (F001) when unusable."""
    from OptiFEM.core import fasteners
    row = dict(existing or {})
    for key in PRELOAD_KEYS + ("proof_MPa", "axis_of", "part", "bearing_parts",
                               "washer_diameter", "hole_diameter", "material"):
        row.pop(key, None)
    mode = str(fields.get("mode") or "beam")
    row["mode"] = mode
    row.setdefault("name", "bolt_1")
    row["diameter"] = float(fields.get("diameter") or 0.0)
    part = str(fields.get("part") or "")
    if mode == "solid":
        row["part"] = part
    elif part and not (row.get("axis") is not None and row.get("position") is not None):
        row["axis_of"] = part
    if row.get("axis") is not None and row.get("position") is not None:
        row.pop("axis_of", None)
    if float(fields.get("washer_diameter") or 0.0) > 0:
        row["washer_diameter"] = float(fields["washer_diameter"])
    if float(fields.get("hole_diameter") or 0.0) > 0:
        row["hole_diameter"] = float(fields["hole_diameter"])
    if mode == "beam" and fields.get("bearing_parts"):
        row["bearing_parts"] = [str(item) for item in fields["bearing_parts"]]
    if fields.get("material"):
        row["material"] = str(fields["material"])
    kind = str(fields.get("preload_kind") or "preload_N")
    row[kind] = float(fields.get("preload_value") or 0.0)
    if kind == "proof_fraction":
        row["proof_MPa"] = float(fields.get("proof_MPa") or 0.0)
        if not row["proof_MPa"] > 0:
            raise fasteners.FastenerError("F001: proof load needs the bolt's proof strength "
                                          "(MPa)")
    fasteners.normalize(row)            # raises F001 on anything the worker would refuse
    return row


def validate_fields(fields, study=None):
    """'' when usable, else the message."""
    from OptiFEM.core import fasteners
    if not fields.get("enabled"):
        return ""
    index = _fastener_index(study)
    existing = (study or {})["bolts"][index] if index is not None else None
    try:
        entry_from_fields(fields, existing)
    except fasteners.FastenerError as exc:
        return str(exc)
    by_hand = bool(existing and existing.get("axis") is not None
                   and existing.get("position") is not None)
    if not fields.get("part") and (fields.get("mode") == "solid" or not by_hand):
        return "F001: choose the part that gives the bolt axis (or the solid bolt body)."
    if fields.get("mode") == "solid" and fields.get("part") not in part_names(study):
        return "F001: the solid bolt body %r is not a part of the study." % fields.get("part")
    return ""


def apply_fields(study, fields):
    """Copy of the study with the fastener row replaced, added or removed. Rows in the old
    placeholder format are left alone; never mutates the input."""
    error = validate_fields(fields, study)
    if error:
        raise ValueError(error)
    derived = json.loads(json.dumps(study or {}))
    bolts = list(derived.get("bolts") or [])
    index = _fastener_index(derived)
    if not fields.get("enabled"):
        if index is None:
            return derived              # nothing to remove: the file is left as it is
        del bolts[index]
    else:
        row = entry_from_fields(fields, bolts[index] if index is not None else None)
        if index is None:
            bolts.append(row)
        else:
            bolts[index] = row
    derived["bolts"] = bolts
    return derived


def write_fields(study_path, fields):
    """Merge the fastener into the study on disk, atomically (same writer as the limits)."""
    from OptiFEM.core import study as study_mod
    return study_mod.update_file(Path(study_path), lambda study: apply_fields(study, fields))


def summary(study):
    """One line for the panel: what the saved fastener will do."""
    from OptiFEM.core import fasteners
    try:
        bolts = fasteners.active_bolts(study)
    except fasteners.FastenerError as exc:
        return str(exc)
    if not bolts:
        return "No bolt pretension in this study."
    calc = fasteners.hand_calc(bolts[0])
    return ("Preload %.0f N (%s); shank stress F/A = %.0f MPa, washer bearing pressure %.0f MPa."
            % (bolts[0]["preload_N"], bolts[0]["preload_basis"], calc["shank_stress_MPa"],
               calc["bearing_pressure_MPa"]))


class FastenersGroup:
    """The Qt group box. `owner` is the hosting panel (it provides study()/QtWidgets)."""

    def __init__(self, QtCore, QtWidgets, owner):
        self.QtCore, self.QtWidgets, self.owner = QtCore, QtWidgets, owner
        QW = QtWidgets
        self.box = QW.QGroupBox("Bolt pretension")
        self.box.setCheckable(True)
        self.box.setChecked(False)
        self.box.setToolTip(TOOLTIP)
        form = QW.QFormLayout(self.box)
        self.mode_combo = QW.QComboBox()
        for key, title in MODE_ITEMS:
            self.mode_combo.addItem(title, key)
        self.part_combo = QW.QComboBox()
        self.part_combo.setToolTip("Part whose cylinder axis is the bolt axis (the bolt body "
                                   "itself in solid mode).")
        self.diameter_spin = self._spin(QW, 0.1, 200.0, 10.0, " mm")
        self.washer_spin = self._spin(QW, 0.0, 400.0, 0.0, " mm")
        self.washer_spin.setToolTip("Washer or head bearing diameter; 0 = standard for the size.")
        self.kind_combo = QW.QComboBox()
        for key, title in PRELOAD_KINDS:
            self.kind_combo.addItem(title, key)
        self.value_spin = self._spin(QW, 0.0, 1e7, 10000.0, "")
        self.proof_spin = self._spin(QW, 0.0, 5000.0, 0.0, " MPa")
        self.proof_spin.setToolTip("Bolt proof strength; used with 'Fraction of proof load'.")
        self.bearing_edit = QW.QLineEdit()
        self.bearing_edit.setPlaceholderText("beam mode: parts the bolt clamps, comma separated")
        self.info_label = QW.QLabel("")
        self.info_label.setWordWrap(True)
        form.addRow("Mode", self.mode_combo)
        form.addRow("Axis part", self.part_combo)
        form.addRow("Diameter", self.diameter_spin)
        form.addRow("Washer diameter", self.washer_spin)
        form.addRow("Preload by", self.kind_combo)
        form.addRow("Value", self.value_spin)
        form.addRow("Proof strength", self.proof_spin)
        form.addRow("Clamped parts", self.bearing_edit)
        form.addRow(self.info_label)
        self.mode_combo.currentIndexChanged.connect(lambda *_a: self._sync())
        self.kind_combo.currentIndexChanged.connect(lambda *_a: self._sync())

    @staticmethod
    def _spin(QW, low, high, value, suffix):
        spin = QW.QDoubleSpinBox()
        spin.setDecimals(3)
        spin.setRange(low, high)
        spin.setValue(value)
        if suffix:
            spin.setSuffix(suffix)
        return spin

    def _sync(self):
        beam = self.mode_combo.currentData() == "beam"
        self.bearing_edit.setEnabled(beam)
        self.proof_spin.setEnabled(self.kind_combo.currentData() == "proof_fraction")

    def connect_changed(self, callback):
        self.box.toggled.connect(lambda *_a: callback())
        for widget in (self.mode_combo, self.part_combo, self.kind_combo):
            widget.currentIndexChanged.connect(lambda *_a: callback())
        for widget in (self.diameter_spin, self.washer_spin, self.value_spin, self.proof_spin):
            widget.valueChanged.connect(lambda *_a: callback())
        self.bearing_edit.textChanged.connect(lambda *_a: callback())

    def load(self, study):
        fields = read_fields(study)
        names = part_names(study)
        self.part_combo.blockSignals(True)
        self.part_combo.clear()
        for name in names:
            self.part_combo.addItem(name, name)
        if fields["part"] and fields["part"] not in names:
            self.part_combo.addItem(fields["part"] + " (missing)", fields["part"])
        index = self.part_combo.findData(fields["part"])
        self.part_combo.setCurrentIndex(max(index, 0))
        self.part_combo.blockSignals(False)
        self.box.setChecked(fields["enabled"])
        self.mode_combo.setCurrentIndex(max(self.mode_combo.findData(fields["mode"]), 0))
        self.diameter_spin.setValue(fields["diameter"])
        self.washer_spin.setValue(fields["washer_diameter"])
        self.kind_combo.setCurrentIndex(max(self.kind_combo.findData(fields["preload_kind"]), 0))
        self.value_spin.setValue(fields["preload_value"])
        self.proof_spin.setValue(fields["proof_MPa"])
        self.bearing_edit.setText(", ".join(fields["bearing_parts"]))
        self._material = fields["material"]
        self._sync()
        self.info_label.setText(summary(study) if fields["enabled"] else "")

    def fields(self):
        return {"enabled": self.box.isChecked(), "mode": self.mode_combo.currentData(),
                "part": self.part_combo.currentData() or "",
                "diameter": self.diameter_spin.value(),
                "washer_diameter": self.washer_spin.value(), "hole_diameter": 0.0,
                "bearing_parts": [p.strip() for p in self.bearing_edit.text().split(",")
                                  if p.strip()],
                "preload_kind": self.kind_combo.currentData(),
                "preload_value": self.value_spin.value(),
                "proof_MPa": self.proof_spin.value(),
                "material": getattr(self, "_material", "")}

    def save(self, study_path):
        """Write the fastener to the study. Returns '' on success, else the message."""
        study = self.owner.study()
        fields = self.fields()
        # keep a hole diameter the file already carries (the box has no field for it)
        index = _fastener_index(study)
        if index is not None and study["bolts"][index].get("hole_diameter"):
            fields["hole_diameter"] = float(study["bolts"][index]["hole_diameter"])
        error = validate_fields(fields, study)
        if error:
            self.info_label.setText(error)
            return error
        write_fields(study_path, fields)
        self.info_label.setText(summary(self.owner.study()) if fields["enabled"] else "")
        return ""


def build_group(QtCore, QtWidgets, owner):
    return FastenersGroup(QtCore, QtWidgets, owner)


__all__ = ["read_fields", "entry_from_fields", "validate_fields", "apply_fields",
           "write_fields", "summary", "part_names", "FastenersGroup", "build_group",
           "PRELOAD_KINDS", "MODE_ITEMS", "DEFAULT_FIELDS"]
