"""T-222 (F-02): mesh size advisor -- recommendation, cost estimate, accuracy.

Every number here is an estimate or a heuristic and says so. The math is
pure Python; only bbox_diag_mm() touches a FreeCAD document (duck-typed, so
tests pass stub objects).

Model (documented in RUN.md):
  recommended size = clamp(diag/40 if order 2 else diag/50, 1, 20) mm,
                     rounded to 0.5 mm, then kept below min_wall/2 when a
                     wall parameter pair exists (the preflight rule).
  calibration      = k = elements * size^3 / V from the latest successful
                     run rows (median over rows), with that run's wall time.
  elements         ~ k * V / size^3. gmsh produces the same tetrahedra at
                     order 1 and 2 (order 2 adds mid-side nodes), so the
                     element count does not change with order; the order
                     factor (~8x nodes/DOF) scales the solve cost instead.
  memory per run   ~ base + elements x bytes/element (T-223). Measured from
                     study.db peak_rss_bytes (worker + solver process tree)
                     when present, per (element order, contact / no contact)
                     (T-231); otherwise the conservative defaults
                     350 MB + 20 KB/element (order 1) / 115 KB/element
                     (order 2): the measured values (16 and 92 KB/element,
                     see DEFAULT_BYTES_PER_ELEMENT) x a 1.25 safety factor.
  measured basis   = (T-245, G-129) the study's own measurement records
                     (study.db measurements: peak RSS, elements, nodes,
                     order, contact type none/ties/contact, part count, host;
                     local and imported offload runs alike), per (order,
                     contact type). Inside the measured range: base +
                     bytes/element (least squares over two or more meshes).
                     Beyond the largest measured mesh, never floored at the
                     default: one measured mesh scales the per-element part
                     with (elements ratio)^1.2 plus a 15% margin; two or more
                     meshes use the fitted power law (exponent >= 1).
  no basis (T-231) = no measured peak for the requested (order, contact):
                     the launch guard never admits blindly. It estimates
                     the elements as k*V/size^3 (k from any calibration of
                     the study, else DEFAULT_K = 8.5; V from a calibration,
                     the study or the model), applies the defaults through
                     the normal budget logic and runs the first sample alone
                     as a probe. Without a volume it admits 1 worker.
  design volume    = (T-232) V in k*V/size^3 is the LARGEST design the stage
                     can run, not the base model: the volume of every planned
                     sample (pilot, campaign, optimize DOE, verify points),
                     else the largest over the parameter-range corners (all
                     2^d corners up to d = 4, else a one-at-a-time monotone
                     search), from recomputing a temporary copy of the model;
                     when the CAD cannot be evaluated, the base volume x
                     VOLUME_FALLBACK_FACTOR (2). Calibrated memory stays
                     base + bytes/element; only the elements follow V_i.
  memory budget    = MemAvailable - reserve, reserve = max(2 GB, 15% of RAM);
                     the launch guard reduces workers to fit and refuses when
                     one run (or the verify run, size/1.5 = ~3.4x elements)
                     does not fit.
  time per run     ~ last_wall x elements_new/elements_old x order factor
  campaign         ~ samples x per-run / workers
  accuracy band    = C x (size/feature)^p, p = 2 (order 2) or 1 (order 1),
                     C = 0.25 (order 2) / 0.5 (order 1): a heuristic, not a
                     convergence result.
"""

import json
import math
import os
import sqlite3
import statistics
import sys
from pathlib import Path

from OptiFEM.core import mesh_settings

DIVISORS = {1: 50.0, 2: 40.0}
MIN_RECOMMENDED_MM = 1.0
MAX_RECOMMENDED_MM = 20.0
STEP_MM = 0.5
MIN_SIZE_MM = 1.0
MAX_SIZE_MM = 50.0
GIB = 1024.0 ** 3
# Conservative per-run memory defaults, used when no measured peak RSS exists
# for the requested (order, contact) combination (T-223, raised in T-231).
# default = measured bytes/element x DEFAULT_SAFETY_FACTOR, on a 350 MB base.
#   order 1: hub measurement 2026-11-11, operator model at 2.5 mm order 1:
#     ccx ~2.0 GB RSS for ~135k estimated tetrahedra (~16 KB/element) next to
#     a FreeCADCmd worker at ~0.33 GB. 16 x 1.25 = 20 KB/element. (T-230's
#     order-1 3 mm run with contact peaked at 1.27 GB for 91,646 elements,
#     ~9.6 KB/element, so 20 covers it too.)
#   order 2: evidence T-230, smoke o2-3mm-harness-fixed (C3D10 + contact,
#     3 mm): the run of the 91,646-element variant had reached 8,883,146,752
#     bytes RSS when the watchdog killed it, a lower bound:
#     (8,883,146,752 - 350 MB) / 91,646 = 92,924 bytes = 90.7 KB/element,
#     rounded up to 92. 92 x 1.25 = 115 KB/element, i.e. ~10.4 GB at 91,646
#     elements (the other run: 4.4 GB at 57,338 elements, 68.6 KB/element).
# Contact and no contact have separate measured bases; no order-2 run
# without contact has been measured, so both use the contact value as the
# conservative default.
DEFAULT_SAFETY_FACTOR = 1.25
MEASURED_KB_PER_ELEMENT = {1: 16.0, 2: 92.0}
DEFAULT_BYTES_PER_ELEMENT = {
    order: value * DEFAULT_SAFETY_FACTOR * 1024
    for order, value in MEASURED_KB_PER_ELEMENT.items()}
BYTES_PER_ELEMENT = DEFAULT_BYTES_PER_ELEMENT
DEFAULT_BYTES_PER_ELEMENT_CONTACT = dict(DEFAULT_BYTES_PER_ELEMENT)
DEFAULT_BASE_BYTES = 350.0 * 1024 * 1024
DEFAULT_LABEL = "default (no measurement yet)"
MEASURED_LABEL = "measured"
MEMORY_DEFAULT_BASIS = {
    1: (DEFAULT_LABEL + ": 350 MB + %.0f KB/element (order 1%s) = 1.25 x the "
        "hub measurement ~2.0 GB ccx RSS for ~135k tets at 2.5 mm order 1"),
    2: (DEFAULT_LABEL + ": 350 MB + %.0f KB/element (order 2%s) = 1.25 x the "
        "T-230 measurement 8.9 GB RSS for ~92k C3D10 tets with contact at 3 mm"),
}
# Elements ~ k * V / size^3. Without a calibration k is the regular
# tetrahedron value 6*sqrt(2) = 8.49 (edge = size), rounded to 8.5; the
# bamboo-joint pilots measured k = 4.9 .. 6.5, so the default overestimates.
DEFAULT_K = 8.5
# Measured bytes/element are trusted up to this multiple of the largest
# measured mesh; beyond it (solver fill-in grows faster than linear) the
# default is a floor.
EXTRAPOLATE_FACTOR = 2.0  # legacy (T-231); T-245 extrapolates measurements
# T-245 (G-129): beyond the largest measured mesh of the same study, order and
# contact type, a measured basis extrapolates itself instead of falling back
# to the default (which overestimates tied multi-part order-2 models ~3x):
# one measured mesh -> the per-element part scales with the elements ratio to
# the power 1.2 (solver fill-in grows faster than linear) plus a 15% margin;
# two or more meshes -> the power law fitted to them, exponent >= 1.
SINGLE_POINT_EXPONENT = 1.2
SINGLE_POINT_MARGIN = 1.15
MIN_FIT_EXPONENT = 1.0
# Element counts within 10% are one mesh (two targets at one level).
DISTINCT_MESH_RATIO = 1.1
# Contact type of a memory basis (T-245): no contact pair, only tie/bonded
# pairs, or any other contact (penalty/friction).
CONTACT_KINDS = ("none", "ties", "contact")
_KIND_SUFFIX = {"none": "", "ties": "+ties", "contact": "+contact"}
_KIND_TEXT = {"none": "", "ties": " with ties", "contact": " with contact"}
RESERVE_MIN_BYTES = 2 * GIB
RESERVE_FRACTION = 0.15
ORDER_FACTOR = 8.0  # order 2 vs order 1 nodes/DOF (mid-side nodes)
MEMORY_FRACTION = 0.70  # legacy (T-222); the T-223 budget replaces it
CAMPAIGN_WARN_S = 30 * 60
ORDER2_TIME_RATIO = 3.0
BAND_C = {1: 0.5, 2: 0.25}
BAND_P = {1: 1, 2: 2}
BAND_ASSUMPTION = ("heuristic: C x (size/feature)^p with C=0.5, p=1 for "
                   "order 1 and C=0.25, p=2 for order 2, i.e. one element "
                   "across the feature gives ~50% (linear) / ~25% (quadratic) "
                   "stress error and the error falls with refinement at the "
                   "element's nominal rate; not a convergence study")
SINGULARITY_TEXT = ("stress at contacts, fillets and singularities does not "
                    "converge with refinement; treat peak stress there with care")
NO_BASIS = "no basis yet — run a pilot"
# T-232 (G-113): when the CAD of the planned designs cannot be evaluated, the
# launch guard uses the base volume x this factor (sampled variants of the
# bamboo joint reached 2.58 x the base volume inside its ranges).
VOLUME_FALLBACK_FACTOR = 2.0
# Up to this many sampled parameters every corner of the ranges is evaluated
# (2^d CAD recomputes); beyond it a one-at-a-time monotone search is used.
VOLUME_CORNER_LIMIT = 4


# ------------------------------------------------------------- geometry
def _bound_box(obj):
    shape = getattr(obj, "Shape", None)
    box = getattr(shape, "BoundBox", None)
    if box is None:
        return None
    try:
        values = [float(getattr(box, name)) for name in
                  ("XMin", "YMin", "ZMin", "XMax", "YMax", "ZMax")]
    except (TypeError, ValueError, AttributeError):
        return None
    if any(math.isinf(value) or value != value for value in values):
        return None
    return values


def _study_part_names(study):
    names = []
    for part in (study or {}).get("parts") or []:
        if isinstance(part, dict) and part.get("name"):
            names.append(str(part["name"]))
    return names


def bbox_info(doc, parts):
    """Bounding box of the given parts' solids (T-143: only the study parts).

    `parts` is a list of names or objects. Returns {diag_mm, extents_mm,
    min_extent_mm, volume_mm3, parts} or None when nothing has a box.
    """
    boxes, used, volume = [], [], 0.0
    for part in parts or []:
        obj = part
        if isinstance(part, str):
            obj = doc.getObject(part) if doc is not None else None
        elif hasattr(part, "object") and not hasattr(part, "Shape"):
            obj = part.object
        if obj is None:
            continue
        box = _bound_box(obj)
        if box is None:
            continue
        boxes.append(box)
        used.append(str(getattr(obj, "Name", part)))
        try:
            volume += float(obj.Shape.Volume)
        except Exception:
            pass
    if not boxes:
        return None
    low = [min(box[i] for box in boxes) for i in range(3)]
    high = [max(box[i + 3] for box in boxes) for i in range(3)]
    extents = [high[i] - low[i] for i in range(3)]
    diag = math.sqrt(sum(value * value for value in extents))
    per_part = [min(box[i + 3] - box[i] for i in range(3)) for box in boxes]
    return {"diag_mm": round(diag, 6), "extents_mm": [round(v, 6) for v in extents],
            "min_extent_mm": round(min(per_part), 6),
            "volume_mm3": round(volume, 6) if volume > 0 else None,
            "parts": used}


def bbox_diag_mm(doc, parts):
    """Diagonal (mm) of the study parts' combined bounding box, or None."""
    info = bbox_info(doc, parts)
    return info["diag_mm"] if info else None


def document_bbox(doc, study):
    """bbox_info() for the study's parts (every solid when it lists none)."""
    names = _study_part_names(study)
    if names:
        return bbox_info(doc, names)
    try:
        from OptiFEM.core import parts as parts_mod
        solids = parts_mod.list_solids(doc)
    except Exception:
        solids = []
    return bbox_info(doc, [item.object for item in solids])


# ------------------------------------------------------- recommendation
def round_step(value, step=STEP_MM):
    return round(round(float(value) / step) * step, 6)


def recommended_size(diag, order=1, min_wall=None):
    """{size, basis:{diag_mm, divisor, ...}}; size None without a diagonal."""
    order = 2 if int(order or 1) >= 2 else 1
    divisor = DIVISORS[order]
    basis = {"diag_mm": diag, "divisor": divisor, "order": order,
             "clamp_mm": [MIN_RECOMMENDED_MM, MAX_RECOMMENDED_MM],
             "step_mm": STEP_MM}
    if not diag or diag <= 0:
        basis["note"] = "no bounding box; open the model or check the parts"
        return {"size": None, "basis": basis}
    raw = float(diag) / divisor
    size = round_step(raw)
    size = min(MAX_RECOMMENDED_MM, max(MIN_RECOMMENDED_MM, size))
    basis["raw_mm"] = round(raw, 6)
    text = "bbox diagonal %.4g mm / %g" % (diag, divisor)
    if min_wall:
        limit = float(min_wall) / 2.0
        basis["min_wall_mm"] = float(min_wall)
        if size >= limit:
            # Largest 0.5 mm step strictly below wall/2, so the preflight
            # rule (size >= wall/2 warns) stays quiet; never below 1 mm.
            capped = math.floor((limit - 1e-9) / STEP_MM) * STEP_MM
            size = max(MIN_RECOMMENDED_MM, round(capped, 6))
            basis["wall_cap_mm"] = size
            text += ", capped below min wall %.4g mm / 2" % min_wall
    basis["text"] = text
    return {"size": size, "basis": basis}


