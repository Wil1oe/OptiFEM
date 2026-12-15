"""T-222 (F-02): the single source of truth for study-level mesh settings.

A study carries at most one mesh, study["mesh"] = {"size": mm, "order": 1|2}.
Studies without the key run at DEFAULT_MESH (8 mm, order 1). The runner, the
verify-mesh derivation, the preflight, the advisor, the Run tab and
core.mesh.mesh() all read the defaults from here.

The mesh signature (signature()) and the staleness check (staleness()) also
live here, so Apply optimum, the report job and the Run tab banner agree on
what "results were computed with a different mesh" means.

Pure Python: no FreeCAD, no Qt.
"""

import json
import os
from collections import Counter
from pathlib import Path

DEFAULT_SIZE_MM = 8.0
DEFAULT_ORDER = 1
DEFAULT_MESH = {"size": DEFAULT_SIZE_MM, "order": DEFAULT_ORDER}
ORDERS = (1, 2)
# T-234: short combo labels (the order number is the item data).
ORDER_LABELS = {1: "Linear (C3D4)", 2: "Quadratic (C3D10)"}
# Verify mesh rule (T-129/T-134): size/1.5, capped at min_wall/2, never
# below 1 mm. T-250 (G-128): at the STUDY ORDER (it was always order 1, which
# read Bamboo_Long 5-9 % low against order 2). When the memory guard refuses
# it, the finest size between size/1.5 and the study size that fits is used
# ("verify mesh limited by memory: X mm"); when not even the study size fits,
# the verify is skipped with a note (verify_candidates(), mesh_advisor.
# verify_fit()). Verify rows carry their mesh (size, order) in the result
# signature, so earlier order-1 verify rows are simply not reused.
VERIFY_DIVISOR = 1.5
VERIFY_MIN_SIZE_MM = 1.0
VERIFY_STEP_MM = 0.5
VERIFY_LIMITED_TEMPLATE = "verify mesh limited by memory: %g mm"
VERIFY_SKIPPED_TEMPLATE = ("verify skipped: not even the study mesh (%s) fits "
                           "the memory budget; the DOE result stands unverified")
STALE_TEMPLATE = ("Results were computed with mesh %s; study now uses mesh %s "
                  "— re-run required")

# Process-local override for one CLI invocation (--mesh-size/--mesh-order).
# Never written to study.json.
_OVERRIDE = None


def set_override(mesh):
    """Use `mesh` instead of study.mesh in this process (CLI flags only)."""
    global _OVERRIDE
    _OVERRIDE = normalise(mesh) if mesh else None
    return _OVERRIDE


def clear_override():
    set_override(None)


def override():
    return dict(_OVERRIDE) if _OVERRIDE else None


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0:  # NaN or non-positive
        return None
    return number


def _order(value):
    try:
        order = int(value)
    except (TypeError, ValueError):
        return None
    return 2 if order >= 2 else 1


def normalise(mesh):
    """{size, order} with defaults filled; None for a non-dict."""
    if not isinstance(mesh, dict):
        return None
    size = _number(mesh.get("size", mesh.get("size_mm")))
    order = _order(mesh.get("order"))
    return {"size": size if size is not None else DEFAULT_SIZE_MM,
            "order": order if order is not None else DEFAULT_ORDER}


def study_mesh(study):
    """The study's own mesh key (normalised), or None when it has none."""
    mesh = (study or {}).get("mesh") if isinstance(study, dict) else None
    if not isinstance(mesh, dict) or not mesh:
        return None
    # Extra keys (e.g. "gmsh") pass through to the worker unchanged.
    merged = dict(mesh)
    merged.pop("size_mm", None)
    merged.update(normalise(mesh))
    return merged


def effective_mesh(study, use_override=True):
    """The mesh a run of this study uses: CLI override, study.mesh, default."""
    if use_override and _OVERRIDE:
        return dict(_OVERRIDE)
    return study_mesh(study) or dict(DEFAULT_MESH)


def mesh_source(study, use_override=True):
    if use_override and _OVERRIDE:
        return "cli"
    return "study" if study_mesh(study) else "default"


def is_default(study):
    return study_mesh(study) is None


