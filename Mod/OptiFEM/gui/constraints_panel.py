"""Constraints tab: optimization limits and the material-yield option (T-154).

The helpers below are import-safe without Qt; the panel builds Qt on demand.
"""

import json
import math
from pathlib import Path

DEFAULT_DISP = 5.0
DEFAULT_STRESS = 30.0
DEFAULT_FOS = 1.0
GOVERNING = "min"
GOVERNING_LABEL = "Governing (minimum yield)"


def _read_study(path):
    """Study JSON from disk (empty dict when it is missing or unreadable)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def read_limits(study):
    limits = ((study or {}).get("optimization") or {}).get("limits") or {}
    disp = limits.get("max_displacement_mm")
    stress = limits.get("max_stress_mpa")
    return (float(disp) if isinstance(disp, (int, float)) else None,
            float(stress) if isinstance(stress, (int, float)) else None)


def _valid(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def validate_limits(disp, stress):
    """Return an error string for invalid limits, or '' when they are usable."""
    if not _valid(disp):
        return "Max displacement must be a finite value greater than 0."
    if not _valid(stress):
        return "Max stress must be a finite value greater than 0."
    return ""


def apply_limits(study, disp, stress, stress_source=None):
    """Copy of the study with optimization.limits set (never mutates input).

    stress_source is {mode:'yield', material:'<name>'|'min', fos:F} for a
    yield-derived limit; manual entry clears it (T-155).
    """
    error = validate_limits(disp, stress)
    if error:
        raise ValueError(error)
    derived = json.loads(json.dumps(study or {}))
    optimization = dict(derived.get("optimization") or {})
    limits = dict(optimization.get("limits") or {})
    limits["max_displacement_mm"] = float(disp)
    limits["max_stress_mpa"] = float(stress)
    if stress_source:
        limits["stress_source"] = {str(key): value
                                   for key, value in dict(stress_source).items()}
    else:
        limits.pop("stress_source", None)
    optimization["limits"] = limits
    derived["optimization"] = optimization
    return derived


def stress_source(study):
    """The persisted yield selection, or None for manual entry."""
    limits = ((study or {}).get("optimization") or {}).get("limits") or {}
    source = limits.get("stress_source")
    return source if isinstance(source, dict) else None


def used_materials(study):
    """Unique material names referenced by the study's parts, in part order
    (T-238: core.materials.referenced_parts is the one source)."""
    from OptiFEM.core import materials as materials_mod
    names = []
    for _part, name in materials_mod.referenced_parts(study):
        if name not in names:
            names.append(name)
    return names


# ------------------------------------------------- T-247 (B-007) scoring
MEASURE_ITEMS = (("peak_away_from_edges", "Peak away from edges"),
                 ("percentile", "99.5th percentile"),
                 ("raw", "Raw peak"))
MEASURE_TIPS = {
    "peak_away_from_edges": (
        "M1: the highest von Mises stress of each part away from its singular "
        "zones. A singular zone is where the model's stress grows without bound "
        "when the mesh is refined: the edge where a tie or contact interface ends "
        "on a free surface (plate ends, plug ends, sleeve ends), the fixed-support "
        "face and the face that carries the load. Nodes closer than d to those "
        "zones are left out; bolt holes and other real concentrations are kept. "
        "The raw peak and the 99.5th percentile are still reported."),
    "percentile": (
        "M2: the 99.5th volume-weighted percentile of each part's von Mises "
        "stress. Robust to single singular nodes, but it can hide a small real "
        "hot spot."),
    "raw": ("The highest nodal von Mises stress of each part. At tie edges and "
            "supports it depends on the mesh (it grows on refinement)."),
}
D_TIP = ("Exclusion distance d around each singular zone. Auto: the larger of "
         "2 x the local element edge and the wall thickness of the part next to "
         "the zone (2 x volume / surface area). A fixed value in mm keeps the zone "
         "the same on every mesh.")
LIMIT_ITEMS = (("per_part_fos", "Per part"),
               ("single", "Single MPa"))
LIMIT_TIPS = {
    "per_part_fos": ("Each part is checked against its own limit: the yield of "
                     "its material (materials table) divided by the factor of "
                     "safety. The part with the highest stress / limit governs."),
    "single": "Every part is checked against the Max stress value above.",
}
DEFAULT_SCORING_FOS = 2.0


def read_scoring(study):
    """The study's stress measure and limit as UI values:
    {measure, d_auto, d_mm, limit, fos} (defaults: raw, auto, single, 2)."""
    optimization = (study or {}).get("optimization") or {}
    measure = optimization.get("stress_measure") or {}
    if isinstance(measure, str):
        measure = {"kind": measure}
    limit = optimization.get("stress_limit") or {}
    kind = str(measure.get("kind") or "raw")
    d = measure.get("d_mm", measure.get("d", "auto"))
    d_auto = d in (None, "", "auto")
    try:
        d_mm = None if d_auto else float(d)
    except (TypeError, ValueError):
        d_auto, d_mm = True, None
    try:
        fos = float(limit.get("fos", DEFAULT_SCORING_FOS))
    except (TypeError, ValueError):
        fos = DEFAULT_SCORING_FOS
    return {"measure": kind if kind in dict(MEASURE_ITEMS) else "raw",
            "d_auto": d_auto, "d_mm": d_mm,
            "limit": str(limit.get("kind") or "single"), "fos": fos}


def validate_scoring(measure, d_auto, d_mm, limit, fos):
    if measure not in dict(MEASURE_ITEMS):
        return "Unknown stress measure %r." % (measure,)
    if measure == "peak_away_from_edges" and not d_auto and not _valid(d_mm):
        return "The exclusion distance must be greater than 0 mm."
    if limit not in dict(LIMIT_ITEMS):
        return "Unknown stress limit %r." % (limit,)
    if limit == "per_part_fos" and not _valid(fos):
        return "Factor of safety must be greater than 0."
    return ""


def apply_scoring(study, measure, d_auto=True, d_mm=None, limit="single", fos=2.0):
    """Copy of the study with optimization.stress_measure/stress_limit set
    (never mutates input). Raw + single is written explicitly too, so a
    saved per-part setting cannot survive the merge (core.study)."""
    error = validate_scoring(measure, d_auto, d_mm, limit, fos)
    if error:
        raise ValueError(error)
    derived = json.loads(json.dumps(study or {}))
    optimization = dict(derived.get("optimization") or {})
    entry = {"kind": measure}
    if measure == "peak_away_from_edges":
        entry["d"] = "auto" if d_auto else float(d_mm)
    if measure == "percentile":
        entry["p"] = 99.5
    optimization["stress_measure"] = entry
    optimization["stress_limit"] = ({"kind": "per_part_fos", "fos": float(fos)}
                                    if limit == "per_part_fos" else {"kind": "single"})
    derived["optimization"] = optimization
    return derived


def scoring_text(study, base_dir=None):
    """One sentence for the panel: the per-part limits (or why not)."""
    values = read_scoring(study)
    if values["limit"] != "per_part_fos":
        return ""
    from OptiFEM.core import materials as materials_mod
    try:
        yields = materials_mod.part_yields(study, Path(base_dir or "."))
    except Exception as exc:
        return "Cannot read the yields: %s" % exc
    parts = [item for item in yields.get("parts") or [] if item.get("part") != "model"]
    by_material = {}
    for item in parts:
        name = item.get("material") or item.get("part")
        if item.get("yield_mpa"):
            by_material[name] = float(item["yield_mpa"]) / values["fos"]
        else:
            by_material[name] = None
    if not by_material:
        return "No part references a material."
    return "Limits: " + " \u00b7 ".join(
        "%s %s" % (name.split(" (")[0], ("%.4g MPa" % value) if value else "no yield")
        for name, value in sorted(by_material.items()))


def write_limits(study_path, disp, stress, stress_source=None, scoring=None):
    """Merge optimization.limits into the study on disk, atomically (T-211)."""
    from OptiFEM.core import study as study_mod

    def change(study):
        study = apply_limits(study, disp, stress, stress_source)
        if scoring is not None:
            study = apply_scoring(study, **scoring)
        return study
    return study_mod.update_file(study_path, change)


def resolved_materials(study, base_dir):
    """({material: props}, {part: material}, error) via the runner's resolver."""
    from OptiFEM.core import runner as core_runner
    try:
        materials, part_materials = core_runner.resolve_materials(study, Path(base_dir))
    except Exception as exc:
        return {}, {}, str(exc)
    return materials, part_materials, ""