# ---------------------------------------------------------- calibration
def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _db_rows(db_path):
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        con.row_factory = sqlite3.Row
        # SELECT * so a study.db with the T-223 peak_rss_bytes column (and
        # one without it) both read.
        rows = [dict(row) for row in con.execute(
            "SELECT * FROM runs WHERE status IN ('done', 'failed') "
            "ORDER BY run_id")]
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    return rows


def _row_volume(result, study):
    results = (result or {}).get("results") or {}
    volumes = results.get("mass_cad_volumes_mm3")
    if isinstance(volumes, dict) and volumes:
        try:
            total = sum(float(value) for value in volumes.values())
        except (TypeError, ValueError):
            total = 0.0
        if total > 0:
            return total, "result mass_cad_volumes_mm3"
    declared = []
    for part in (study or {}).get("parts") or []:
        value = part.get("volume_mm3") if isinstance(part, dict) else None
        if isinstance(value, (int, float)) and value > 0:
            declared.append(float(value))
    if declared:
        return sum(declared), "study parts[].volume_mm3"
    return None, None


# Stores that calibrate k (elements per volume) and time; T-245 adds the
# convergence levels (the newest store wins, so after a level is solved its
# own designs and mesh set k for the next level's estimate).
K_DB_PATTERNS = ("study.db", "doe/study.db", "pilot-*/study.db", "pilot/study.db",
                 "convergence/*/study.db")
# Stores whose measured peaks calibrate memory (T-245): every store of the
# study's working folder, verify, infill and convergence included.
MEMORY_DB_PATTERNS = K_DB_PATTERNS + ("infill*/study.db", "verify*/study.db",
                                      "verify*/fallback/study.db")


def _candidate_dbs(workdir, patterns=K_DB_PATTERNS):
    workdir = Path(workdir)
    found = []
    for pattern in patterns:
        found.extend(path for path in workdir.glob(pattern) if path.is_file())
    return sorted(set(found), key=lambda path: path.stat().st_mtime, reverse=True)


def _db_measurements(db_path):
    """{run_id: measurement record} of a store (T-245); {} without them."""
    try:
        from OptiFEM.core import study_db
        return {int(item["run_id"]): item for item in study_db.read_measurements(db_path)
                if item.get("run_id") is not None}
    except Exception:
        return {}


def _apply_measurement(row, record):
    """The memory fields of a calibration row from its measurement record."""
    row = dict(row)
    for key, field in (("elements", "elements"), ("nodes", "nodes"),
                       ("order", "mesh_order"), ("peak_rss_bytes", "peak_rss_bytes"),
                       ("contact_type", "contact_type"), ("parts", "parts"),
                       ("host", "host"), ("source", "source")):
        if record.get(field) not in (None, ""):
            row[key] = record[field]
    if record.get("contact_type"):
        row["contact"] = record["contact_type"] != "none"
    if record.get("killed"):
        row["killed"] = True
    row["measurement"] = True
    return row


def measurement_record(run_id, result=None, job=None, study=None, peak=None,
                       wall_time=None, host=None, killed=False, meta=None,
                       param_hash=None, signature=None, status=None, source="local"):
    """study.db measurement record of one finished solve (T-245): peak RSS
    with elements, nodes, order, size, contact type and part count from its
    result.json (or mesh_meta.json for a run the watchdog killed). None
    without a peak or an element count."""
    try:
        peak = int(peak or 0)
    except (TypeError, ValueError):
        peak = 0
    mesh = dict((result or {}).get("mesh") or {})
    meta = meta or {}
    elements = mesh.get("elements") or meta.get("elements")
    if peak <= 0 or not elements:
        return None
    job_mesh = mesh_settings.normalise(job.get("mesh")) if isinstance(
        (job or {}).get("mesh"), dict) else {}
    parts = None
    orders = mesh.get("part_orders")
    volumes = ((result or {}).get("results") or {}).get("mass_cad_volumes_mm3")
    if isinstance(orders, dict) and orders:
        parts = len(orders)
    elif isinstance(volumes, dict) and volumes:
        parts = len(volumes)
    elif isinstance((job or {}).get("parts"), list):
        parts = len(job["parts"])
    elif isinstance((study or {}).get("parts"), list):
        parts = len(study["parts"])
    source_payload = result if result else meta
    return {"run_id": int(run_id), "param_hash": param_hash, "signature": signature,
            "status": status, "elements": int(elements),
            "nodes": mesh.get("nodes") or meta.get("nodes"),
            "mesh_order": _order(mesh.get("mesh_order") or meta.get("mesh_order")
                                 or job_mesh.get("order")),
            "mesh_size": mesh.get("mesh_size") or meta.get("mesh_size")
            or job_mesh.get("size"),
            "contact_type": _row_contact_kind(source_payload, job or {}, study),
            "parts": parts, "peak_rss_bytes": peak, "wall_time": wall_time,
            "killed": bool(killed), "host": host, "source": source}


def measurement_from_run(row, run_dir, job=None, study=None, host=None,
                         source="local"):
    """measurement_record() of a runs row from its run folder (result.json,
    job.json, mesh_meta.json); used to back-fill stores written before
    T-245 (offload import). None without a usable peak."""
    run_dir = Path(run_dir)
    result = _read_json(run_dir / "result.json")
    if job is None:
        job = _read_json(run_dir.parent / "job.json") or {}
    killed = row.get("status") != "done"
    if killed:
        code = (result or {}).get("failure_code") or row.get("failure_code")
        if code != "R001":
            return None
        result = None
    elif not isinstance(result, dict) or result.get("status") != "ok":
        return None
    meta = _read_json(run_dir / "mesh_meta.json") if killed else None
    return measurement_record(row.get("run_id"), result=result, job=job, study=study,
                              peak=row.get("peak_rss_bytes"),
                              wall_time=row.get("wall_time"), host=host,
                              killed=killed, meta=meta,
                              param_hash=row.get("param_hash"),
                              signature=row.get("signature"),
                              status=row.get("status"), source=source)


def calibration_from_rows(rows):
    """Median calibration from row dicts {elements, nodes, order, size,
    wall_time_s, volume_mm3}; None when no row is usable."""
    usable = [row for row in rows if row.get("elements") and row.get("size")
              and row.get("volume_mm3") and row.get("wall_time_s")]
    if not usable:
        return None
    # Rows the watchdog killed (T-231) give k only when nothing finished.
    finished = [row for row in usable if not row.get("killed")]
    killed_only = not finished
    usable = finished or usable
    # Keep the rows of the most common mesh only (one calibration mesh).
    keys = [(round(float(row["size"]), 6), int(row.get("order") or 1))
            for row in usable]
    common = max(set(keys), key=keys.count)
    usable = [row for row, key in zip(usable, keys) if key == common]
    ks = [float(row["elements"]) * float(row["size"]) ** 3 / float(row["volume_mm3"])
          for row in usable]
    memory = memory_calibration(rows)
    return {
        "memory": memory,
        "k": statistics.median(ks),
        "size": common[0],
        "order": common[1],
        "elements": statistics.median(float(row["elements"]) for row in usable),
        "nodes": statistics.median(float(row.get("nodes") or 0) for row in usable),
        "wall_time_s": statistics.median(float(row["wall_time_s"]) for row in usable),
        "volume_mm3": statistics.median(float(row["volume_mm3"]) for row in usable),
        "rows": len(usable),
        "killed_only": killed_only,
    }


def _row_contact(result, job, study):
    """Whether a run had a contact pair: the worker's flag (T-231), else the
    job's contacts, else the study's."""
    value = (result or {}).get("contact")
    if isinstance(value, bool):
        return value
    if isinstance(job, dict) and "contacts" in job:
        return has_contacts(job)
    return has_contacts(study)


def _row_contact_kind(result, job, study):
    """'none', 'ties' or 'contact' of a run (T-245): the worker's contact flag
    (or the job's/study's pairs) says whether it had contact; the job's pairs,
    else the study's, say which type. A flagged run whose pairs are unknown
    counts as 'contact' (conservative)."""
    if not _row_contact(result, job, study):
        return "none"
    kind = contact_kind(job) if isinstance(job, dict) and "contacts" in job \
        else contact_kind(study)
    return kind if kind != "none" else "contact"


def _killed_row(row, run_dir, job, study):
    """Memory row of a sample the watchdog killed (R001), or None.

    The peak is a lower bound (the run was still growing). Elements come
    from run/mesh_meta.json, which the worker writes before ccx starts."""
    if not row.get("peak_rss_bytes"):
        return None
    result = _read_json(Path(run_dir) / "result.json")
    code = (result or {}).get("failure_code") or row.get("failure_code")
    if code != "R001":
        return None
    meta = _read_json(Path(run_dir) / "mesh_meta.json")
    if not isinstance(meta, dict) or not meta.get("elements"):
        return None
    job_mesh = mesh_settings.normalise(job.get("mesh")) if isinstance(
        job.get("mesh"), dict) else {}
    return {"elements": meta.get("elements"), "nodes": meta.get("nodes"),
            "order": meta.get("mesh_order") or job_mesh.get("order"),
            "size": meta.get("mesh_size") or job_mesh.get("size"),
            "wall_time_s": row.get("wall_time"),
            "volume_mm3": meta.get("volume_mm3"),
            "volume_source": "mesh_meta.json",
            "peak_rss_bytes": row.get("peak_rss_bytes"),
            "contact": _row_contact(meta, job, study),
            "contact_type": _row_contact_kind(meta, job, study), "killed": True,
            "run_id": row.get("run_id"),
            "finished_at": row.get("finished_at")}


def calibration(workdir, study=None):
    """Calibration from the newest study.db with successful rows, or None.

    Reads each done row's result.json (elements, nodes, mesh order, CAD
    volumes), the sibling job.json (requested size) and the row's wall_time.
    """
    if not workdir or not Path(workdir).is_dir():
        return None
    memory_rows = []
    found = None
    k_dbs = set(_candidate_dbs(workdir))
    for db_path in _candidate_dbs(workdir, MEMORY_DB_PATTERNS):
        rows = []
        measured = _db_measurements(db_path)
        for row in _db_rows(db_path):
            # The variant next to this study.db first: a copied or archived
            # workdir keeps its rows, but result_path still names the old place.
            local = (Path(db_path).parent / "variants"
                     / str(row.get("param_hash") or "")[:16] / "run" / "result.json")
            result_path = str(local) if local.is_file() else row.get("result_path")
            if row.get("status") != "done":
                # T-231: a run the watchdog killed still calibrates memory.
                run_dir = Path(result_path).parent if result_path else local.parent
                killed = _killed_row(
                    row, run_dir, _read_json(run_dir.parent / "job.json") or {}, study)
                if killed:
                    record = measured.pop(int(row.get("run_id") or -1), None)
                    rows.append(_apply_measurement(killed, record) if record
                                else killed)
                continue
            if not result_path:
                continue
            result = _read_json(result_path)
            if not isinstance(result, dict) or result.get("status") != "ok":
                continue
            job = _read_json(Path(result_path).parent.parent / "job.json") or {}
            mesh = (result.get("mesh") or {})
            job_mesh = mesh_settings.normalise(job.get("mesh")) if isinstance(
                job.get("mesh"), dict) else None
            volume, volume_source = _row_volume(result, study)
            item = {"elements": mesh.get("elements"), "nodes": mesh.get("nodes"),
                    "order": mesh.get("mesh_order") or (job_mesh or {}).get("order"),
                    "size": (mesh.get("mesh_size")
                             or (job_mesh or {}).get("size")),
                    "wall_time_s": row.get("wall_time"),
                    "volume_mm3": volume, "volume_source": volume_source,
                    "peak_rss_bytes": row.get("peak_rss_bytes"),
                    "contact": _row_contact(result, job, study),
                    "contact_type": _row_contact_kind(result, job, study),
                    "run_id": row.get("run_id"),
                    "finished_at": row.get("finished_at")}
            record = measured.pop(int(row.get("run_id") or -1), None)
            rows.append(_apply_measurement(item, record) if record else item)
        # T-245: a measurement record whose row is gone from runs (or whose
        # result.json was not readable) still calibrates memory.
        extra = [_apply_measurement({"size": record.get("mesh_size")}, record)
                 for record in measured.values()]
        # Memory calibrates over every run directory's measured peaks (one
        # pilot per mesh gives the base/slope fit); k and time stay per DB.
        memory_rows.extend(rows + extra)
        if found is not None or db_path not in k_dbs:
            continue
        calib = calibration_from_rows(rows)
        if calib:
            found = calib
            calib["source"] = str(db_path)
            sources = sorted(set(row["volume_source"] for row in rows
                                 if row.get("volume_source")))
            calib["volume_source"] = ", ".join(sources) or None
            calib["finished_at"] = max((row.get("finished_at") or "")
                                       for row in rows) or None
    if found is not None:
        found["memory"] = memory_calibration(memory_rows)
        found["memory_rows"] = [{key: row.get(key) for key in (
            "elements", "nodes", "order", "size", "peak_rss_bytes", "contact",
            "contact_type", "parts", "host", "killed", "measurement", "source")}
            for row in memory_rows if row.get("peak_rss_bytes")]
    return found


# ------------------------------------------------------------ memory (T-223)
def _order(order):
    return 2 if int(order or 1) >= 2 else 1