def min_wall_mm(study, active_only=True):
    """Minimum wall implied by an outer/inner parameter pair (T-134 rule).

    Studies that name a pair like Tube_OD/Tube_Wall (or *outer*/*inner*) get
    a verification mesh that cannot collapse the wall; anything else returns
    None. active_only skips inactive parameters (the CLI rule); the Run tab
    preflight historically looked at every parameter.
    """
    outer = inner = None
    for parameter in (study or {}).get("parameters") or []:
        if not isinstance(parameter, dict):
            continue
        if active_only and not parameter.get("active", True):
            continue
        low = str(parameter.get("id", "")).lower()
        if outer is None and (low.endswith("_od") or "outer" in low):
            outer = parameter
        elif inner is None and (low.endswith("_wall") or "inner" in low):
            inner = parameter
    if not outer or not inner:
        return None
    try:
        value = float(outer["min"]) - float(inner["max"])
    except (KeyError, TypeError, ValueError):
        return None
    return value if value > 0 else None


def verify_mesh(study, min_wall=None, use_override=True):
    """The derived verification mesh: base/1.5, wall cap, >= 1 mm, at the
    study order (T-250)."""
    base = effective_mesh(study, use_override)
    base_size = float(base["size"])
    size = round(base_size / VERIFY_DIVISOR, 3)
    if min_wall is None:
        min_wall = min_wall_mm(study)
    if min_wall:
        size = min(size, round(max(VERIFY_MIN_SIZE_MM, min_wall / 2.0), 3))
    return {"size": max(VERIFY_MIN_SIZE_MM, size),
            "order": _order(base.get("order")) or DEFAULT_ORDER}


def verify_fallback_mesh(study, use_override=True):
    """Retry mesh when the verify mesh fails: the base size at the study
    order (T-250: the DOE mesh itself)."""
    base = effective_mesh(study, use_override)
    return {"size": float(base["size"]),
            "order": _order(base.get("order")) or DEFAULT_ORDER}


def verify_candidates(study=None, min_wall=None, use_override=True,
                      fine=None, base_size=None):
    """Verify sizes the memory guard may use, finest first (T-250, G-128):
    the verify size (size/1.5 with its caps), then each 0.5 mm step above
    it, then the study size itself. Never coarser than the study size."""
    if fine is None:
        fine = verify_mesh(study, min_wall, use_override)["size"]
    if base_size is None:
        base_size = float(effective_mesh(study, use_override)["size"])
    fine, base_size = float(fine), float(base_size)
    sizes = [round(fine, 3)]
    step = (int(fine / VERIFY_STEP_MM + 1e-9) + 1) * VERIFY_STEP_MM
    while step < base_size - 1e-9:
        if step > sizes[-1] + 1e-9:
            sizes.append(round(step, 3))
        step += VERIFY_STEP_MM
    if base_size > sizes[-1] + 1e-9:
        sizes.append(round(base_size, 3))
    return sizes


def verify_limited_text(size):
    return VERIFY_LIMITED_TEMPLATE % float(size)


def verify_skipped_text(mesh):
    return VERIFY_SKIPPED_TEMPLATE % text(mesh)


# ------------------------------------------------------------ signatures
def signature(value):
    """Canonical (size, order) for a mesh dict, or None when it names none.

    Accepts {"size"|"size_mm", "order"}. A dict that names a size but no
    order gets the default order, as the runner would run it.
    """
    if not isinstance(value, dict):
        return None
    size = value.get("size_mm", value.get("size"))
    order = value.get("order")
    if size is None and order is None:
        return None
    size = _number(size)
    order = _order(order)
    return (round(size if size is not None else DEFAULT_SIZE_MM, 6),
            order if order is not None else DEFAULT_ORDER)


def study_signature(study, use_override=True):
    return signature(effective_mesh(study, use_override))


def text(value):
    """'8 mm, order 1' for a mesh dict or signature tuple."""
    if isinstance(value, dict):
        value = signature(value)
    if not value:
        return "unknown"
    size, order = value
    return "%s mm, order %d" % (("%g" % size), order)


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data