def yield_limit(study, base_dir, fos=1.0, material=GOVERNING):
    """Selected (or governing minimum) yield divided by the safety factor.

    material: GOVERNING ('min') uses the lowest yield across the referenced
    parts; any other value must be one of the study's materials and is used
    directly. Returns {ok, value, governing, reason}; a missing yield is a
    refusal, never a silent fallback (T-154/T-155).
    """
    try:
        fos = float(fos)
    except (TypeError, ValueError):
        return {"ok": False, "value": None, "governing": None,
                "reason": "Factor of safety must be a number."}
    if not math.isfinite(fos) or fos <= 0:
        return {"ok": False, "value": None, "governing": None,
                "reason": "Factor of safety must be greater than 0."}
    materials, part_materials, error = resolved_materials(study, base_dir)
    if error:
        return {"ok": False, "value": None, "governing": None, "reason": error}
    from OptiFEM.core import materials as materials_mod
    referenced = [name for _part, name in materials_mod.referenced_parts(study)]
    if not referenced:
        return {"ok": False, "value": None, "governing": None,
                "reason": "No part references a material."}
    missing = [name for name in referenced
               if not isinstance((materials.get(name) or {}).get("yield"), (int, float))]
    if missing:
        return {"ok": False, "value": None, "governing": None,
                "reason": "Missing yield stress for: %s. Enter the stress limit manually."
                          % ", ".join(sorted(set(missing)))}
    if material not in (None, "", GOVERNING):
        name = str(material)
        if name not in referenced:
            return {"ok": False, "value": None, "governing": None,
                    "reason": "%s is not used by any part." % name}
        value = (materials.get(name) or {}).get("yield")
        if not isinstance(value, (int, float)):
            return {"ok": False, "value": None, "governing": None,
                    "reason": "%s has no yield" % name}
        return {"ok": True, "value": float(value) / fos, "governing": name,
                "yield_mpa": float(value), "fos": fos, "material": name,
                "reason": "%s governs at %.4g MPa yield; limit %.4g MPa at FoS %s."
                          % (name, value, float(value) / fos, fos)}
    # T-238: the governing rule shared with FOS (core.materials.governing).
    lowest_entry = materials_mod.governing(
        [{"material": name, "yield_mpa": float(materials[name]["yield"])}
         for name in referenced])
    governing, lowest = lowest_entry["material"], lowest_entry["yield_mpa"]
    return {"ok": True, "value": lowest / fos, "governing": governing,
            "yield_mpa": lowest, "fos": fos, "material": GOVERNING,
            "reason": "%s governs at %.4g MPa yield; limit %.4g MPa at FoS %s."
                      % (governing, lowest, lowest / fos, fos)}