def contact_kind(spec):
    """'none', 'ties' or 'contact' of a study or job dict (T-245): 'ties'
    when every contact pair is explicitly a tie (bonded); any other pair
    (penalty/friction contact, or a pair without a type) is 'contact'."""
    if not has_contacts(spec):
        return "none"
    contacts = (spec or {}).get("contacts")
    pairs = contacts.get("pairs") if isinstance(contacts, dict) else contacts
    pairs = [item for item in (pairs or []) if not (
        isinstance(item, dict) and str(item.get("type") or "").lower() == "ignore")]
    if pairs and all(isinstance(item, dict) and str(item.get("type") or "").lower()
                     in ("tie", "bonded") for item in pairs):
        return "ties"
    return "contact"


def _kind(contact):
    """Contact type from a bool (legacy: True = 'contact'), a type name or a
    study/job dict."""
    if isinstance(contact, dict):
        return contact_kind(contact)
    if isinstance(contact, str):
        text = contact.strip().lower()
        if text in ("tie", "ties", "bonded"):
            return "ties"
        if text in ("", "none", "no", "false"):
            return "none"
        return "contact"
    return "contact" if contact else "none"


def memory_key(order, contact=False):
    """Key of one memory basis: "1", "1+contact", "2+ties", ... (T-231;
    T-245: contact types none / ties / contact)."""
    return "%d%s" % (_order(order), _KIND_SUFFIX[_kind(contact)])


def default_bytes_per_element(order, contact=False):
    table = (DEFAULT_BYTES_PER_ELEMENT_CONTACT if _kind(contact) != "none"
             else DEFAULT_BYTES_PER_ELEMENT)
    return float(table[_order(order)])


def memory_calibration(rows):
    """{memory_key(order, contact): {base_bytes, bytes_per_element, rows,
    max_elements, source, order, contact, ...}}.

    Rows are dicts with elements, order, contact and peak_rss_bytes (the whole
    worker process tree: FreeCADCmd worker plus gmsh/ccx). Each (order,
    contact) combination is its own basis (T-231). With two or more clearly
    different meshes a least-squares line gives base and slope; otherwise the
    default base is subtracted and the rest is per element. A row the
    watchdog killed is a lower bound and counts x DEFAULT_SAFETY_FACTOR.
    Returns {} when no row carries a measured peak.
    """
    groups = {}
    for row in rows or []:
        try:
            elements = float(row.get("elements") or 0)
            peak = float(row.get("peak_rss_bytes") or 0)
        except (TypeError, ValueError):
            continue
        if elements <= 0 or peak <= 0:
            continue
        killed = bool(row.get("killed"))
        if killed:
            peak *= DEFAULT_SAFETY_FACTOR
        order = _order(row.get("order"))
        contact = _kind(row.get("contact_type") or row.get("contact"))
        groups.setdefault((order, contact), []).append(
            (elements, peak, killed, row.get("host")))
    result = {}
    for (order, contact), points in groups.items():
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        base = slope = None
        method = "ratio"
        if len(points) >= 2 and max(xs) >= 1.5 * min(xs):
            mean_x = statistics.mean(xs)
            mean_y = statistics.mean(ys)
            sxx = sum((x - mean_x) ** 2 for x in xs)
            if sxx > 0:
                slope = sum((x - mean_x) * (y - mean_y)
                            for x, y in zip(xs, ys)) / sxx
                base = mean_y - slope * mean_x
                method = "fit"
            if slope is None or slope <= 0 or base < 0:
                base = slope = None
                method = "ratio"
        if slope is None:
            # One mesh: subtract the worker base. A small mesh can peak below
            # the default base (the worker alone dominates), so the base is
            # never more than 80% of the lowest measured peak.
            base = min(DEFAULT_BASE_BYTES, 0.8 * min(ys))
            ratios = [max(0.0, y - base) / x for x, y, _killed, _host in points]
            slope = statistics.median(ratios)
            if slope <= 0:
                slope = min(ys) / max(xs)
        result[memory_key(order, contact)] = dict({
            "base_bytes": float(base), "bytes_per_element": float(slope),
            "rows": len(points), "max_elements": max(xs),
            "max_peak_bytes": max(ys), "method": method,
            "order": order, "contact": contact != "none", "contact_type": contact,
            "killed_rows": sum(1 for point in points if point[2]),
            "hosts": sorted(set(str(point[3]) for point in points if point[3])),
            "source": "measured"}, **_extrapolation(xs, ys, float(base)))
    return result


def _distinct_meshes(xs):
    """Number of different meshes among element counts (within 10% = one)."""
    count, last = 0, None
    for value in sorted(xs):
        if last is None or value > last * DISTINCT_MESH_RATIO:
            count += 1
            last = value
    return count


def _extrapolation(xs, ys, base):
    """T-245 extrapolation of one basis beyond its largest measured mesh:
    {ref_elements, ref_peak_bytes, extrapolation_base_bytes, exponent,
    margin, meshes, rule}. The reference is the largest mesh (its highest
    peak); one mesh -> SINGLE_POINT_EXPONENT and SINGLE_POINT_MARGIN; two or
    more -> the least-squares exponent of (peak - base) over elements in
    log-log, never below MIN_FIT_EXPONENT, no margin."""
    top = max(xs)
    near = [y for x, y in zip(xs, ys) if x * DISTINCT_MESH_RATIO >= top]
    ref_peak = max(near)
    xbase = base if 0 <= base < ref_peak else min(DEFAULT_BASE_BYTES, 0.8 * min(ys))
    xbase = min(xbase, 0.8 * ref_peak)
    meshes = _distinct_meshes(xs)
    if meshes >= 2:
        logs = [(math.log(x), math.log(y - xbase)) for x, y in zip(xs, ys)
                if x > 0 and y - xbase > 0]
        exponent = None
        if len(set(item[0] for item in logs)) >= 2:
            mean_x = statistics.mean(item[0] for item in logs)
            mean_y = statistics.mean(item[1] for item in logs)
            sxx = sum((item[0] - mean_x) ** 2 for item in logs)
            if sxx > 0:
                exponent = sum((item[0] - mean_x) * (item[1] - mean_y)
                               for item in logs) / sxx
        if exponent is None:
            exponent, margin, rule = SINGLE_POINT_EXPONENT, SINGLE_POINT_MARGIN, "single"
        else:
            exponent = max(MIN_FIT_EXPONENT, float(exponent))
            if exponent < MIN_FIT_EXPONENT + 1e-6:
                exponent = MIN_FIT_EXPONENT
            margin, rule = 1.0, "fit"
    else:
        exponent, margin, rule = SINGLE_POINT_EXPONENT, SINGLE_POINT_MARGIN, "single"
    return {"ref_elements": float(top), "ref_peak_bytes": float(ref_peak),
            "extrapolation_base_bytes": float(xbase), "exponent": float(exponent),
            "margin": float(margin), "meshes": meshes, "rule": rule}


def _entry_extrapolation(entry):
    """_extrapolation() fields of an entry (entries built before T-245 have
    none: their single linear basis is the one measured mesh)."""
    if entry.get("exponent"):
        return entry
    top = float(entry.get("max_elements") or 0)
    base = float(entry.get("base_bytes") or 0)
    peak = base + top * float(entry.get("bytes_per_element") or 0)
    return dict(entry, ref_elements=top, ref_peak_bytes=peak,
                extrapolation_base_bytes=min(base, 0.8 * peak) if peak else base,
                exponent=SINGLE_POINT_EXPONENT, margin=SINGLE_POINT_MARGIN,
                meshes=1, rule="single")


def _extrapolated(entry, elements, exponent=None, margin=None):
    entry = _entry_extrapolation(entry)
    ref = float(entry["ref_elements"])
    xbase = float(entry["extrapolation_base_bytes"])
    variable = max(0.0, float(entry["ref_peak_bytes"]) - xbase)
    exponent = float(entry["exponent"] if exponent is None else exponent)
    margin = float(entry["margin"] if margin is None else margin)
    return (xbase + variable * (float(elements) / ref) ** exponent) * margin


def basis_label(calib_or_memory, order, contact=False):
    """'measured: 2 runs, order 2, ties' or 'default (no measurement yet)'
    (T-245: the plan names the basis it used). Accepts a calibration or its
    'memory' dict."""
    memory = calib_or_memory
    if isinstance(calib_or_memory, dict) and "memory" in calib_or_memory:
        memory = calib_or_memory.get("memory")
    entry = _memory_entry(memory, order, contact)
    if not entry:
        return DEFAULT_LABEL
    kind = _kind(entry.get("contact_type") or contact)
    rows = int(entry.get("rows") or 1)
    return "measured: %d run%s, order %d%s" % (
        rows, "" if rows == 1 else "s", _order(order),
        {"none": "", "ties": ", ties", "contact": ", contact"}[kind])


def memory_lower_bound(elements, order=1, mem_calib=None, contact=False):
    """Optimistic memory of one run from the measured basis (T-245): beyond
    the largest measured mesh the per-element part grows at least linearly,
    so base + part x elements ratio, no margin, is a lower bound. None
    without a measured basis."""
    entry = _memory_entry(mem_calib, order, contact)
    if not entry:
        return None
    elements = max(0.0, float(elements or 0))
    full = _entry_extrapolation(entry)
    if elements <= float(full["ref_elements"]):
        return int(round(float(entry["base_bytes"])
                         + elements * float(entry["bytes_per_element"])))
    return int(round(_extrapolated(entry, elements, exponent=1.0, margin=1.0)))


def _memory_entry(mem_calib, order, contact=False):
    if not mem_calib:
        return None
    return mem_calib.get(memory_key(order, contact))


def has_memory_basis(calib, order, contact=False):
    """True when a measured peak exists for this (order, contact)."""
    return _memory_entry((calib or {}).get("memory"), order, contact) is not None


def memory_label(calib, order, contact=False):
    """'measured' or 'default (no measurement yet)' (panel and advice)."""
    return MEASURED_LABEL if has_memory_basis(calib, order, contact) else DEFAULT_LABEL


def memory_per_run(elements, order=1, mem_calib=None, contact=False):
    """(bytes, basis) for one run (worker + solver) at `elements` tets."""
    order = _order(order)
    kind = _kind(contact)
    default_bpe = default_bytes_per_element(order, kind)
    entry = _memory_entry(mem_calib, order, kind)
    elements = max(0.0, float(elements or 0))
    if entry:
        base = float(entry["base_bytes"])
        bpe = float(entry["bytes_per_element"])
        value = base + elements * bpe
        full = _entry_extrapolation(entry)
        hosts = entry.get("hosts") or []
        basis = ("%s (peak RSS up to %s elements%s): %s + %.1f KB/element"
                 % (basis_label(mem_calib, order, kind),
                    "{:,}".format(int(entry["max_elements"])),
                    ", host %s" % ", ".join(hosts) if hosts else "",
                    format_bytes(base), bpe / 1024.0))
        if entry.get("killed_rows"):
            basis += (" (%d run(s) killed by the watchdog: lower bound x %g)"
                      % (entry["killed_rows"], DEFAULT_SAFETY_FACTOR))
        if elements > float(full["ref_elements"]) * (1.0 + 1e-9):
            value = max(value, _extrapolated(entry, elements))
            if full["rule"] == "fit":
                basis += ("; beyond the measured %s elements: power law fitted to %d "
                          "meshes, exponent %.2f"
                          % ("{:,}".format(int(full["ref_elements"])), full["meshes"],
                             full["exponent"]))
            else:
                basis += ("; beyond the measured %s elements: (elements ratio)^%g on "
                          "the per-element part + %.0f%% margin (one measured mesh)"
                          % ("{:,}".format(int(full["ref_elements"])),
                             full["exponent"], 100.0 * (full["margin"] - 1.0)))
    else:
        value = DEFAULT_BASE_BYTES + elements * default_bpe
        basis = MEMORY_DEFAULT_BASIS[order] % (default_bpe / 1024.0, _KIND_TEXT[kind])
    return int(round(value)), basis


PROC_MEMINFO = "/proc/meminfo"
MEMINFO_ENV = "OPTIFEM_MEMINFO"
TESTING_ENV = "OPTIFEM_TESTING"
_OVERRIDE_WARNED = set()


def meminfo_override(environ=None):
    """The OPTIFEM_MEMINFO path to use instead of /proc/meminfo, or None.

    T-224 (G-104): honoured only when OPTIFEM_TESTING=1 is also set (unit
    tests of the guard itself). Otherwise a leaked override is ignored with a
    warning, so it can never blind the memory guard in a real run.
    """
    environ = os.environ if environ is None else environ
    path = environ.get(MEMINFO_ENV)
    if not path or os.path.abspath(path) == PROC_MEMINFO:
        return None
    if environ.get(TESTING_ENV) == "1":
        return path
    if path not in _OVERRIDE_WARNED:
        _OVERRIDE_WARNED.add(path)
        print("optifem: warning: %s=%s ignored (only honoured with %s=1); "
              "reading %s" % (MEMINFO_ENV, path, TESTING_ENV, PROC_MEMINFO),
              file=sys.stderr, flush=True)
    return None


def _cgroup_memory():
    """The cgroup reading used to cap /proc/meminfo (G-120); tests patch it."""
    from OptiFEM.core import hardware
    return hardware.cgroup_memory()


def meminfo(path=None):
    """{total, available} bytes from /proc/meminfo (MemAvailable), or None.

    An explicit path (guard tests) wins; OPTIFEM_MEMINFO is honoured only
    under OPTIFEM_TESTING=1 (see meminfo_override).

    G-120: a reading of the real /proc/meminfo is capped by this process'
    cgroup (core.hardware.cap_meminfo): available = min(MemAvailable, limit -
    usage) over the process' cgroup and its ancestors, total = min(MemTotal,
    limit). So any run_study in a memory-limited cgroup (Docker without the
    offload entry point, Slurm, a systemd scope) is guarded by its own limit.
    Test fakes (an explicit path or the testing override) are not capped.
    """
    path = path or meminfo_override() or PROC_MEMINFO
    values = _read_meminfo(path)
    if values is None or os.path.abspath(str(path)) != "/proc/meminfo":
        return values
    try:
        cgroup = _cgroup_memory()
    except Exception:
        cgroup = None
    if not cgroup:
        return values
    from OptiFEM.core import hardware
    return hardware.cap_meminfo(values, cgroup)