def _job_meshes(directory):
    """Meshes from variants/*/job.json whose run produced an ok result."""
    found = []
    for job_path in sorted(Path(directory).glob("variants/*/job.json")):
        result = _read_json(job_path.parent / "run" / "result.json")
        if not isinstance(result, dict) or result.get("status") != "ok":
            continue
        job = _read_json(job_path)
        sig = signature((job or {}).get("mesh")) if isinstance(job, dict) else None
        if sig:
            found.append(sig)
    return found


def inferred_signature(directory):
    """Most common mesh among a run directory's successful variants."""
    meshes = _job_meshes(directory)
    if not meshes:
        return None
    return Counter(meshes).most_common(1)[0][0]


def result_artifacts(workdir, optimization=None):
    """[{name, path, signature, source}] for the results in a workdir.

    optimization.json is the basis of Report and Apply optimum; summary.json
    is the last pilot/campaign. Each records its mesh from T-222 on; older
    artifacts fall back to the variants' job.json (DOE rows first).
    """
    artifacts = []
    workdir = Path(workdir) if workdir else None
    if optimization is None and workdir is not None:
        loaded = _read_json(workdir / "optimization.json")
        optimization = loaded if isinstance(loaded, dict) else None
    if isinstance(optimization, dict):
        sig = signature(optimization.get("mesh")
                        or (optimization.get("fea") or {}).get("mesh"))
        source = "recorded"
        if sig is None and workdir is not None:
            sig = inferred_signature(workdir / "doe")
            source = "inferred from doe/variants/*/job.json"
        artifacts.append({"name": "optimization.json",
                          "path": str(workdir / "optimization.json") if workdir else None,
                          "signature": sig, "source": source if sig else "unknown"})
    if workdir is not None:
        summary = _read_json(workdir / "summary.json")
        if isinstance(summary, dict) or (workdir / "variants").is_dir():
            sig = signature((summary or {}).get("mesh")) if isinstance(summary, dict) else None
            source = "recorded"
            if sig is None:
                sig = inferred_signature(workdir)
                source = "inferred from variants/*/job.json"
            if sig is not None or isinstance(summary, dict):
                artifacts.append({"name": "summary.json",
                                  "path": str(workdir / "summary.json"),
                                  "signature": sig,
                                  "source": source if sig else "unknown"})
    return artifacts


def staleness(study, workdir=None, optimization=None, use_override=True,
              only=None):
    """Compare the results' mesh with the mesh the study now uses.

    Returns {stale, study, results, artifact, message, artifacts}. Results
    with no known mesh are never called stale (nothing to compare). `only`
    restricts the check to one artifact name (e.g. "optimization.json").
    """
    current = study_signature(study, use_override)
    artifacts = result_artifacts(workdir, optimization)
    if only:
        artifacts = [item for item in artifacts if item["name"] == only]
    for item in artifacts:
        sig = item["signature"]
        if sig is not None and sig != current:
            return {"stale": True, "study": current, "results": sig,
                    "artifact": item["name"], "source": item["source"],
                    "message": STALE_TEMPLATE % (text(sig), text(current)),
                    "artifacts": artifacts}
    known = [item for item in artifacts if item["signature"] is not None]
    return {"stale": False, "study": current,
            "results": known[0]["signature"] if known else None,
            "artifact": known[0]["name"] if known else None,
            "source": known[0]["source"] if known else "none",
            "message": "", "artifacts": artifacts}


def describe(study, use_override=True):
    """Small dict for metadata: mesh, source, verify mesh."""
    return {"mesh": effective_mesh(study, use_override),
            "mesh_source": mesh_source(study, use_override),
            "verify_mesh": verify_mesh(study, use_override=use_override)}


__all__ = ["DEFAULT_MESH", "DEFAULT_SIZE_MM", "DEFAULT_ORDER", "ORDERS",
           "ORDER_LABELS", "STALE_TEMPLATE", "set_override", "clear_override",
           "override", "normalise", "study_mesh", "effective_mesh",
           "mesh_source", "is_default", "min_wall_mm", "verify_mesh",
           "verify_fallback_mesh", "verify_candidates", "verify_limited_text",
           "verify_skipped_text", "signature", "study_signature", "text",
           "inferred_signature", "result_artifacts", "staleness", "describe"]