def QtTooltipRole(QtCore):
    """Qt.ToolTipRole on PySide2 and PySide6."""
    try:
        return QtCore.Qt.ItemDataRole.ToolTipRole
    except AttributeError:  # pragma: no cover - PySide2
        return QtCore.Qt.ToolTipRole


def _qt():
    try:
        from PySide6 import QtCore, QtWidgets
    except Exception:  # pragma: no cover
        from PySide2 import QtCore, QtWidgets
    return QtCore, QtWidgets


class ConstraintsPanel:
    """Factory wrapper so Qt is imported only when the panel is built."""

    @staticmethod
    def create(parent=None, study_path=None):
        QtCore, QtWidgets = _qt()
        return _ConstraintsWidget(QtCore, QtWidgets, parent, study_path)


class _ConstraintsWidget:
    def __init__(self, QtCore, QtWidgets, parent=None, study_path=None):
        self.QtCore = QtCore
        self.QtWidgets = QtWidgets
        self.study_path = Path(study_path) if study_path else None
        self._loaded_mtime = None
        self._loading = False
        self._autosave = QtCore.QTimer()
        self._autosave.setSingleShot(True)
        self._autosave.setInterval(500)
        self._autosave.timeout.connect(self.flush)
        self._build(parent)
        self.load()
        self._connect_autosave()

    # ---------------------------------------------------------------- layout
    def _build(self, parent):
        QW = self.QtWidgets
        self.widget = QW.QWidget(parent)
        self.widget.setObjectName("OptiFEM_ConstraintsTab")
        outer = QW.QVBoxLayout(self.widget)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(6)

        limits = QW.QGroupBox("Optimization limits")
        form = QW.QFormLayout(limits)
        self.disp_spin = QW.QDoubleSpinBox()
        self.disp_spin.setDecimals(4)
        self.disp_spin.setRange(1e-6, 1e6)
        self.disp_spin.setValue(DEFAULT_DISP)
        self.disp_spin.setSuffix(" mm")
        self.stress_spin = QW.QDoubleSpinBox()
        self.stress_spin.setDecimals(4)
        self.stress_spin.setRange(1e-6, 1e7)
        self.stress_spin.setValue(DEFAULT_STRESS)
        self.stress_spin.setSuffix(" MPa")
        form.addRow("Max displacement", self.disp_spin)
        form.addRow("Max stress", self.stress_spin)
        outer.addWidget(limits)

        # T-247 (B-007): how stress is measured and limited.
        scoring = QW.QGroupBox("Stress check")
        sform = QW.QFormLayout(scoring)
        self.measure_combo = QW.QComboBox()
        for key, title in MEASURE_ITEMS:
            self.measure_combo.addItem(title, key)
            self.measure_combo.setItemData(self.measure_combo.count() - 1,
                                           MEASURE_TIPS[key], QtTooltipRole(self.QtCore))
        self.measure_combo.setToolTip(MEASURE_TIPS["peak_away_from_edges"])
        self.d_combo = QW.QComboBox()
        self.d_combo.addItem("Auto", "auto")
        self.d_combo.addItem("Fixed", "fixed")
        self.d_combo.setToolTip(D_TIP)
        self.d_spin = QW.QDoubleSpinBox()
        self.d_spin.setDecimals(2)
        self.d_spin.setRange(0.01, 1000.0)
        self.d_spin.setValue(10.0)
        self.d_spin.setSuffix(" mm")
        self.d_spin.setToolTip(D_TIP)
        d_row = QW.QHBoxLayout()
        d_row.addWidget(self.d_combo)
        d_row.addWidget(self.d_spin)
        self.limit_combo = QW.QComboBox()
        for key, title in LIMIT_ITEMS:
            self.limit_combo.addItem(title, key)
            self.limit_combo.setItemData(self.limit_combo.count() - 1,
                                         LIMIT_TIPS[key], QtTooltipRole(self.QtCore))
        self.limit_combo.setToolTip(LIMIT_TIPS["per_part_fos"])
        self.part_fos_spin = QW.QDoubleSpinBox()
        self.part_fos_spin.setDecimals(2)
        self.part_fos_spin.setRange(0.1, 10.0)
        self.part_fos_spin.setSingleStep(0.1)
        self.part_fos_spin.setValue(DEFAULT_SCORING_FOS)
        self.part_fos_spin.setToolTip("Factor of safety: limit = yield / FOS per part.")
        sform.addRow("Stress measure", self.measure_combo)
        sform.addRow("Distance d", d_row)
        sform.addRow("Limit", self.limit_combo)
        sform.addRow("FOS", self.part_fos_spin)
        self.scoring_label = QW.QLabel("")
        self.scoring_label.setWordWrap(True)
        sform.addRow(self.scoring_label)
        for widget in (self.measure_combo, self.d_combo, self.limit_combo):
            widget.currentIndexChanged.connect(lambda _index: self._sync_scoring())
        self.part_fos_spin.valueChanged.connect(lambda _value: self._sync_scoring())
        outer.addWidget(scoring)

        yield_box = QW.QGroupBox("Stress from material yield")
        vbox = QW.QVBoxLayout(yield_box)
        self.yield_check = QW.QCheckBox("Use material yield stress")
        self.yield_check.setToolTip(
            "Take the minimum yield stress across the referenced materials, divide "
            "it by the factor of safety, and use that as the max stress limit.")
        self.yield_check.toggled.connect(self._sync_yield)
        self.fos_spin = QW.QDoubleSpinBox()
        self.fos_spin.setDecimals(2)
        self.fos_spin.setRange(0.1, 10.0)
        self.fos_spin.setSingleStep(0.1)
        self.fos_spin.setValue(DEFAULT_FOS)
        self.fos_spin.valueChanged.connect(lambda _value: self._sync_yield(True))
        self.material_combo = QW.QComboBox()
        self.material_combo.setToolTip(
            "Materials referenced by the study's parts. Governing uses the "
            "lowest yield of those materials.")
        self.material_combo.currentIndexChanged.connect(
            lambda _index: self._sync_yield(True))
        self.material_combo.setEnabled(False)
        row = QW.QHBoxLayout()
        row.addWidget(self.yield_check)
        row.addWidget(QW.QLabel("Material"))
        row.addWidget(self.material_combo, 1)
        vbox.addLayout(row)
        row = QW.QHBoxLayout()
        row.addWidget(QW.QLabel("Factor of safety"))
        row.addWidget(self.fos_spin)
        row.addStretch(1)
        vbox.addLayout(row)
        self.yield_label = QW.QLabel("")
        self.yield_label.setWordWrap(True)
        vbox.addWidget(self.yield_label)
        outer.addWidget(yield_box)

        # T-255 (F-08): bolt pretension entry (one fastener row in study.json "bolts").
        from OptiFEM.gui import fasteners_panel
        self.fasteners = fasteners_panel.build_group(self.QtCore, QW, self)
        outer.addWidget(self.fasteners.box)

        self.status_label = QW.QLabel("")
        self.status_label.setWordWrap(True)
        outer.addWidget(self.status_label)
        row = QW.QHBoxLayout()
        self.save_button = QW.QPushButton("Save limits")
        self.save_button.clicked.connect(self.save)
        self.reload_button = QW.QPushButton("Reload")
        self.reload_button.clicked.connect(self.load)
        row.addWidget(self.save_button)
        row.addWidget(self.reload_button)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)

    # ------------------------------------------------------------- behaviour
    def _sync_scoring(self):
        """Enable d only for M1 (spin only when fixed), FOS only per part."""
        measure = self.measure_combo.currentData()
        fixed = self.d_combo.currentData() == "fixed"
        self.d_combo.setEnabled(measure == "peak_away_from_edges")
        self.d_spin.setEnabled(measure == "peak_away_from_edges" and fixed)
        per_part = self.limit_combo.currentData() == "per_part_fos"
        self.part_fos_spin.setEnabled(per_part)
        # The single Max stress value is not used while the limit is per part.
        self.stress_spin.setEnabled(not per_part and not self.yield_check.isChecked())
        self.measure_combo.setToolTip(MEASURE_TIPS.get(measure, ""))
        self.limit_combo.setToolTip(LIMIT_TIPS.get(self.limit_combo.currentData(), ""))
        text = ""
        if per_part and self.study_path:
            preview = apply_scoring(self.study(), measure, not fixed, self.d_spin.value(),
                                    "per_part_fos", self.part_fos_spin.value()) \
                if _valid(self.part_fos_spin.value()) else self.study()
            text = scoring_text(preview, self.study_path.parent)
        self.scoring_label.setText(text)
        self.scoring_label.setVisible(bool(text))

    def scoring_values(self):
        return {"measure": self.measure_combo.currentData(),
                "d_auto": self.d_combo.currentData() != "fixed",
                "d_mm": self.d_spin.value(),
                "limit": self.limit_combo.currentData(),
                "fos": self.part_fos_spin.value()}

    def _load_scoring(self, study):
        values = read_scoring(study)
        index = self.measure_combo.findData(values["measure"])
        self.measure_combo.setCurrentIndex(index if index >= 0 else
                                           self.measure_combo.findData("raw"))
        self.d_combo.setCurrentIndex(self.d_combo.findData(
            "auto" if values["d_auto"] else "fixed"))
        if values["d_mm"]:
            self.d_spin.setValue(values["d_mm"])
        index = self.limit_combo.findData(values["limit"])
        self.limit_combo.setCurrentIndex(index if index >= 0 else
                                         self.limit_combo.findData("single"))
        self.part_fos_spin.setValue(values["fos"])
        self._sync_scoring()

    def _connect_autosave(self):
        """Auto-save every edit with a 500 ms debounce (T-165)."""
        for widget in (self.disp_spin, self.stress_spin, self.fos_spin,
                       self.d_spin, self.part_fos_spin):
            widget.valueChanged.connect(lambda *_args: self._schedule())
        for widget in (self.measure_combo, self.d_combo, self.limit_combo):
            widget.currentIndexChanged.connect(lambda *_args: self._schedule())
        self.yield_check.toggled.connect(lambda *_args: self._schedule())
        self.material_combo.currentIndexChanged.connect(lambda *_args: self._schedule())
        self.fasteners.connect_changed(self._schedule)

    def _schedule(self):
        if getattr(self, "_loading", False):
            return
        self._autosave.start()

    def flush(self):
        """Write pending edits now (debounce elapsed or FreeCAD closing)."""
        if self._autosave.isActive():
            self._autosave.stop()
        if getattr(self, "_loading", False):
            return None
        return self.save()

    def _mtime(self):
        try:
            return Path(self.study_path).stat().st_mtime_ns if self.study_path else None
        except OSError:
            return None

    def reload_if_changed(self):
        """Re-read study.json when it changed on disk (T-164)."""
        current = self._mtime()
        if current is None or current == self._loaded_mtime:
            return False
        self.load()
        return True

    def active_study_path(self):
        """The same study the Run tab uses, resolved at save time (T-163).

        Order: the panel's own path, the active FreeCAD document's
        OptiFEM_StudyPath, the document-folder study.json, then the dock lookup.
        """
        candidates = []
        if self.study_path:
            candidates.append(Path(self.study_path))
        try:
            import FreeCAD
            document = FreeCAD.ActiveDocument
        except Exception:
            document = None
        if document is not None:
            stored = getattr(document, "OptiFEM_StudyPath", None)
            if stored:
                candidates.append(Path(stored))
            base = getattr(document, "FileName", "") or ""
            if base:
                candidates.append(Path(base).parent / "study.json")
        try:
            from OptiFEM.ui import docks
            study_path, _workdir = docks._study_paths()
            if study_path:
                candidates.append(Path(study_path))
        except Exception:
            pass
        for candidate in candidates:
            if candidate and candidate.is_file():
                self.study_path = candidate
                return candidate
        return None

    def study(self):
        if not self.study_path or not self.study_path.is_file():
            return {}
        try:
            return json.loads(self.study_path.read_text(encoding="utf-8"))
        except ValueError:
            return {}

    def load(self):
        """Populate from the file on disk (never from a cached dict)."""
        self._loaded_mtime = self._mtime()
        self._loading = True
        study = self.study()
        disp, stress = read_limits(study)
        if disp:
            self.disp_spin.setValue(disp)
        if stress:
            self.stress_spin.setValue(stress)
        self.refresh_materials()
        notice = ""
        source = stress_source(study)
        if source and str(source.get("mode")) == "yield":
            try:
                self.fos_spin.setValue(float(source.get("fos") or DEFAULT_FOS))
            except (TypeError, ValueError):
                pass
            material = str(source.get("material") or GOVERNING)
            index = self.material_combo.findData(material)
            if index >= 0:
                self.material_combo.setCurrentIndex(index)
            else:
                self.material_combo.setCurrentIndex(
                    self.material_combo.findData(GOVERNING))
                notice = ("Material %r is no longer used; falling back to "
                          "Governing." % material)
            self.yield_check.setChecked(True)
        else:
            self.yield_check.setChecked(False)
        self._sync_yield(True)
        if notice:
            self.yield_label.setText(notice)
        self._load_scoring(study)
        self.fasteners.load(study)
        self._loading = False
        self.status_label.setText("Loaded limits from %s" % (self.study_path or "no study"))
        return disp, stress

    def refresh_materials(self):
        """Rebuild the dropdown from the materials the parts actually use."""
        study = self.study()
        base = self.study_path.parent if self.study_path else Path(".")
        previous = self.material_combo.currentData() if self.material_combo.count() else GOVERNING
        materials, _pm, _error = resolved_materials(study, base)
        self.material_combo.blockSignals(True)
        self.material_combo.clear()
        self.material_combo.addItem(GOVERNING_LABEL, GOVERNING)
        names = used_materials(study)
        for name in names:
            value = (materials.get(name) or {}).get("yield")
            label = ("%s (%s MPa)" % (name, ("%.4g" % float(value)))
                     if isinstance(value, (int, float)) else "%s (no yield)" % name)
            self.material_combo.addItem(label, name)
        index = self.material_combo.findData(previous) if previous else 0
        self.material_combo.setCurrentIndex(index if index >= 0 else 0)
        self.material_combo.blockSignals(False)
        self.material_combo.setEnabled(self.yield_check.isChecked())
        self.used_materials = names
        return names

    def _sync_yield(self, checked=False):
        enabled = self.yield_check.isChecked()
        self.fos_spin.setEnabled(enabled)
        self.material_combo.setEnabled(enabled)
        self.stress_spin.setEnabled(not enabled)
        if not enabled:
            self.yield_label.setText("")
            return None
        base = self.study_path.parent if self.study_path else Path(".")
        material = self.material_combo.currentData() or GOVERNING
        result = yield_limit(self.study(), base, self.fos_spin.value(), material)
        if result["ok"]:
            self.stress_spin.setValue(result["value"])
            self.yield_label.setText(result["reason"])
            return result
        # Refuse rather than guess: revert to manual entry and say why.
        self.yield_check.blockSignals(True)
        self.yield_check.setChecked(False)
        self.yield_check.blockSignals(False)
        self.fos_spin.setEnabled(False)
        self.stress_spin.setEnabled(True)
        self.yield_label.setText("Cannot use yield stress: " + result["reason"])
        return result

    def values(self):
        return self.disp_spin.value(), self.stress_spin.value()

    def save(self):
        path = self.active_study_path()
        if path is None:
            self.status_label.setText("No study loaded; open a study first.")
            return None
        disp, stress = self.values()
        error = validate_limits(disp, stress)
        if error:
            self.status_label.setText(error)
            return None
        source = None
        if self.yield_check.isChecked():
            source = {"mode": "yield",
                      "material": self.material_combo.currentData() or GOVERNING,
                      "fos": self.fos_spin.value()}
        # T-164: the write path must be the same file the Run tab/preflight read.
        read_path = None
        try:
            from OptiFEM.ui import docks
            read_path, _workdir = docks._study_paths()
        except Exception:
            read_path = None
        if read_path and Path(read_path).resolve() != Path(path).resolve():
            self.status_label.setText(
                "ERROR: saved to %s but the Run tab reads %s"
                % (path, read_path))
            return None
        scoring = self.scoring_values()
        error = validate_scoring(**scoring)
        if error:
            self.status_label.setText(error)
            return None
        bolt_error = self.fasteners.save(path)
        if bolt_error:
            self.status_label.setText(bolt_error)
            return None
        write_limits(path, disp, stress, source, scoring=scoring)
        # T-163: re-read the file and verify the block really landed.
        saved = read_limits(_read_study(path))
        stored_source = stress_source(_read_study(path))
        stored_scoring = read_scoring(_read_study(path))
        ok = (saved[0] is not None and abs(float(saved[0]) - disp) < 1e-9
              and saved[1] is not None and abs(float(saved[1]) - stress) < 1e-9)
        if source is not None:
            ok = ok and stored_source is not None \
                and stored_source.get("material") == source.get("material") \
                and abs(float(stored_source.get("fos") or 0) - float(source["fos"])) < 1e-9
        ok = ok and stored_scoring["measure"] == scoring["measure"] \
            and stored_scoring["limit"] == scoring["limit"]
        if not ok:
            self.status_label.setText(
                "ERROR: limits were not written to %s" % path)
            return None
        self.status_label.setText("Saved limits to %s" % path)
        return disp, stress


__all__ = ["ConstraintsPanel", "read_limits", "validate_limits",
           "apply_limits", "write_limits", "yield_limit", "resolved_materials",
           "read_scoring", "apply_scoring", "validate_scoring", "scoring_text",
           "MEASURE_ITEMS", "LIMIT_ITEMS", "MEASURE_TIPS", "LIMIT_TIPS",
           "DEFAULT_DISP", "DEFAULT_STRESS", "DEFAULT_FOS"]