meminfo.cgroup_capped = True


def _read_meminfo(path):
    try:
        text = Path(path).read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    values = {}
    for line in text.splitlines():
        for key, name in (("MemTotal:", "total"), ("MemAvailable:", "available")):
            if line.startswith(key):
                try:
                    values[name] = int(line.split()[1]) * 1024
                except (IndexError, ValueError):
                    pass
    if "available" not in values:
        return None
    values.setdefault("total", values["available"])
    return values


def reserve_bytes(total=None):
    """Safety reserve kept free: max(2 GB, 15% of RAM)."""
    return int(max(RESERVE_MIN_BYTES, RESERVE_FRACTION * float(total or 0)))


def memory_budget(info):
    """{total, available, reserve, budget} with budget = available - reserve."""
    if not info or info.get("available") is None:
        return None
    total = info.get("total") or info["available"]
    reserve = reserve_bytes(total)
    return {"total": int(total), "available": int(info["available"]),
            "reserve": reserve,
            "budget": int(max(0, int(info["available"]) - reserve))}


def elements_at(size, calib, volume_mm3=None):
    """k*V/size^3 from a calibration, or None without one."""
    if not calib or not size or float(size) <= 0 or not calib.get("k"):
        return None
    volume = float(volume_mm3 or calib.get("volume_mm3") or 0)
    if volume <= 0:
        return None
    return float(calib["k"]) * volume / float(size) ** 3


def study_volume(study):
    """Sum of the declared study parts[].volume_mm3, or None."""
    total = 0.0
    for part in (study or {}).get("parts") or []:
        value = part.get("volume_mm3") if isinstance(part, dict) else None
        if isinstance(value, (int, float)) and value > 0:
            total += float(value)
    return total if total > 0 else None


# ------------------------------------------------ design volumes (T-232)
def _value_text(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    return "%.4g" % float(value)


def design_label(values, names=None):
    """'Bamboo_OD=80.3, Bamboo_Wall_Thickness=11.3' for the sampled names
    (every non-None value when no names are given)."""
    if not isinstance(values, dict) or not values:
        return "base design"
    keys = list(names) if names else [key for key in sorted(values)
                                       if values[key] is not None]
    parts = ["%s=%s" % (key, _value_text(values[key])) for key in keys
             if key in values and values[key] is not None]
    return ", ".join(parts) or "base design"


def sampled_variables(study):
    """Active, non-fixed, non-derived parameters of the study's space."""
    from OptiFEM.core import parameters as parameters_mod
    space = parameters_mod.build_space(study or {})
    return space, [variable for variable in space.variables
                   if not variable.get("fixed") and variable.get("type") != "derived"]


def _ends(variable):
    """(low, high) values of one sampled parameter's range."""
    from OptiFEM.core import parameters as parameters_mod
    if variable.get("type") == "continuous":
        return float(variable["min"]), float(variable["max"])
    options = parameters_mod._discrete_values(variable)
    if not options:
        value = variable.get("value")
        return value, value
    return options[0], options[-1]


def _nominal(variable):
    low, high = _ends(variable)
    value = variable.get("value")
    if value is not None:
        return value
    if isinstance(low, (int, float)) and isinstance(high, (int, float)) \
            and variable.get("type") == "continuous":
        return 0.5 * (float(low) + float(high))
    return low


def _point(space, chosen):
    """A full value mapping: fixed/derived at their value, `chosen` for the
    sampled ones, the nominal value for any other sampled parameter."""
    values = {}
    for variable in space.variables:
        name = variable["name"]
        if variable.get("fixed") or variable.get("type") == "derived":
            values[name] = variable.get("value")
        elif name in chosen:
            values[name] = chosen[name]
        else:
            values[name] = _nominal(variable)
    return values


def bound_volumes(study, evaluate, limit=VOLUME_CORNER_LIMIT):
    """Volumes at the parameter-range corners: {"points": [{values, volume_mm3}],
    "method": text, "names": [...]}, or None when nothing is sampled.

    `evaluate(list of value dicts)` returns one volume (or None) per dict, or
    None when the CAD cannot be evaluated at all. With d <= `limit` sampled
    parameters every one of the 2^d corners is evaluated. Beyond it a
    documented monotone approximation: from the nominal design each
    parameter is moved to its low and its high end alone (2d recomputes),
    the end with the larger volume is kept per parameter, and that combined
    corner is evaluated too; the largest of all evaluated points is used.
    """
    import itertools
    space, active = sampled_variables(study)
    if not active:
        return None
    names = [variable["name"] for variable in active]
    ends = [_ends(variable) for variable in active]
    if len(active) <= int(limit):
        points = [_point(space, dict(zip(names, combo)))
                  for combo in itertools.product(*ends)]
        volumes = evaluate(points)
        if volumes is None:
            return {"points": [], "method": "CAD not evaluated", "names": names,
                    "evaluated": False}
        method = "all %d corners of the parameter ranges" % len(points)
        return {"points": [{"values": point, "volume_mm3": volume}
                           for point, volume in zip(points, volumes)],
                "method": method, "names": names, "evaluated": True}
    axis = []
    for name, (low, high) in zip(names, ends):
        axis.append(_point(space, {name: low}))
        axis.append(_point(space, {name: high}))
    volumes = evaluate(axis)
    if volumes is None:
        return {"points": [], "method": "CAD not evaluated", "names": names,
                "evaluated": False}
    chosen = {}
    for index, (name, (low, high)) in enumerate(zip(names, ends)):
        v_low, v_high = volumes[2 * index], volumes[2 * index + 1]
        chosen[name] = low if (v_low or 0.0) > (v_high or 0.0) else high
    corner = _point(space, chosen)
    corner_volume = (evaluate([corner]) or [None])[0]
    points = [{"values": point, "volume_mm3": volume}
              for point, volume in zip(axis, volumes)]
    points.append({"values": corner, "volume_mm3": corner_volume})
    return {"points": points, "names": names, "evaluated": True,
            "method": ("monotone approximation over %d parameters (each end "
                       "alone, then the corner of the larger ends)" % len(names))}


def volume_basis(base_volume, samples=None, source="planned samples", method=None,
                 names=None, fallback_factor=VOLUME_FALLBACK_FACTOR, evaluated=True):
    """Which volume the memory guard uses: the LARGEST design (T-232, G-113).

    `samples` are dicts {values, volume_mm3, hash?}: the planned samples, or
    the parameter-range points of bound_volumes(). Returns {volume_mm3,
    base_volume_mm3, ratio, source, text, short, largest, samples,
    evaluated, per_sample} or None when no volume is known at all.

    A sample whose CAD could not be evaluated counts as the base volume x
    `fallback_factor`; with no evaluated sample at all the whole basis is
    that fallback, and the text says so.
    """
    samples = list(samples or [])
    base = float(base_volume) if base_volume else None
    good = [item for item in samples if item.get("volume_mm3")]
    missing = len(samples) - len(good)
    per_sample = {str(item["hash"]): float(item["volume_mm3"])
                  for item in good if item.get("hash")}
    result = {"base_volume_mm3": base, "samples": len(samples),
              "evaluated": len(good), "per_sample": per_sample,
              "method": method, "fallback_factor": float(fallback_factor)}
    if good and evaluated:
        largest = max(good, key=lambda item: float(item["volume_mm3"]))
        volume = float(largest["volume_mm3"])
        label = design_label(largest.get("values"), names)
        what = ("largest planned design" if source == "planned samples"
                else "largest design in the parameter ranges")
        ratio = volume / base if base else None
        ratio_text = ("%.2f x base" % ratio) if ratio else "base unknown"
        text = "%s %s: V = %s (%.0f mm3)" % (what, label, ratio_text, volume)
        if method:
            text += "; %s" % method
        short = "%s, V = %s" % (what, ratio_text)
        if missing and base:
            fallback = base * float(fallback_factor)
            if fallback > volume:
                volume = fallback
                ratio = float(fallback_factor)
                short = ("%d of %d designs not evaluated: V = %g x base"
                         % (missing, len(samples), fallback_factor))
            text += ("; %d of %d designs could not be evaluated (counted as %g x "
                     "base)" % (missing, len(samples), fallback_factor))
        result.update({"volume_mm3": volume, "ratio": ratio, "source": source,
                       "text": text, "short": short,
                       "largest": {"values": largest.get("values"),
                                   "hash": largest.get("hash"),
                                   "label": label,
                                   "volume_mm3": float(largest["volume_mm3"])}})
        return result
    if base:
        volume = base * float(fallback_factor)
        text = ("CAD of the %s not evaluated: V = %g x base volume (%.0f mm3, "
                "safety factor for larger sampled designs)"
                % (source if samples or source != "planned samples" else "designs",
                   fallback_factor, volume))
        result.update({"volume_mm3": volume, "ratio": float(fallback_factor),
                       "source": "fallback", "text": text,
                       "short": "CAD not evaluated, V = %g x base" % fallback_factor,
                       "largest": None})
        return result
    return None


def largest_basis(*bases):
    """The basis with the largest volume of several (e.g. the planned DOE
    and the parameter bounds); its text names the others it covers."""
    found = [item for item in bases if item and item.get("volume_mm3")]
    if not found:
        return None
    winner = max(found, key=lambda item: float(item["volume_mm3"]))
    best = dict(winner)
    if len(found) > 1:
        best["covers"] = [item.get("source") for item in found if item is not winner]
        best["text"] = "%s (max of %s)" % (
            best["text"], " and ".join(sorted(set(str(item.get("source"))
                                                  for item in found))))
    return best


def estimate_elements(size, calib=None, volume_mm3=None):
    """(elements, basis) ~ k*V/size^3, never blind (T-231).

    k comes from a calibration of the study (any order: the tetrahedron
    count does not depend on the order), else DEFAULT_K. V is the given
    volume, else the calibration's. (None, reason) without a volume."""
    try:
        size = float(size or 0)
    except (TypeError, ValueError):
        size = 0.0
    if size <= 0:
        return None, "no mesh size"
    k = float((calib or {}).get("k") or 0)
    k_text = ("k=%.4g from %d run(s)" % (k, (calib or {}).get("rows", 1))
              if k > 0 else "default k=%g (no run yet)" % DEFAULT_K)
    if k <= 0:
        k = DEFAULT_K
    volume = float(volume_mm3 or (calib or {}).get("volume_mm3") or 0)
    if volume <= 0:
        return None, "no geometry volume"
    return k * volume / size ** 3, "%s x V=%.6g mm3 / size^3" % (k_text, volume)


def verify_size_for(size):
    return max(mesh_settings.VERIFY_MIN_SIZE_MM,
               round(float(size) / mesh_settings.VERIFY_DIVISOR, 3))


def fit_size(budget, order, calib, volume_mm3=None, include_verify=False,
             start=None, verify_ratio=None, contact=False):
    """Smallest 0.5 mm step whose run (and verify run) fits `budget` bytes."""
    if budget is None:
        return None
    size = max(MIN_SIZE_MM, float(start or MIN_SIZE_MM))
    size = math.ceil(size / STEP_MM - 1e-9) * STEP_MM
    mem_calib = (calib or {}).get("memory")
    while size <= MAX_SIZE_MM + 1e-9:
        elements = estimate_elements(size, calib, volume_mm3)[0]
        if elements is None:
            return None
        need = memory_per_run(elements, order, mem_calib, contact)[0]
        if include_verify:
            # T-250: the verify run is at the study order. It no longer
            # blocks a launch (it is limited or skipped, verify_fit()), so
            # only the hint asks for it.
            vsize = (size / verify_ratio) if verify_ratio else verify_size_for(size)
            velements = estimate_elements(vsize, calib, volume_mm3)[0]
            need = max(need, memory_per_run(velements, order, mem_calib, contact)[0])
        if need <= budget:
            return round(size, 6)
        size += STEP_MM
    return None


def verify_fit(size, order, calib, budget_bytes, volume_mm3=None, contact=False,
               verify_size=None, candidates=None, volume_info=None):
    """T-250 (G-128): the finest verify size that fits `budget_bytes`.

    Tries mesh_settings.verify_candidates() (size/1.5 first, then 0.5 mm
    steps up to the study size) at the study order with the measured basis
    first (memory_per_run, T-245). Returns {size, order, elements,
    per_run_bytes, limited, skipped, note, tried}: limited when a coarser
    size than the first candidate was chosen (note 'verify mesh limited by
    memory: X mm'); skipped (size None) when not even the study size fits."""
    order = _order(order)
    if volume_info and volume_info.get("volume_mm3"):
        volume_mm3 = float(volume_info["volume_mm3"])
    mem_calib = (calib or {}).get("memory")
    fine = float(verify_size) if verify_size else verify_size_for(size)
    sizes = list(candidates) if candidates else mesh_settings.verify_candidates(
        fine=fine, base_size=float(size))
    tried = []
    for index, vsize in enumerate(sizes):
        elements = estimate_elements(vsize, calib, volume_mm3)[0]
        if elements is None:
            break
        need = memory_per_run(elements, order, mem_calib, contact)[0]
        tried.append({"size": vsize, "per_run_bytes": int(need),
                      "fits": budget_bytes is None or need <= budget_bytes})
        if budget_bytes is None or need <= budget_bytes:
            limited = index > 0
            return {"size": vsize, "order": order,
                    "elements": int(round(elements)), "per_run_bytes": need,
                    "limited": limited, "skipped": False, "tried": tried,
                    "note": (mesh_settings.verify_limited_text(vsize)
                             if limited else "")}
    return {"size": None, "order": order, "elements": None, "per_run_bytes": None,
            "limited": False, "skipped": True, "tried": tried,
            "note": mesh_settings.verify_skipped_text(
                {"size": float(size), "order": order})}


NO_VOLUME_TEXT = ("no memory basis and no geometry volume (the element count "
                  "cannot be estimated)")
PROBE_TEXT = ("the first sample runs alone as a probe; its measured peak "
              "then sets the workers")


def _combo_text(order, contact):
    return "order %d%s" % (order, _KIND_TEXT[_kind(contact)])


def memory_plan(size, order, workers, calib=None, volume_mm3=None, info=None,
                include_verify=False, verify_size=None, verify_workers=None,
                contact=False, volume_info=None):
    """Launch guard: projected peak vs MemAvailable - reserve.

    Returns {available, ok, refuse, reduced, workers, workers_requested,
    per_run_bytes, total_bytes, budget..., message, fit_size_mm,
    memory_source, no_basis, probe}.

    T-231 (G-112): a run is never admitted without a basis. Without a
    measured peak for this (order, contact) the conservative defaults and
    the estimated elements go through the same budget logic (reduce or
    refuse) and `probe` is set: the first sample runs alone. When not even
    the elements can be estimated (no volume), or /proc/meminfo is missing
    while nothing is measured, at most 1 worker is admitted.

    T-232 (G-113): `volume_info` (volume_basis()) is the largest design the
    stage can run; its volume replaces `volume_mm3` and every message and
    basis says which volume was used.
    """
    order = _order(order)
    if volume_info and volume_info.get("volume_mm3"):
        volume_mm3 = float(volume_info["volume_mm3"])
    contact = _kind(contact)
    requested = max(1, int(workers or 1))
    mem_calib = (calib or {}).get("memory")
    measured = _memory_entry(mem_calib, order, contact) is not None
    plan = {"available": False, "ok": True, "refuse": False, "reduced": False,
            "size": float(size) if size else None, "order": order,
            "contact": contact != "none", "contact_type": contact,
            "basis_label": basis_label(mem_calib, order, contact),
            "workers_requested": requested, "workers": requested,
            "include_verify": bool(include_verify), "message": "",
            "memory_source": "measured" if measured else "default",
            "memory_label": MEASURED_LABEL if measured else DEFAULT_LABEL,
            "no_basis": not measured, "probe": not measured}
    volume_text = ""
    if volume_info:
        plan["volume_basis"] = volume_info.get("text")
        plan["volume_source"] = volume_info.get("source")
        plan["volume_mm3"] = volume_info.get("volume_mm3")
        plan["base_volume_mm3"] = volume_info.get("base_volume_mm3")
        plan["volume_ratio"] = volume_info.get("ratio")
        plan["largest"] = volume_info.get("largest")
        if volume_info.get("short"):
            volume_text = "; " + volume_info["short"]
    elements, elements_basis = estimate_elements(size, calib, volume_mm3)
    if volume_info and volume_info.get("text") and elements is not None:
        elements_basis += " (%s)" % volume_info["text"]
    if info is None:
        info = meminfo()
    budget = memory_budget(info)

    def one_worker(reason):
        plan.update({"workers": 1, "reduced": requested > 1, "probe": True})
        plan["message"] = ("%s for %s: admitting 1 worker at a time (%d requested); %s"
                           % (reason, _combo_text(order, contact), requested,
                              PROBE_TEXT))
        return plan

    if elements is None:
        plan["basis"] = "%s; %s" % (NO_VOLUME_TEXT, elements_basis)
        plan["elements_basis"] = elements_basis
        return one_worker(NO_VOLUME_TEXT)
    per_run, basis = memory_per_run(elements, order, mem_calib, contact)
    plan.update({"elements": int(round(elements)), "elements_basis": elements_basis,
                 "per_run_bytes": per_run,
                 "basis": basis, "total_bytes": per_run * requested,
                 "lower_bound_bytes": memory_lower_bound(elements, order, mem_calib,
                                                         contact)})
    if volume_info and volume_info.get("text"):
        plan["basis"] += "; volume: %s" % volume_info["text"]
    if include_verify:
        # T-250 (G-128): the verify run is at the study order.
        vsize = float(verify_size) if verify_size else verify_size_for(size)
        velements = estimate_elements(vsize, calib, volume_mm3)[0]
        vper, vbasis = memory_per_run(velements, order, mem_calib, contact)
        vmeasured = measured
        plan.update({"verify_size": vsize, "verify_order": order,
                     "verify_requested_size": vsize,
                     "verify_elements": int(round(velements)),
                     "verify_per_run_bytes": vper, "verify_basis": vbasis,
                     "verify_memory_source": "measured" if vmeasured else "default",
                     "verify_probe": not vmeasured})
    if budget is None:
        plan["basis"] += "; /proc/meminfo unavailable: no budget check"
        if not measured:
            return one_worker("no measured memory basis and no /proc/meminfo")
        return plan
    plan["available"] = True
    plan.update({"mem_total_bytes": budget["total"],
                 "mem_available_bytes": budget["available"],
                 "reserve_bytes": budget["reserve"], "budget_bytes": budget["budget"]})
    fit = int(budget["budget"] // per_run) if per_run > 0 else requested
    # T-250: the verify mesh never blocks a launch (it is limited to what
    # fits, or skipped), so the hint is the DOE size that fits.
    hint = fit_size(budget["budget"], order, calib, volume_mm3,
                    include_verify=False, start=size, contact=contact)
    plan["fit_size_mm"] = hint
    try_text = ("try >= %g mm" % hint) if hint else "no mesh up to %g mm fits" % MAX_SIZE_MM
    source_text = "" if measured else (" (%s, %s)" % (DEFAULT_LABEL,
                                                       _combo_text(order, contact)))
    if fit < 1:
        plan.update({"ok": False, "refuse": True, "workers": 0, "probe": False})
        plan["message"] = ("mesh %g mm needs ~%s per run%s%s; %s available after "
                           "reserve; %s"
                           % (float(size), format_bytes(per_run), source_text,
                              volume_text, format_bytes(budget["budget"]), try_text))
        return plan
    if fit < requested:
        plan.update({"workers": fit, "total_bytes": per_run * fit})
    verify_note = ""
    if include_verify:
        vfit = int(budget["budget"] // plan["verify_per_run_bytes"])
        if vfit < 1:
            # T-250 (G-128): not a refusal. The finest verify size between
            # size/1.5 and the study size that fits is used, or the verify
            # is skipped when not even the study size fits.
            chosen = verify_fit(float(size), order, calib, budget["budget"],
                                volume_mm3=volume_mm3, contact=contact,
                                verify_size=plan["verify_size"])
            plan.update({"verify_limited": chosen["limited"],
                         "verify_skipped": chosen["skipped"],
                         "verify_note": chosen["note"]})
            if chosen["size"] is not None:
                plan.update({"verify_size": chosen["size"],
                             "verify_elements": chosen["elements"],
                             "verify_per_run_bytes": chosen["per_run_bytes"]})
                vfit = int(budget["budget"] // chosen["per_run_bytes"])
            else:
                vfit = 0
            verify_note = "; " + chosen["note"]
        plan["verify_workers"] = max(0, min(int(verify_workers or requested), vfit))
    if fit < requested:
        plan.update({"reduced": True, "workers": fit, "total_bytes": per_run * fit})
        plan["message"] = ("workers reduced %d -> %d: mesh %g mm needs ~%s per run%s, "
                           "%s for %d; %s available after reserve"
                           % (requested, fit, float(size), format_bytes(per_run),
                              source_text,
                              format_bytes(per_run * requested), requested,
                              format_bytes(budget["budget"])))
    else:
        plan["message"] = ("memory ok: ~%s per run%s x %d = %s of %s available "
                           "after reserve"
                           % (format_bytes(per_run), source_text, requested,
                              format_bytes(per_run * requested),
                              format_bytes(budget["budget"])))
    if volume_text:
        plan["message"] += "; sized for the " + volume_text[2:]
    if verify_note:
        plan["message"] += verify_note
    if include_verify and 0 < plan["verify_workers"] < requested:
        plan["message"] += ("; verify runs %d at a time (~%s each)"
                            % (plan["verify_workers"],
                               format_bytes(plan["verify_per_run_bytes"])))
    if plan["probe"]:
        plan["message"] += "; no measured basis for %s: %s" % (
            _combo_text(order, contact), PROBE_TEXT)
    return plan


def launch_plan(study, workers, workdir=None, include_verify=False, size=None,
                order=None, info=None, calib=None, volume_mm3=None,
                volume_info=None):
    """memory_plan() for a study's effective mesh and its run directory.

    `volume_mm3` (the model's solids) is used when no calibration carries a
    volume; the study's declared part volumes are the last resort.
    T-232: `volume_info` (volume_basis(), the largest planned design) wins
    over all of them."""
    effective = mesh_settings.effective_mesh(study)
    size = float(size if size is not None else effective["size"])
    order = int(order if order is not None else effective["order"])
    if calib is None and workdir:
        try:
            calib = calibration(workdir, study)
        except Exception:
            calib = None
    verify = None
    if include_verify:
        candidate = dict(study or {})
        candidate["mesh"] = {"size": size, "order": order}
        verify = mesh_settings.verify_mesh(candidate, use_override=False)["size"]
    volume = ((calib or {}).get("volume_mm3") or volume_mm3
              or study_volume(study))
    return memory_plan(size, order, workers, calib=calib, info=info,
                       volume_mm3=volume,
                       include_verify=include_verify, verify_size=verify,
                       contact=contact_kind(study), volume_info=volume_info)


# ------------------------------------------------------------ estimates
def _order_factor(calib_order, order):
    if calib_order == 1 and order == 2:
        return ORDER_FACTOR
    if calib_order == 2 and order == 1:
        return 1.0 / ORDER_FACTOR
    return 1.0


def estimate(size, order, calib, samples=1, workers=1, volume_mm3=None,
             contact=False):
    """Elements, memory, time per run and campaign time; each with a basis.

    Returns {"available": False, "text": NO_BASIS} when the elements cannot
    be estimated (no calibration and no volume). With a volume but no
    calibration (T-231) the elements use DEFAULT_K, the memory its default
    and the times are None (no timed run yet).
    """
    order = _order(order)
    elements, elements_basis = estimate_elements(size, calib, volume_mm3)
    if elements is None:
        return {"available": False, "label": "estimate", "text": NO_BASIS}
    size = float(size)
    timed = bool(calib and calib.get("k") and calib.get("wall_time_s"))
    volume = float(volume_mm3 or calib["volume_mm3"])
    mem_calib = (calib or {}).get("memory")
    memory, memory_basis = memory_per_run(elements, order, mem_calib, contact)
    verify_size = verify_size_for(size)
    verify_elements = estimate_elements(verify_size, calib, volume_mm3)[0]
    verify_memory, _verify_basis = memory_per_run(verify_elements, order, mem_calib,
                                                  contact)
    samples = max(1, int(samples or 1))
    workers = max(1, int(workers or 1))
    factor = 1.0
    per_run = campaign = None
    if timed:
        factor = _order_factor(int(calib.get("order") or 1), order)
        ratio = elements / float(calib["elements"]) if calib.get("elements") else 0.0
        per_run = float(calib["wall_time_s"]) * ratio * factor
        campaign = samples * per_run / workers
        basis = ("k=%.4g from %d run(s) at %g mm order %d (%s); V=%.6g mm3; "
                 "last wall %.3g s at %.0f elements"
                 % (calib["k"], calib.get("rows", 1), calib["size"], calib["order"],
                    calib.get("source", "calibration"), volume,
                    calib["wall_time_s"], calib["elements"]))
    else:
        basis = "%s; no timed run yet (run a pilot for the time)" % elements_basis
    measured = _memory_entry(mem_calib, order, contact) is not None
    return {
        "available": True,
        "label": "estimate",
        "size": size, "order": order, "contact": _kind(contact) != "none",
        "contact_type": _kind(contact),
        "basis_label": basis_label(mem_calib, order, contact),
        "elements": int(round(elements)),
        "elements_basis": "k*V/size^3; tetrahedron count does not change with "
                          "order",
        "order_factor": factor,
        "order_factor_basis": ("order %d vs calibration order %d: ~%gx nodes/DOF "
                               "from mid-side nodes, applied to time"
                               % (order, calib["order"], ORDER_FACTOR)
                               if factor != 1.0 else "same order as calibration"),
        "memory_bytes": int(round(memory)),
        "memory_basis": memory_basis,
        "memory_source": "measured" if measured else "default",
        "memory_label": MEASURED_LABEL if measured else DEFAULT_LABEL,
        "memory_total_bytes": int(round(memory)) * max(1, int(workers or 1)),
        "verify_size": verify_size,
        "verify_elements": int(round(verify_elements)),
        "verify_memory_bytes": int(verify_memory),
        "verify_memory_basis": ("verify mesh size/1.5 = %g mm: ~%.1fx the elements, "
                                "order %d" % (verify_size, verify_elements / elements
                                              if elements else 0.0, order)),
        "time_per_run_s": per_run,
        "time_basis": ("last wall x elements_new/elements_old x order factor"
                       if timed else "no timed run yet"),
        "campaign_s": campaign,
        "campaign_basis": "%d samples x per-run / %d workers" % (samples, workers),
        "samples": samples, "workers": workers,
        "basis": basis,
    }


def verify_scale(size, verify_size, order=1, verify_order=1):
    """Per-sample time of a verify run relative to a DOE run (T-226): the
    elements ratio (size/verify_size)^3 times the order factor."""
    try:
        size, verify_size = float(size), float(verify_size)
    except (TypeError, ValueError):
        return 1.0
    if size <= 0 or verify_size <= 0:
        return 1.0
    return (size / verify_size) ** 3 * _order_factor(int(order or 1),
                                                     int(verify_order or 1))


def run_time_estimate(study, workdir=None, size=None, order=None, calib=None):
    """Per-run time estimate for this mesh (reuses estimate()), from the
    calibration of workdir or its parent; None without a basis (T-226)."""
    effective = mesh_settings.effective_mesh(study)
    size = float(size if size is not None else effective["size"])
    order = int(order if order is not None else effective["order"])
    if calib is None and workdir:
        for candidate in (Path(workdir), Path(workdir).parent):
            try:
                calib = calibration(candidate, study)
            except Exception:
                calib = None
            if calib:
                break
    if not calib:
        return None
    try:
        est = estimate(size, order, calib)
    except Exception:
        return None
    if not est.get("available") or not est.get("time_per_run_s"):
        return None
    return {"time_per_run_s": float(est["time_per_run_s"]),
            "source": "mesh estimate (%s)" % (calib.get("source") or "calibration"),
            "size": size, "order": order}


def accuracy_band(size, feature, order=1):
    """Heuristic relative stress error band C*(size/feature)^p (capped 100%)."""
    order = 2 if int(order or 1) >= 2 else 1
    band = {"label": "heuristic", "order": order, "C": BAND_C[order],
            "p": BAND_P[order], "assumption": BAND_ASSUMPTION,
            "singularity": SINGULARITY_TEXT, "feature_mm": feature}
    if not size or not feature or float(feature) <= 0:
        band["fraction"] = None
        band["text"] = ("accuracy band: n/a (no feature size known) — heuristic; "
                        + SINGULARITY_TEXT)
        return band
    value = BAND_C[order] * (float(size) / float(feature)) ** BAND_P[order]
    value = min(1.0, value)
    band["fraction"] = value
    band["text"] = ("accuracy band ~±%.0f%% stress (heuristic, %g mm vs %g mm "
                    "feature, order %d); %s"
                    % (value * 100.0, float(size), float(feature), order,
                       SINGULARITY_TEXT))
    return band


def feature_mm(study, bbox=None):
    """(feature size, basis) for the accuracy band.

    The min wall pair rule first; then the smallest 'wall'/'thick' parameter
    minimum; then the smallest part bounding-box extent.
    """
    wall = mesh_settings.min_wall_mm(study)
    if wall:
        return wall, "min wall from the outer/inner parameter pair"
    values = []
    for parameter in (study or {}).get("parameters") or []:
        if not isinstance(parameter, dict) or parameter.get("active", True) is False:
            continue
        low = str(parameter.get("id", "")).lower()
        if "wall" in low or "thick" in low:
            try:
                values.append((float(parameter["min"]), parameter.get("id")))
            except (KeyError, TypeError, ValueError):
                continue
    values = [item for item in values if item[0] > 0]
    if values:
        value, name = min(values)
        return value, "minimum of parameter %s" % name
    if bbox and bbox.get("min_extent_mm"):
        return bbox["min_extent_mm"], "smallest part bounding-box extent"
    return None, "unknown"


# ------------------------------------------------------------- warnings
def free_ram_bytes(meminfo_path=None):
    """MemAvailable (never MemFree) in bytes, or None where unavailable."""
    info = meminfo(meminfo_path)
    return info["available"] if info else None


def warnings(size, order, estimate_new=None, estimate_current=None,
             min_wall=None, free_ram=None, workers=1, total_ram=None):
    """[{key, level, text}] with the existing preflight levels (warn)."""
    rows = []

    def add(key, text, level="warn"):
        rows.append({"key": key, "level": level, "text": text})

    order = 2 if int(order or 1) >= 2 else 1
    if size is not None:
        if float(size) < MIN_SIZE_MM:
            add("size-small", "Mesh size %g mm is below %g mm: very large meshes"
                % (float(size), MIN_SIZE_MM))
        if float(size) > MAX_SIZE_MM:
            add("size-large", "Mesh size %g mm is above %g mm: results are not "
                "meaningful" % (float(size), MAX_SIZE_MM))
        if min_wall and float(size) >= float(min_wall) / 2.0:
            add("mesh-wall", "Mesh size %.3g mm is coarse for a %.3g mm wall; use "
                "a mesh size below %.3g mm" % (float(size), min_wall, min_wall / 2.0))
    if estimate_new and estimate_new.get("available"):
        workers = max(1, int(workers or estimate_new.get("workers") or 1))
        projected = estimate_new["memory_bytes"] * workers
        if free_ram:
            reserve = reserve_bytes(total_ram)
            budget = max(0, free_ram - reserve)
            if projected > budget:
                add("memory", "Projected memory %s (%d worker(s) x %s) exceeds the "
                    "%s available after a %s reserve (MemAvailable %s; estimate)"
                    % (format_bytes(projected), workers,
                       format_bytes(estimate_new["memory_bytes"]),
                       format_bytes(budget), format_bytes(reserve),
                       format_bytes(free_ram)))
            verify_memory = estimate_new.get("verify_memory_bytes") or 0
            if verify_memory > budget:
                add("verify-memory", "The verify run alone (%g mm, ~%s elements) needs "
                    "~%s, more than the %s available after reserve (estimate); "
                    "the optimize uses the finest verify mesh that fits (down to "
                    "the study size) or skips the verify"
                    % (estimate_new.get("verify_size") or 0,
                       "{:,}".format(estimate_new.get("verify_elements") or 0),
                       format_bytes(verify_memory), format_bytes(budget)))
        if (estimate_new.get("campaign_s") or 0) > CAMPAIGN_WARN_S:
            add("campaign", "Projected campaign %s exceeds 30 min (estimate)"
                % format_duration(estimate_new["campaign_s"]))
        if (order == 2 and estimate_current and estimate_current.get("available")
                and (estimate_current.get("time_per_run_s") or 0) > 0
                and (estimate_new.get("time_per_run_s") or 0)
                > ORDER2_TIME_RATIO * estimate_current["time_per_run_s"]):
            add("order2-time", "Order 2 per-run time %s is more than 3x the current "
                "%s (estimate)" % (format_duration(estimate_new["time_per_run_s"]),
                                   format_duration(estimate_current["time_per_run_s"])))
    return rows


# ------------------------------------------------- element order (T-230)
# T-231 (G-111): order 2 runs with contacts (the C3D10 contact faces are
# S1..S4 in the CalculiX node order). What remains is its cost.
ORDER2_CONTACTS_TEXT = (
    "order 2 (C3D10) with contacts is available but memory-heavy: about "
    "%.0f KB/element by default against %.0f at order 1 (a 3 mm run of the "
    "bamboo joint needed ~9 GB); check the memory estimate above before "
    "launching" % (DEFAULT_BYTES_PER_ELEMENT_CONTACT[2] / 1024.0,
                   DEFAULT_BYTES_PER_ELEMENT_CONTACT[1] / 1024.0))


def result_orders(result):
    """(requested, actual, reason) of one result.json payload, or None."""
    if not isinstance(result, dict) or result.get("status") != "ok":
        return None
    mesh = result.get("mesh") or {}
    actual = mesh.get("mesh_order", result.get("mesh_order"))
    if actual in (None, ""):
        return None
    requested = (mesh.get("mesh_order_requested")
                 or result.get("mesh_order_requested"))
    reason = mesh.get("fallback_reason", result.get("fallback_reason")) or ""
    if not requested:
        # Results before T-230 record no requested order; a fallback reason
        # means order 2 was requested (only order 2 falls back).
        requested = 2 if reason else actual
    return int(requested), int(actual), str(reason)


def order_outcome(results):
    """Requested vs actual element order over result payloads.

    Returns {requested, actual, total, by_order, mismatched, reasons,
    warning, text}; warning is the operator line when any sample ran a
    different order than requested (T-230), '' otherwise. None when no
    result records an order."""
    rows = [item for item in (result_orders(result) for result in results or [])
            if item is not None]
    if not rows:
        return None
    requested = max(row[0] for row in rows)
    by_order = {}
    for row in rows:
        by_order[row[1]] = by_order.get(row[1], 0) + 1
    mismatched = [row for row in rows if row[1] != row[0]]
    reasons = sorted(set(row[2] for row in mismatched if row[2]))
    total = len(rows)
    actual = sorted(by_order)
    warning = ""
    if mismatched:
        lower = sorted(set(row[1] for row in mismatched))
        warning = ("order %d requested; %d of %d samples ran order %s: %s"
                   % (requested, len(mismatched), total,
                      "/".join(str(value) for value in lower),
                      "; ".join(reasons) or "no reason recorded"))
    if len(actual) == 1:
        text = "order %d (%d sample%s)" % (actual[0], total, "" if total == 1 else "s")
    else:
        text = "orders " + ", ".join("%d: %d" % (order, by_order[order])
                                     for order in actual)
    if warning:
        text += " - " + warning
    return {"requested": requested, "actual": actual, "total": total,
            "by_order": {str(key): value for key, value in sorted(by_order.items())},
            "mismatched": len(mismatched), "reasons": reasons,
            "warning": warning, "text": text}


def _workdir_results(workdir, depth=5):
    root = Path(workdir)
    if not root.is_dir():
        return []
    found = []
    for pattern in ("variants/*/run/result.json", "*/variants/*/run/result.json",
                    "*/*/variants/*/run/result.json", "verify/*/run/result.json",
                    "*/verify/*/run/result.json", "history/*/variants/*/run/result.json",
                    "history/*/*/variants/*/run/result.json"):
        for path in sorted(root.glob(pattern)):
            if len(path.relative_to(root).parts) <= depth + 2 and path not in found:
                found.append(path)
    return found


def order_history(workdir):
    """Order outcome of every earlier order-2 sample under the workdir
    (history included), for the Mesh panel hint. None without any."""
    if not workdir:
        return None
    results = []
    for path in _workdir_results(workdir):
        payload = _read_json(path)
        orders = result_orders(payload)
        if orders and orders[0] >= 2:
            results.append(payload)
    return order_outcome(results)


def has_contacts(study):
    spec = (study or {}).get("contacts")
    if isinstance(spec, dict):
        return bool(spec.get("pairs"))
    return bool(spec)


def order_warnings(study, order, history=None):
    """[{key, level, text}] for the selected order (T-230)."""
    rows = []
    if int(order or 1) >= 2 and has_contacts(study):
        rows.append({"key": "order2-contacts-memory", "level": "warn",
                     "text": ORDER2_CONTACTS_TEXT})
    if history and history.get("warning"):
        rows.append({"key": "order2-history", "level": "warn",
                     "text": "order 2 failed for this study before: %s"
                             % history["warning"]})
    return rows


# ----------------------------------------------------------- formatting
def format_bytes(value):
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return ("%.0f %s" if unit == "B" else "%.1f %s") % (value, unit)
        value /= 1024.0
    return "%.1f TB" % value


def format_duration(seconds):
    if seconds is None:
        return "n/a"
    seconds = float(seconds)
    if seconds < 60:
        return "%.1f s" % seconds
    if seconds < 3600:
        return "%.1f min" % (seconds / 60.0)
    return "%.1f h" % (seconds / 3600.0)


def timeout_hint(timeout_s, est):
    """T-225: warn when the per-sample timeout is shorter than the estimated
    time per run ('' when there is no estimate or it fits)."""
    try:
        per_run = float((est or {}).get("time_per_run_s") or 0.0)
        timeout_s = float(timeout_s or 0.0)
    except (TypeError, ValueError):
        return ""
    if per_run <= 0 or timeout_s <= 0 or timeout_s >= per_run:
        return ""
    return ("timeout %s is shorter than the estimated ~%s per run; samples will "
            "be killed (S002)" % (_minutes(timeout_s), _minutes(per_run)))


def _minutes(seconds):
    minutes = float(seconds) / 60.0
    if minutes >= 1.0:
        return "%.0f min" % round(minutes)
    return "%.0f s" % float(seconds)


def estimate_lines(est):
    """Short labelled lines for the panel."""
    if not est or not est.get("available"):
        return ["Estimate: %s" % NO_BASIS]
    timed = est.get("time_per_run_s") is not None
    label = est.get("memory_label") or (
        MEASURED_LABEL if str(est.get("memory_basis", "")).startswith("measured")
        else DEFAULT_LABEL)
    span = est.get("design_range")
    lines = ["Estimate%s: ~%s elements, ~%s per run, %s"
             % (" (largest design)" if span else "",
                "{:,}".format(est["elements"]), format_bytes(est["memory_bytes"]),
                ("~%s per run" % format_duration(est["time_per_run_s"])) if timed
                else "time n/a (no timed run yet)"),
             "Memory estimate [%s]: ~%s per run x %d workers = %s; verify run ~%s "
             "(%g mm, ~%s elements)"
             % (label, format_bytes(est["memory_bytes"]), est["workers"],
                format_bytes(est.get("memory_total_bytes")
                             or est["memory_bytes"] * est["workers"]),
                format_bytes(est.get("verify_memory_bytes")),
                est.get("verify_size") or 0,
                "{:,}".format(est.get("verify_elements") or 0)),
             "Memory basis: %s" % est.get("memory_basis", "")]
    if span:
        # T-232: the base design and the largest design the ranges allow.
        lines.insert(1, "Per run [%s]: ~%s (base, ~%s elements) … ~%s (largest "
                        "design, ~%s elements); %s"
                     % (label, format_bytes(span.get("base_memory_bytes")),
                        "{:,}".format(int(span.get("base_elements") or 0)),
                        format_bytes(span.get("largest_memory_bytes")),
                        "{:,}".format(int(span.get("largest_elements") or 0)),
                        span.get("text", "")))
    if timed:
        lines.append("Campaign estimate: ~%s (%d samples, %d workers)"
                     % (format_duration(est["campaign_s"]), est["samples"],
                        est["workers"]))
    basis = est["basis"]
    if est.get("order_factor", 1.0) != 1.0:
        basis += "; order factor %gx" % est["order_factor"]
    lines.append("Basis: " + basis)
    return lines


def _count_short(value):
    value = float(value or 0)
    if value >= 100000:
        return "%.0fk" % (value / 1000.0)
    if value >= 1000:
        return "%.1fk" % (value / 1000.0)
    return "%d" % round(value)


def estimate_short(est):
    """T-234: one compact line for the Run tab, e.g. '≈ 9.4k elements ·
    0.9 GB/run (largest design 2.1 GB) · ~2.0 min/run'. The base design
    comes first when the ranges give a largest design; the time is left
    out until a timed run exists. estimate_lines() keeps the full text."""
    dot = " %s " % chr(0x00B7)
    if not est or not est.get("available"):
        return "No estimate yet: %s" % NO_BASIS.split(chr(0x2014))[-1].strip()
    span = est.get("design_range")
    if span:
        parts = ["%s %s elements" % (chr(0x2248), _count_short(span.get("base_elements"))),
                 "%s/run (largest design %s)"
                 % (_gigabytes(span.get("base_memory_bytes")),
                    _gigabytes(span.get("largest_memory_bytes")))]
    else:
        parts = ["%s %s elements" % (chr(0x2248), _count_short(est.get("elements"))),
                 "%s/run" % _gigabytes(est.get("memory_bytes"))]
    if est.get("time_per_run_s") is not None:
        parts.append("~%s/run" % _minutes(est["time_per_run_s"]))
    return dot.join(parts)


def _gigabytes(value):
    """Memory in GB for the compact line (one unit throughout)."""
    gb = float(value or 0) / 1024.0 ** 3
    if gb < 0.05:
        return "<0.1 GB"
    return "%.1f GB" % gb


# ---------------------------------------------------------------- advice
def advice(study, size=None, order=None, workdir=None, bbox=None, samples=1,
           workers=1, free_ram=None, calib=None, effective=None, source=None,
           total_ram=None, history=None, volume_info=None):
    """Everything the panel and `--mesh-advice --json` show, in one dict.

    `effective`/`source` let the CLI pass the mesh it resolved (with its
    --mesh-size/--mesh-order override) explicitly.

    T-232: `volume_info` (volume_basis() of the parameter ranges) makes the
    estimate, the warnings, the recommendation and the worker plan use the
    largest design; the base design's estimate is kept beside it
    (estimate["design_range"], estimate_base).
    """
    current = (mesh_settings.normalise(effective) if effective
               else mesh_settings.effective_mesh(study))
    size = float(size) if size is not None else float(current["size"])
    order = 2 if int(order if order is not None else current["order"]) >= 2 else 1
    if calib is None and workdir:
        calib = calibration(workdir, study)
    min_wall = mesh_settings.min_wall_mm(study)
    diag = (bbox or {}).get("diag_mm")
    recommended = recommended_size(diag, order, min_wall=min_wall)
    contact = contact_kind(study)
    # T-231: without a calibration the model's own volume (bbox["volume_mm3"],
    # the solids' Shape.Volume) or the study's declared volumes still give an
    # element and memory estimate, labelled as the default.
    volume = ((calib or {}).get("volume_mm3") or (bbox or {}).get("volume_mm3")
              or study_volume(study))
    base_volume = volume
    if volume_info and volume_info.get("volume_mm3"):
        base_volume = volume_info.get("base_volume_mm3") or volume
        volume = float(volume_info["volume_mm3"])
    est = estimate(size, order, calib, samples, workers, volume, contact=contact)
    est_base = None
    if volume_info and volume_info.get("volume_mm3") and est.get("available"):
        est_base = estimate(size, order, calib, samples, workers, base_volume,
                            contact=contact)
        if est_base.get("available"):
            est["design_range"] = {
                "base_volume_mm3": base_volume,
                "largest_volume_mm3": volume,
                "base_elements": est_base["elements"],
                "base_memory_bytes": est_base["memory_bytes"],
                "largest_elements": est["elements"],
                "largest_memory_bytes": est["memory_bytes"],
                "source": volume_info.get("source"),
                "text": volume_info.get("text", "")}
    est_current = estimate(current["size"], current["order"], calib, samples,
                           workers, volume, contact=contact)
    feature, feature_basis = feature_mm(study, bbox)
    band = accuracy_band(size, feature, order)
    band["feature_basis"] = feature_basis
    info = meminfo() if free_ram is None else {"available": int(free_ram),
                                                "total": int(total_ram or 0) or None}
    if info and not info.get("total"):
        info["total"] = (meminfo() or {}).get("total") or info["available"]
    if free_ram is None:
        free_ram = (info or {}).get("available")
    total_ram = (info or {}).get("total")
    rows = warnings(size, order, est, est_current, min_wall=min_wall,
                    free_ram=free_ram, workers=workers, total_ram=total_ram)
    if history is None and workdir:
        history = order_history(workdir)
    rows.extend(order_warnings(study, order, history))
    budget = memory_budget(info)
    if recommended["size"] and budget and (calib or volume):
        # T-223: never recommend a mesh one worker cannot hold in RAM.
        # The optimize verify run (size/1.5) must fit too.
        cap = fit_size(budget["budget"], order, calib, volume, include_verify=True,
                       contact=contact)
        basis_rec = recommended["basis"]
        basis_rec["memory_budget_bytes"] = budget["budget"]
        if cap is None:
            basis_rec["memory_note"] = ("no mesh up to %g mm fits %s available after "
                                        "reserve" % (MAX_SIZE_MM,
                                                     format_bytes(budget["budget"])))
            basis_rec["text"] = basis_rec.get("text", "") + "; " + basis_rec["memory_note"]
        elif recommended["size"] < cap:
            basis_rec["memory_cap_mm"] = cap
            basis_rec["uncapped_mm"] = recommended["size"]
            basis_rec["text"] = (basis_rec.get("text", "")
                                 + ", raised to %g mm so one run (and its size/1.5 "
                                 "verify run) fits %s available RAM after reserve"
                                 % (cap, format_bytes(budget["budget"])))
            recommended["size"] = cap
    plan = memory_plan(size, order, workers, calib=calib, volume_mm3=volume,
                       info=info, include_verify=True,
                       verify_size=mesh_settings.verify_mesh(
                           dict(study or {}, mesh={"size": size, "order": order}),
                           use_override=False)["size"], contact=contact,
                       volume_info=volume_info)
    candidate = dict(study or {})
    candidate["mesh"] = {"size": size, "order": order}
    return {
        "effective": current,
        "source": source or mesh_settings.mesh_source(study),
        "selected": {"size": size, "order": order},
        "recommended": recommended["size"],
        "basis": recommended["basis"],
        "bbox": bbox,
        "calibration": calib,
        "estimate": est,
        "estimate_base": est_base,
        "volume_basis": volume_info,
        "estimate_current": est_current,
        "accuracy_band": band,
        "warnings": rows,
        "verify_mesh": mesh_settings.verify_mesh(candidate, use_override=False),
        "free_ram_bytes": free_ram,
        "total_ram_bytes": total_ram,
        "memory_plan": plan,
        "memory_label": plan.get("memory_label"),
        "order_history": history,
    }


# ------------------------------------------------- convergence plan (T-238)
CONVERGE_MIN_RATIO = 1.15
CONVERGE_RATIO_STEP = 0.01
RATIO_LIMITED_TEXT = "finest level limited by memory (ratio %.2f)"


def convergence_sizes(h0, ratio, levels=3):
    """[h0, h0/r, h0/r^2, ...] in mm (rounded to 1e-6)."""
    return [round(float(h0) / float(ratio) ** index, 6) for index in range(int(levels))]


def _level_decision(plan, probe_first):
    if plan.get("refuse"):
        return "refused"
    if plan.get("reduced"):
        text = "admitted, %d worker(s)" % int(plan.get("workers") or 1)
    else:
        text = "admitted"
    if probe_first or plan.get("probe"):
        text += ", probe first"
    return text


REPLAN_DEFAULT_TEXT = (
    "probe-and-re-plan: levels run coarse to fine; %s (%g mm) is the probe (the "
    "largest target alone first) and its measured peak replaces the default basis "
    "for order %d%s; before each finer level starts it is re-planned from the "
    "measurements just taken, and a level that does not fit then is refused with "
    "the measured numbers before it starts (never mid-solve); the guard and the "
    "reserve are unchanged")
REPLAN_MEASURED_TEXT = (
    "probe-and-re-plan: levels run coarse to fine; before each level starts it is "
    "re-planned from the measurements taken so far (%s), and a level that does not "
    "fit then is refused with the measured numbers before it starts (never "
    "mid-solve); the guard and the reserve are unchanged")


def _level_status(plan, index, next_index):
    """'admit', 'defer' or 'refuse' of one level (T-245).

    The next level to run is admitted or refused by the guard. A later level
    the guard refuses now is only deferred when the next measurement can
    still change the answer: the basis is the default, or the measured lower
    bound (per-element part growing linearly, no margin) still fits."""
    if not plan.get("refuse"):
        return "admit"
    if index <= next_index:
        return "refuse"
    if plan.get("memory_source") != "measured":
        return "defer"
    lower = plan.get("lower_bound_bytes")
    budget = plan.get("budget_bytes")
    if lower is not None and budget is not None and lower <= budget:
        return "defer"
    return "refuse"


def _status_decision(plan, status, index, next_index, finest, measured_label):
    if status == "admit":
        if index > next_index:
            # Only the next level probes; a later one runs on the measurement.
            text = _level_decision(dict(plan, probe=False), finest)
            text += "; re-checked before it starts"
            if plan.get("memory_source") != "measured":
                text = text.replace("admitted", "admitted now (default basis)", 1)
        else:
            text = _level_decision(plan, finest)
        return text
    budget = plan.get("budget_bytes")
    need = plan.get("per_run_bytes")
    if status == "defer":
        return ("deferred: re-planned after %s is measured (~%s on the %s basis > %s "
                "available)" % ("L%d" % (next_index + 1),
                                format_bytes(need), "default" if
                                plan.get("memory_source") != "measured" else
                                "measured", format_bytes(budget)))
    text = "refused: ~%s per run (%s) > %s available after reserve" % (
        format_bytes(need), plan.get("basis_label") or measured_label,
        format_bytes(budget))
    lower = plan.get("lower_bound_bytes")
    if lower is not None and plan.get("memory_source") == "measured":
        if budget is not None and lower > budget:
            text += "; even the lower bound ~%s does not fit" % format_bytes(lower)
        else:
            text += ("; the lower bound ~%s would fit, but the guard admits on the "
                     "conservative estimate only" % format_bytes(lower))
    if plan.get("fit_size_mm"):
        text += "; try >= %g mm" % float(plan["fit_size_mm"])
    return text


def convergence_levels(sizes, order, next_index=0, targets=2, workers=1, calib=None,
                       info=None, contact=False, volume_info=None, volume_mm3=None):
    """Guard decision of every level (T-245 probe-and-re-plan). Levels before
    `next_index` are done (measured); the next one is admitted or refused;
    later ones are admitted, deferred or refused (see _level_status)."""
    order = _order(order)
    targets = max(1, int(targets or 1))
    run_workers = min(max(1, int(workers or 1)), targets)
    measured_label = basis_label(calib, order, contact)
    out = []
    for index, size in enumerate(sizes):
        finest = index == len(sizes) - 1
        if index < next_index:
            out.append({"index": index + 1, "label": "L%d" % (index + 1),
                        "size": size, "order": order, "status": "done",
                        "decision": "solved (measured)"})
            continue
        plan = memory_plan(size, order, run_workers, calib=calib, volume_mm3=volume_mm3,
                           info=info, contact=contact, volume_info=volume_info)
        status = _level_status(plan, index, next_index)
        out.append({
            "index": index + 1, "label": "L%d" % (index + 1), "size": size,
            "order": order, "status": status, "plan": plan,
            "elements": plan.get("elements"),
            "per_run_bytes": plan.get("per_run_bytes"),
            "lower_bound_bytes": plan.get("lower_bound_bytes"),
            "budget_bytes": plan.get("budget_bytes"),
            "memory_text": format_bytes(plan.get("per_run_bytes"))
            if plan.get("per_run_bytes") else "n/a",
            "memory_source": plan.get("memory_source"),
            "basis_label": plan.get("basis_label"),
            "decision": _status_decision(plan, status, index, next_index, finest,
                                         measured_label),
            "refuse": status == "refuse", "deferred": status == "defer",
            "guard": plan.get("message") or plan.get("basis")})
    return out


def convergence_replan(sizes, order, next_index, targets=2, workers=1, calib=None,
                       info=None, contact=False, volume_info=None, volume_mm3=None):
    """Re-plan after the levels before `next_index` were solved (T-245):
    {next, ok, levels, message, basis_label}. ok is False when the next
    level is refused (it never starts)."""
    if info is None:
        info = meminfo()
    levels = convergence_levels(sizes, order, next_index, targets, workers, calib, info,
                                contact, volume_info, volume_mm3)
    following = levels[next_index] if next_index < len(levels) else None
    label = basis_label(calib, order, contact)
    hopeless = [item for item in levels[next_index + 1:] if item["status"] == "refuse"]
    out = {"next": next_index + 1, "levels": levels, "basis_label": label,
           "ok": following is None or (following["status"] != "refuse"
                                       and not hopeless)}
    if following is None:
        out["message"] = "all levels solved"
    elif following["status"] == "refuse":
        out["message"] = ("%s (%g mm) refused before it starts (memory, %s): %s"
                          % (following["label"], following["size"], label,
                             following["plan"].get("message")))
    elif hopeless:
        # A finer level can never fit (even its lower bound does not): the
        # next level would be solved for nothing, so it does not start either.
        worst = hopeless[0]
        out["message"] = (
            "%s (%g mm) not started: %s (%g mm) cannot fit on the measured basis "
            "(%s): ~%s per run, lower bound ~%s > %s available after reserve"
            % (following["label"], following["size"], worst["label"], worst["size"],
               label, format_bytes(worst["per_run_bytes"]),
               format_bytes(worst["lower_bound_bytes"]),
               format_bytes(worst["budget_bytes"])))
        hint = _replan_ratio_hint(sizes, order, next_index, calib, info, contact,
                                  volume_info, volume_mm3)
        if hint:
            out["ratio_hint"] = hint
            out["message"] += ("; a ratio <= %.2f (levels %s mm) may fit: re-run with "
                               "--converge-ratio %.2f --resume (L1 is kept)"
                               % (hint["ratio"], " / ".join(
                                   "%.3g" % size for size in hint["sizes"]),
                                  hint["ratio"]))
    else:
        out["message"] = "%s (%g mm) admitted (%s): %s" % (
            following["label"], following["size"], label,
            following["plan"].get("message"))
    return out


def _replan_ratio_hint(sizes, order, next_index, calib, info, contact, volume_info,
                       volume_mm3, min_ratio=CONVERGE_MIN_RATIO,
                       step=CONVERGE_RATIO_STEP):
    """The largest ratio below the current one whose finest level is not
    refused on the measured basis (from the same h0), or None."""
    if len(sizes) < 2:
        return None
    ratio = float(sizes[0]) / float(sizes[1])
    current = round(ratio - step, 2)
    while current >= float(min_ratio) - 1e-9:
        candidate = convergence_sizes(sizes[0], current, len(sizes))
        plan = memory_plan(candidate[-1], order, 1, calib=calib, volume_mm3=volume_mm3,
                           info=info, contact=contact, volume_info=volume_info)
        if _level_status(plan, len(candidate) - 1, max(1, next_index)) != "refuse":
            return {"ratio": current, "sizes": candidate}
        current = round(current - step, 2)
    return None


def convergence_plan(h0, order, ratio=1.5, levels=3, targets=2, workers=1,
                     calib=None, info=None, contact=False, volume_info=None,
                     volume_mm3=None, min_ratio=CONVERGE_MIN_RATIO,
                     step=CONVERGE_RATIO_STEP):
    """F-03 plan: every level through the memory guard at the study order.

    The finest level h0/r^(levels-1) is checked first at the requested ratio;
    when the guard refuses it, the largest ratio < r (in `step` steps, down to
    `min_ratio`) whose finest level is admitted is used and the plan says
    'finest level limited by memory (ratio x.xx)'. When even min_ratio is
    refused the plan refuses with the size that would fit. The order is
    never changed. Returns {ok, refuse, ratio, ratio_requested,
    ratio_limited, levels: [...], total_s, cost_line, message, ...}.

    T-245 (G-129) probe-and-re-plan: a finer level that the guard refuses
    only on the default basis (no measurement of this order and contact type
    yet), or whose measured lower bound still fits, is DEFERRED, not a reason
    to lower the ratio or refuse: L1 runs first as the probe and every later
    level is re-planned from the measurements before it starts
    (convergence_replan)."""
    order = _order(order)
    h0 = float(h0)
    ratio = float(ratio)
    targets = max(1, int(targets or 1))
    workers = max(1, int(workers or 1))
    run_workers = min(workers, targets)
    contact = _kind(contact)
    if info is None:
        info = meminfo()

    def plan_at(size, wanted=1):
        return memory_plan(size, order, wanted, calib=calib, volume_mm3=volume_mm3,
                           info=info, contact=contact, volume_info=volume_info)

    candidates = [ratio]
    current = round(ratio - step, 6)
    while current >= float(min_ratio) - 1e-9:
        if current < ratio:
            candidates.append(round(current, 2))
        current = round(current - step, 6)
    chosen = None
    finest_plan = None
    for candidate in candidates:
        sizes = convergence_sizes(h0, candidate, levels)
        finest_plan = plan_at(sizes[-1])
        if _level_status(finest_plan, len(sizes) - 1, 0) != "refuse":
            chosen = candidate
            break
    label = basis_label(calib, order, contact)
    measured = has_memory_basis(calib, order, contact)
    out = {"h0": h0, "order": order, "ratio_requested": ratio, "ratio": chosen,
           "ratio_limited": chosen is not None and chosen < ratio,
           "levels_requested": int(levels), "targets": targets,
           "workers_requested": workers, "contact": contact != "none",
           "contact_type": contact, "basis_label": label,
           "memory_source": "measured" if measured else "default",
           "volume_basis": (volume_info or {}).get("text"),
           "memory_available": bool((finest_plan or {}).get("available")),
           "ok": chosen is not None, "refuse": chosen is None, "levels": [],
           "total_s": None, "note": None, "deferred": []}
    if chosen is None:
        base_plan = plan_at(h0)
        fit = (finest_plan or {}).get("fit_size_mm")
        smallest = convergence_sizes(h0, min_ratio, levels)[-1]
        out["fit_size_mm"] = fit
        if base_plan.get("refuse"):
            out["message"] = ("convergence refused (memory): even the study mesh %g mm "
                              "order %d is refused: %s"
                              % (h0, order, base_plan.get("message")))
        else:
            out["message"] = (
                "convergence refused (memory): the finest level is refused even at "
                "ratio %.2f (%g mm order %d): %s; sizes that fit: %s"
                % (float(min_ratio), smallest, order, finest_plan.get("message"),
                   ("finest >= %g mm (e.g. levels %s)"
                    % (fit, " / ".join("%g" % size for size in
                                       convergence_sizes(h0, (h0 / fit) ** (1.0 / max(1, levels - 1)), levels))))
                   if fit and fit < h0 else "none below the study mesh"))
        out["cost_line"] = out["message"]
        return out
    sizes = convergence_sizes(h0, chosen, levels)
    statuses = convergence_levels(sizes, order, 0, targets, workers, calib, info,
                                  contact, volume_info, volume_mm3)
    if statuses[0]["status"] == "refuse":
        out.update(ok=False, refuse=True, ratio=None, ratio_limited=False)
        out["message"] = ("convergence refused (memory): even the study mesh %g mm "
                          "order %d is refused: %s"
                          % (h0, order, statuses[0]["plan"].get("message")))
        out["cost_line"] = out["message"]
        return out
    total = 0.0
    timed = True
    for index, size in enumerate(sizes):
        level = statuses[index]
        plan = level["plan"]
        finest = index == len(sizes) - 1
        est = None
        try:
            est = estimate(size, order, calib, samples=targets, workers=run_workers,
                           volume_mm3=(volume_info or {}).get("volume_mm3") or volume_mm3,
                           contact=contact)
        except Exception:
            est = None
        per_run = (est or {}).get("time_per_run_s")
        level_workers = 1 if finest else max(1, int(plan.get("workers") or 1))
        if level["status"] == "refuse":
            level_workers = 0
        elif level["status"] == "defer":
            level_workers = 1
        batches = math.ceil(targets / float(max(1, level_workers))) if level_workers else 0
        if finest and targets > 1 and level_workers and level["status"] == "admit":
            # Probe first: one run alone, then the rest at the guard's workers.
            rest = max(1, int(plan.get("workers") or 1))
            batches = 1 + math.ceil((targets - 1) / float(rest))
        level_s = per_run * batches if per_run is not None else None
        if level_s is None:
            timed = False
        else:
            total += level_s
        if level["status"] == "defer":
            out["deferred"].append(level["label"])
        out["levels"].append({
            "index": index + 1, "label": "L%d" % (index + 1), "size": size,
            "order": order, "elements": plan.get("elements"),
            "per_run_bytes": plan.get("per_run_bytes"),
            "lower_bound_bytes": plan.get("lower_bound_bytes"),
            "budget_bytes": plan.get("budget_bytes"),
            "memory_text": format_bytes(plan.get("per_run_bytes"))
            if plan.get("per_run_bytes") else "n/a",
            "memory_source": plan.get("memory_source"),
            "basis_label": plan.get("basis_label"),
            "workers": level_workers, "runs": targets,
            "time_per_run_s": per_run, "time_s": level_s,
            "probe_first": finest,
            "status": level["status"], "deferred": level["status"] == "defer",
            "decision": level["decision"],
            "guard": plan.get("message") or plan.get("basis"),
            "refuse": level["status"] == "refuse"})
    out["total_s"] = total if timed else None
    if out["ratio_limited"]:
        out["note"] = RATIO_LIMITED_TEXT % chosen
    if measured:
        out["replan_note"] = REPLAN_MEASURED_TEXT % label
    else:
        out["replan_note"] = REPLAN_DEFAULT_TEXT % ("L1", sizes[0], order,
                                                    _KIND_TEXT[contact])
    if out["deferred"]:
        out["decided_after"] = ("%s decided after %s is measured"
                                % (", ".join(out["deferred"]),
                                   "L1" if not measured else "the level before"))
    finest = out["levels"][-1]
    out["cost_line"] = (
        "Convergence plan: %s mm order %d, %d target(s) x %d levels = %d runs, %s; "
        "finest %g mm ~%s elements, ~%s per run, %s%s%s"
        % (" / ".join("%.3g" % size for size in sizes), order, targets, len(sizes),
           targets * len(sizes),
           ("~%s" % format_duration(out["total_s"])) if out["total_s"] is not None
           else "time n/a (no timed run yet)",
           finest["size"], "{:,}".format(int(finest["elements"] or 0))
           if finest.get("elements") else "n/a",
           finest["memory_text"], finest["decision"],
           ("; " + out["note"]) if out["note"] else "",
           ("; memory basis %s; %s" % (label, out["decided_after"]))
           if out.get("decided_after") else ""))
    out["message"] = out["cost_line"]
    return out


def convergence_plan_lines(plan):
    """Text table of a convergence plan (CLI --plan-only)."""
    lines = []
    if plan.get("refuse"):
        return [plan.get("message") or "convergence refused"]
    lines.append("level  size(mm)  order  elements   memory/run  basis     workers  "
                 "min/run  minutes  guard")
    for level in plan.get("levels") or []:
        per_run = level.get("time_per_run_s")
        lines.append("%-5s  %8.3f  %5d  %9s  %10s  %-8s  %7d  %7s  %7s  %s"
                     % (level["label"], level["size"], level["order"],
                        "{:,}".format(int(level["elements"])) if level.get("elements")
                        else "n/a", level["memory_text"],
                        level.get("memory_source") or "n/a", level["workers"],
                        "%.1f" % (per_run / 60.0) if per_run is not None else "n/a",
                        "%.1f" % (level["time_s"] / 60.0)
                        if level.get("time_s") is not None else "n/a",
                        level["decision"]))
    lines.append("total: %s" % (format_duration(plan["total_s"])
                                if plan.get("total_s") is not None
                                else "n/a (no timed run yet)"))
    if plan.get("basis_label"):
        lines.append("memory basis: %s" % plan["basis_label"])
    if plan.get("note"):
        lines.append(plan["note"])
    if plan.get("replan_note"):
        lines.append(plan["replan_note"])
    lines.append(plan.get("cost_line") or "")
    return lines


__all__ = ["timeout_hint", "bbox_info", "bbox_diag_mm", "document_bbox", "recommended_size",
           "calibration", "calibration_from_rows", "estimate", "accuracy_band",
           "feature_mm", "warnings", "free_ram_bytes", "advice",
           "memory_calibration", "memory_per_run", "memory_plan", "launch_plan",
           "meminfo", "memory_budget", "reserve_bytes", "fit_size", "elements_at",
           "estimate_elements", "study_volume", "memory_key", "has_memory_basis",
           "memory_label", "default_bytes_per_element", "DEFAULT_K",
           "DEFAULT_SAFETY_FACTOR", "DEFAULT_LABEL", "MEASURED_LABEL",
           "estimate_lines", "estimate_short", "format_bytes", "volume_basis", "bound_volumes",
           "largest_basis", "design_label", "VOLUME_FALLBACK_FACTOR", "format_duration",
           "SINGULARITY_TEXT", "NO_BASIS", "result_orders", "order_outcome",
           "order_history", "order_warnings", "has_contacts", "ORDER2_CONTACTS_TEXT",
           "convergence_sizes", "convergence_plan", "convergence_plan_lines",
           "RATIO_LIMITED_TEXT", "CONVERGE_MIN_RATIO", "contact_kind",
           "basis_label", "memory_lower_bound", "measurement_record",
           "measurement_from_run", "convergence_levels", "convergence_replan",
           "SINGLE_POINT_EXPONENT", "SINGLE_POINT_MARGIN", "CONTACT_KINDS"]
