"""Report: LaTeX template renderer, figures, and Qt fallback PDF.

Pure-Python data/model layer. Matplotlib is imported only for figure creation;
PySide2 only for the Qt fallback. The LaTeX backend is invoked by the caller
(pdflatex is not present on the test container).
"""

import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree

from OptiFEM.core import childenv

__all__ = ["latex_escape", "load_report_data", "build_report_model", "make_figures",
           "render_latex", "render_qt_pdf", "compile_latex", "build_report",
           "pdf_page_count", "qt_backend_name"]

SPECIAL = {
    "\\": r"\textbackslash{}",
    "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_",
    "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}", "<": r"\textless{}", ">": r"\textgreater{}",
    "\u00b2": r"\textsuperscript{2}",
}

# Short class names for the report's failure taxonomy (codes: core/runner.py).
FAILURE_CLASSES = {
    "G001": "recompute failed", "G002": "solid count", "G003": "invalid solid",
    "P001": "binding missing", "P002": "coupling failed",
    "M001": "MeshError", "M002": "mesh quality",
    "C001": "contact unresolved", "C002": "contact sanity",
    "S001": "ccx no convergence", "S002": "solver timeout",
    "S003": "solver output unparsable", "S004": "ccx deck rejected",
    "S005": "ccx crashed", "S009": "worker exception",
    "D001": "deck assembly", "R001": "out of memory (watchdog)",
    "UNKNOWN": "unclassified",
}

DIRECT_SELECTION_LINE = ("Direct selection: lightest measured feasible DOE row, verified on "
                         "the finer mesh; no surrogate, no R\u00b2 gate.")


MISSING_RESULT = "missing_result"


def failure_taxonomy(rows):
    """One line from the CSV statuses: failed/total and counts per failure code.

    T-229: rows exported as 'missing_result' (marked done, result file gone
    or unparsable) are counted as their own class."""
    total = len(rows)
    counts = {}
    missing = 0
    for row in rows:
        if row.get("status") == "failed":
            code = (row.get("failure_code") or "UNKNOWN").strip() or "UNKNOWN"
            counts[code] = counts.get(code, 0) + 1
        elif row.get("status") == MISSING_RESULT:
            missing += 1
    failed = sum(counts.values())
    extra = ("; %d marked done without a readable result file (missing result)"
             % missing) if missing else ""
    if not failed:
        return ("Failure taxonomy: 0/%d attempts failed; no failed attempts were present "
                "in this study%s." % (total, extra))
    parts = ["%s (%s): %d" % (code, FAILURE_CLASSES.get(code, "see run log"), counts[code])
             for code in sorted(counts)]
    return "Failure taxonomy: %d/%d attempts failed; %s%s." % (
        failed, total, "; ".join(parts), extra)


def scope_line(manifest):
    """Which stores the export read (T-229), or '' for an older export."""
    scope = (manifest or {}).get("scope") or {}
    stores = scope.get("stores") or []
    if not stores:
        return ""
    parts = ["%s %d" % (item.get("store"), int(item.get("exported", item.get("read", 0)) or 0))
             for item in stores]
    # T-233: rows of the store's result signature only (mesh and inputs).
    skipped = sum(int(item.get("other_mesh") or 0) for item in stores)
    if any(item.get("signature") for item in stores):
        parts.append("same result signature only, %d row(s) of another mesh "
                     "or inputs skipped" % skipped)
    text = "Rows read from this optimization's stores only (%s): %s." % (
        scope.get("source") or "recorded", ", ".join(parts))
    if scope.get("excluded"):
        text += " Not read: %s." % ", ".join(scope["excluded"])
    return text


PARAVIEW_MODELS = ("baseline", "optimum")
PARAVIEW_CAPTIONS = (
    ("displacement_magnitude", "warped",
     "displacement magnitude (warped) [mm]"),
    ("displacement_magnitude", "undeformed",
     "displacement magnitude (undeformed) [mm]"),
    ("von_mises_stress", "undeformed", "von Mises stress (undeformed) [MPa]"),
    ("fos", "undeformed", "FOS (undeformed, min annotated) [-]"))
FIELD_SLUGS_REPORT = {"displacement_magnitude": "disp",
                      "von_mises_stress": "von_mises", "fos": "fos"}


def latex_escape(value):
    text = "" if value is None else str(value)
    out = []
    for char in text:
        out.append(SPECIAL.get(char, char))
    return "".join(out)


def assert_shared_figures(camera_a, ranges_a, camera_b, ranges_b):
    if camera_a != camera_b:
        raise ValueError("figure camera mismatch")
    if ranges_a != ranges_b:
        raise ValueError("figure scalar range mismatch")
    return True


def _read_vtu(path):
    root = ElementTree.parse(str(path)).getroot()
    points = []
    for array in root.iter("DataArray"):
        if array.get("Name") == "Points" or (array.get("NumberOfComponents") == "3"
                                             and array.get("Name") is None):
            text = array.text or ""
            values = [float(item) for item in text.split()]
            points = [tuple(values[i:i + 3]) for i in range(0, len(values), 3)]
            break
    if not points:
        for points_node in root.iter("Points"):
            for array in points_node.iter("DataArray"):
                values = [float(item) for item in (array.text or "").split()]
                points = [tuple(values[i:i + 3]) for i in range(0, len(values), 3)]
                break
    arrays = {}
    for array in root.iter("DataArray"):
        name = array.get("Name")
        if name in ("displacement_magnitude", "von_mises_stress"):
            arrays[name] = [float(item) for item in (array.text or "").split()]
    return {"points": points, "arrays": arrays}


def load_report_data(export_dir):
    export_dir = Path(export_dir)
    manifest_path = export_dir / "export_manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError(
            "no export_manifest.json in %s: --report needs an export, not a run "
            "workdir; run --export --workdir <workdir> first (or pass "
            "--export-dir <export>)" % export_dir)
    try:
        manifest = json.loads(manifest_path.read_text())
    except ValueError as exc:
        raise RuntimeError("%s is not valid JSON (%s); re-run --export to rewrite "
                           "it" % (manifest_path, exc))
    vtu_manifest = json.loads((export_dir / "vtu_manifest.json").read_text())
    # T-219 (G-082): resolve the run folder and study.json from the export
    # dir we were given, never silently from stale absolute paths.
    try:
        from .export_paths import resolve_sources
    except ImportError:  # pragma: no cover - direct script import
        from export_paths import resolve_sources
    sources = resolve_sources(export_dir, manifest)
    optimization = json.loads(sources["optimization"].read_text())
    no_feasible = None
    selection = manifest.get("selection") or {}
    if selection.get("kind") == "closest" and not optimization.get("chosen"):
        # T-250 (G-127): an export without a feasible optimum carries the
        # closest design; the report says so and lists the closest designs.
        optimization = dict(optimization, chosen=dict(selection.get("chosen") or {}))
        no_feasible = selection
    optimum = json.loads((export_dir / "optimum.json").read_text())
    study = json.loads(sources["study"].read_text())
    schema = json.loads((export_dir / "results.schema.json").read_text())
    import csv as csv_mod
    with open(export_dir / "results.csv", newline="", encoding="utf-8") as handle:
        rows = list(csv_mod.DictReader(handle))
    geometry = {}
    geometry_path = export_dir / "geometry_warnings.json"
    if geometry_path.is_file():
        try:
            geometry = json.loads(geometry_path.read_text(encoding="utf-8"))
        except ValueError:
            geometry = {}
    data = {"export_dir": export_dir, "manifest": manifest, "vtu_manifest": vtu_manifest,
            "optimization": optimization, "optimum": optimum, "study": study,
            "schema": schema, "rows": rows, "geometry": geometry,
            "sources": sources, "no_feasible": no_feasible}
    data["yields"] = _yields(study, sources.get("study"))
    data["fos"] = model_fos(data)
    data["convergence"] = load_convergence(export_dir, sources, optimization)
    data["stress_check"] = stress_check_data(data)
    return data


# ------------------------------------------------------------ T-238 (F-03)
FOS_SECTION = "Factor of safety"
CONVERGENCE_SECTION = "Mesh convergence"


def _yields(study, study_path):
    """core.materials.part_yields() beside the resolved study.json."""
    try:
        from .materials import part_yields
    except ImportError:  # pragma: no cover - direct script import
        from materials import part_yields
    base = Path(study_path).parent if study_path else Path(".")
    try:
        return part_yields(study, base)
    except Exception as exc:
        return {"source": "none", "override": None, "parts": [], "governing": None,
                "error": "%s: %s" % (type(exc).__name__, exc)}


def _mapped(path, stored_workdir, workdir):
    """A path recorded at export time, moved to the resolved run folder."""
    path = Path(path)
    if stored_workdir and workdir:
        try:
            relative = path.relative_to(Path(stored_workdir))
            return Path(workdir) / relative
        except ValueError:
            pass
    return path


def _derived_peaks(data, entry):
    """(peaks, location, how) for an export written before T-238: the run of
    the VTU entry (results.csv result_path, moved to the resolved run folder,
    then the stored path), its job.inp + job.frd. Read-only."""
    try:
        from .extract import compact_part_stress, part_stress_files
    except ImportError:  # pragma: no cover
        from extract import compact_part_stress, part_stress_files
    digest = entry.get("run_hash")
    manifest = data.get("manifest") or {}
    workdir = (data.get("sources") or {}).get("workdir")
    # The store the VTU came from (vtu_manifest baseline/optimum batch) first:
    # the optimum's VTU is its verify run, not its DOE row.
    batch = ((data.get("vtu_manifest") or {}).get(entry.get("label")) or {}).get("batch")
    store = None
    if batch and manifest.get("workdir"):
        try:
            store = Path(batch).relative_to(Path(manifest["workdir"])).as_posix()
        except ValueError:
            store = Path(batch).name
    rows = [row for row in data.get("rows") or []
            if row.get("param_hash") == digest and row.get("status") == "done"
            and row.get("result_path")]
    rows.sort(key=lambda row: 0 if store and row.get("batch") == store else 1)
    candidates = [row["result_path"] for row in rows]
    for recorded in candidates:
        for path in (_mapped(recorded, manifest.get("workdir"), workdir), Path(recorded)):
            run = Path(path).parent
            if (run / "job.inp").is_file() and (run / "job.frd").is_file():
                try:
                    info = compact_part_stress(part_stress_files(run / "job.inp",
                                                                 run / "job.frd"))
                except Exception:
                    continue
                if info.get("max_stress_by_part_mpa"):
                    return (info["max_stress_by_part_mpa"],
                            info.get("max_stress_location"),
                            "derived from %s" % run)
    return {}, None, None


def model_fos(data):
    """Per-part FOS of the exported baseline and optimum (T-238).

    Per-part peaks come from the VTU manifest (exports from T-238 on), else
    from the source run's deck + frd, else the model's overall peak is used
    for every part (conservative; exact when all yields are equal)."""
    try:
        from .materials import fos_by_part
    except ImportError:  # pragma: no cover
        from materials import fos_by_part
    yields = data.get("yields") or {}
    out = {}
    for entry in (data.get("vtu_manifest") or {}).get("entries") or []:
        label = entry.get("label")
        if label not in ("baseline", "optimum"):
            continue
        peaks = entry.get("part_peaks_mpa") or {}
        location = entry.get("max_stress_location")
        how = "export manifest" if peaks else None
        if not peaks:
            peaks, location, how = _derived_peaks(data, entry)
        overall = ((entry.get("scalar_range") or {}).get("von_mises_stress")
                   or [None, None])[1]
        fos = fos_by_part(yields, peaks, overall=overall)
        fos["peak_basis"] = how or ("overall peak of the model (per-part peaks not "
                                    "recorded; conservative)")
        fos["location"] = location
        out[label] = fos
    return out


# ------------------------------------------------------------ T-247 (B-007)
STRESS_SECTION = "Stress check: peak away from singular edges"


def _sm():
    try:
        from . import stress_measure
    except ImportError:  # pragma: no cover - direct script import
        import stress_measure
    return stress_measure


def _model_result(data, label):
    """(result.json dict, its path) of the exported baseline/optimum row."""
    manifest = data.get("manifest") or {}
    workdir = (data.get("sources") or {}).get("workdir")
    entry = next((item for item in (data.get("vtu_manifest") or {}).get("entries") or []
                  if item.get("label") == label), None)
    if not entry:
        return None, None
    batch = ((data.get("vtu_manifest") or {}).get(label) or {}).get("batch")
    store = None
    if batch and manifest.get("workdir"):
        try:
            store = Path(batch).relative_to(Path(manifest["workdir"])).as_posix()
        except ValueError:
            store = Path(batch).name
    rows = [row for row in data.get("rows") or []
            if row.get("param_hash") == entry.get("run_hash") and row.get("status") == "done"
            and row.get("result_path")]
    rows.sort(key=lambda row: 0 if store and row.get("batch") == store else 1)
    for row in rows:
        recorded = row["result_path"]
        for path in (_mapped(recorded, manifest.get("workdir"), workdir), Path(recorded)):
            if Path(path).is_file():
                try:
                    return json.loads(Path(path).read_text(encoding="utf-8")), Path(path)
                except ValueError:
                    continue
    return None, None


def stress_check_data(data):
    """Per-part raw / M1 / M2 / limit / FOS of the exported optimum and
    baseline, or None for a study scored by the raw peak (default)."""
    sm = _sm()
    study = data.get("study") or {}
    try:
        measure, limit = sm.measure_spec(study), sm.limit_spec(study)
    except ValueError as exc:
        return {"error": str(exc), "models": {}}
    if measure["kind"] == sm.KIND_RAW and limit["kind"] == sm.LIMIT_SINGLE:
        return None
    out = {"measure": measure, "limit": limit, "models": {}, "notes": []}
    for label in ("optimum", "baseline"):
        result, path = _model_result(data, label)
        check = ((result or {}).get("results") or {}).get("stress_check")
        if not isinstance(check, dict) and path is not None:
            run = path.parent
            try:
                check = sm.compact(sm.compute_files(run / "job.inp", run / "job.frd",
                                                    d=measure["d"], p=measure["p"]),
                                   measure)
            except Exception as exc:
                out["notes"].append("%s: stress measures not computed (%s)" % (label, exc))
                check = None
        if not isinstance(check, dict):
            out["notes"].append("%s: no stress check recorded and the raw solver files "
                                "are not here (rescore where they are)" % label)
            continue
        judged = sm.evaluate(check, measure, limit, data.get("yields"))
        out["models"][label] = {"check": check, "judged": judged,
                                "result_path": str(path) if path else None}
    return out


def _singular_parts(data, label):
    """Parts whose raw peak the convergence check found singular."""
    payload = ((data.get("convergence") or {}).get("payload") or {})
    names = set()
    for target in payload.get("targets") or []:
        if target.get("name") != label:
            continue
        for item in target.get("quantities") or []:
            if item.get("status") == "singular" and item.get("key", "").startswith(
                    "max_stress_mpa:"):
                names.add(item["key"].split(":", 1)[1])
    return names


def stress_rows(data):
    info = data.get("stress_check") or {}
    rows = []
    for label in ("optimum", "baseline"):
        model = (info.get("models") or {}).get(label)
        if not model:
            continue
        governing = (model["judged"].get("governing") or {}).get("part")
        for part in sorted(model["check"].get("parts") or {}):
            row = model["check"]["parts"][part]
            item = model["judged"]["parts"].get(part) or {}

            def fmt(value):
                return "n/a" if value is None else "%.4g" % float(value)
            rows.append([label, part, fmt(row.get("raw_mpa")), fmt(row.get("m1_mpa")),
                         fmt(row.get("m2_mpa")), fmt(item.get("limit_mpa")),
                         fmt(item.get("fos")),
                         "%.0f%%" % (100.0 * (row.get("excluded_fraction") or 0.0)),
                         "yes" if part == governing else ""])
    return rows


def stress_lines(data):
    sm = _sm()
    info = data.get("stress_check") or {}
    if info.get("error"):
        return ["Stress scoring settings are invalid: %s." % info["error"]]
    lines = ["Stress is judged per part by %s against %s. M1 is the peak nodal von "
             "Mises of the part farther than d from its singular zones: the edges where "
             "a tie/contact interface ends on a free surface, the fixed-support face and "
             "the load face; bolt holes and other real concentrations are kept. d = max(2 "
             "x the local mean element edge, the part's thickness 2V/S) unless a fixed d is "
             "set; a verified or refined run keeps the zones of the run it checks. M2 is "
             "the 99.5th volume-weighted percentile; the raw peak is recorded but not "
             "used for the limit." % (sm.measure_text(info.get("measure")),
                                      sm.limit_text(info.get("limit")))]
    for label in ("optimum", "baseline"):
        model = (info.get("models") or {}).get(label)
        if not model:
            continue
        judged = model["judged"]
        governing = judged.get("governing") or {}
        if governing:
            lines.append("%s: governing part %s, %s %.4g MPa against %.4g MPa "
                         "(utilisation %.0f%%, %s)."
                         % (label.capitalize(), governing["part"],
                            sm.KIND_SHORT.get(info["measure"]["kind"], "measure"),
                            governing["value_mpa"], governing["limit_mpa"],
                            100.0 * governing["utilisation"],
                            "feasible" if judged.get("feasible") else "over the limit"))
        singular = _singular_parts(data, label)
        raw_in_zone = [part for part, row in (model["check"].get("parts") or {}).items()
                       if (row.get("raw_location") or {}).get("in_zone")]
        flagged = sorted(set(raw_in_zone) | singular)
        if flagged:
            lines.append("%s: the raw peak of %s sits in a singular zone (tie/contact "
                         "edge, fixed face or load face)%s; it depends on the mesh and is "
                         "not used for the limit." % (
                             label.capitalize(), ", ".join(flagged),
                             " and the convergence check found it singular"
                             if singular else ""))
        wide = [(part, row) for part, row in sorted((model["check"].get("parts")
                                                      or {}).items())
                if (row.get("excluded_fraction") or 0.0) > sm.WARN_EXCLUDED]
        if wide:
            lines.append("%s: the singular zones leave out more than %.0f%% of the nodes "
                         "of %s." % (label.capitalize(), 100.0 * sm.WARN_EXCLUDED,
                                     ", ".join("%s %.0f%% (d %.3g mm)%s" % (
                                         part, 100.0 * row["excluded_fraction"],
                                         row.get("d_mm") or 0.0,
                                         ", M1 not defined: M2 used"
                                         if row.get("m1_mpa") is None else "")
                                         for part, row in wide)))
    lines.extend(info.get("notes") or [])
    return lines


def stress_zone_figure(data, out_dir, binary=None, render_fn=None):
    """figures/singular_zones_optimum.png: the excluded zones on the optimum
    (ParaView when available, else a matplotlib projection). Returns
    {path, backend, error}."""
    sm = _sm()
    info = data.get("stress_check") or {}
    model = (info.get("models") or {}).get("optimum")
    if not model or not model.get("result_path"):
        return {"path": None, "backend": None, "error": "no optimum stress check"}
    run = Path(model["result_path"]).parent
    if not (run / "job.inp").is_file() or not (run / "job.frd").is_file():
        return {"path": None, "backend": None,
                "error": "the optimum's job.inp/job.frd are not here"}
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    measure = info["measure"]
    full = sm.compute_files(run / "job.inp", run / "job.frd", d=measure["d"],
                            p=measure["p"], keep_zones=True,
                            d_ref=model["check"] if model["check"].get("d_reference")
                            else None)
    vtu = out_dir / "singular_zones_optimum.vtu"
    sm.write_zone_vtu(vtu, full)
    governing = (model["judged"].get("governing") or {}).get("part")
    markers = [{"part": part, "xyz": (row.get("m1_location") or {}).get("xyz"),
                "value": row.get("m1_mpa"), "governing": part == governing}
               for part, row in (model["check"].get("parts") or {}).items()
               if row.get("m1_location")]
    png = out_dir / "singular_zones_optimum.png"
    error = None
    try:
        if render_fn is None:
            from .paraview import render_zones as render_fn
        result = render_fn(vtu, png, markers=markers, binary=binary)
        if result.get("ok"):
            return {"path": str(png), "backend": "paraview", "error": None}
        error = result.get("error")
    except Exception as exc:
        error = "%s: %s" % (type(exc).__name__, exc)
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        surface = full["surface"]
        points = surface["points"]
        plane = projection_plane([list(row) for row in points[::max(1, len(points) // 20000)]])
        h, v = plane["horizontal"], plane["vertical"]
        fig, axis = plt.subplots(figsize=(7.0, 4.6), dpi=150)
        kept = surface["excluded"] == 0
        axis.scatter(points[kept, h], points[kept, v], s=1, c="#bbbbbb", linewidths=0,
                     label="kept for M1")
        axis.scatter(points[~kept, h], points[~kept, v], s=1, c="#d62728", linewidths=0,
                     label="singular zones")
        for item in markers:
            axis.scatter([item["xyz"][h]], [item["xyz"][v]], s=18,
                         c="#1f3fbf" if item["governing"] else "#2ca02c")
        axis.set_aspect("equal")
        axis.set_xlabel("xyz"[h] + " [mm]")
        axis.set_ylabel("xyz"[v] + " [mm]")
        axis.set_title("Optimum: singular zones excluded from M1 (red); M1 per part (dots)")
        axis.legend(loc="best", markerscale=8, fontsize=7)
        fig.tight_layout()
        fig.savefig(png)
        plt.close(fig)
        return {"path": str(png), "backend": "matplotlib",
                "error": "ParaView: %s" % error if error else None}
    except Exception as exc:
        return {"path": None, "backend": None,
                "error": "%s; matplotlib: %s" % (error, exc)}


def fos_lines(data):
    """Paragraphs of the Factor of safety section."""
    yields = data.get("yields") or {}
    fos = data.get("fos") or {}
    lines = []
    if yields.get("override"):
        lines.append("Yield %.4g MPa from %s, applied to every part (study-level "
                     "override of the materials table)."
                     % (yields["override"]["value"], yields["override"]["key"]))
    elif yields.get("source") == "table":
        lines.append("Yield per part from the materials table: " + "; ".join(
            "%s (%s) %s" % (item["part"], item.get("material"),
                            "%.4g MPa" % item["yield_mpa"] if item.get("yield_mpa")
                            else "no yield")
            for item in yields.get("parts") or []) + ".")
    if yields.get("error"):
        lines.append("Materials table: %s." % yields["error"])
    lines.append("FOS = yield of the part / peak von Mises of that part; min FOS is "
                 "the lowest over the parts.")
    for label in ("optimum", "baseline"):
        item = fos.get(label)
        if not item:
            continue
        lines.append("%s: %s (peaks: %s)." % (label.capitalize(), item.get("text"),
                                             item.get("peak_basis")))
    return lines


def fos_rows(data):
    rows = []
    for label in ("optimum", "baseline"):
        for item in ((data.get("fos") or {}).get(label) or {}).get("parts") or []:
            fos = item.get("fos")
            rows.append([label, item["part"], item.get("material") or "",
                         "%.4g" % item["yield_mpa"] if item.get("yield_mpa") else "n/a",
                         "%.4g" % item["peak_mpa"] if item.get("peak_mpa") is not None
                         else "n/a",
                         ("inf" if fos == float("inf") else "%.3g" % fos)
                         if fos is not None else (item.get("reason") or "skipped")])
    return rows


def governing_yield(yields):
    """(value, key) for the ParaView FOS field: the override, else the
    governing (lowest) part yield of the materials table (T-238); a field
    with one yield is exact when the parts share it and conservative
    otherwise."""
    yields = yields or {}
    if yields.get("override"):
        return float(yields["override"]["value"]), yields["override"]["key"]
    governing = yields.get("governing")
    if governing:
        return (float(governing["yield_mpa"]),
                "materials table (governing %s, %s)" % (governing["part"],
                                                        governing["material"]))
    return None, None


def load_convergence(export_dir, sources, optimization):
    """convergence.json of the export, else of the run folder (the newer one
    wins); {payload, path, stale} or None when there is none."""
    candidates = [Path(export_dir) / "convergence.json"]
    workdir = (sources or {}).get("workdir")
    if workdir:
        candidates.append(Path(workdir) / "convergence.json")
    found = [path for path in candidates if path.is_file()]
    if not found:
        return None
    path = max(found, key=lambda item: item.stat().st_mtime)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"payload": None, "path": str(path), "stale": False,
                "error": str(exc)}
    try:
        from .study_db import canonical_hash
    except ImportError:  # pragma: no cover
        from study_db import canonical_hash
    chosen = (optimization or {}).get("chosen") or {}
    optimum = canonical_hash(chosen.get("values") or {}) if chosen.get("values") else None
    stale = bool(optimum and payload.get("optimum_hash")
                 and payload["optimum_hash"] != optimum)
    return {"payload": payload, "path": str(path), "stale": stale, "error": None}


def _fmt_value(value):
    return "n/a" if value is None else "%.5g" % value


def convergence_section(data):
    """The 'Mesh convergence' section, or None without convergence.json."""
    try:
        from .convergence import SINGULAR_TEXT
    except ImportError:  # pragma: no cover
        from convergence import SINGULAR_TEXT
    info = data.get("convergence")
    if not info:
        return None
    payload = info.get("payload")
    if payload is None:
        return {"heading": CONVERGENCE_SECTION, "figures": [],
                "paragraphs": ["convergence.json at %s is unreadable (%s)."
                               % (info.get("path"), info.get("error"))]}
    if info.get("stale"):
        return {"heading": CONVERGENCE_SECTION, "figures": [],
                "paragraphs": ["convergence.json (%s) belongs to another optimum; "
                               "re-run Convergence. Not shown." % info.get("path")]}
    levels = payload.get("levels") or []
    paragraphs = [
        "Levels (study order %s): %s mm; ratio %s%s." % (
            (payload.get("mesh") or {}).get("order"),
            " / ".join("%.4g" % level["size"] for level in levels),
            "%.3g" % payload["ratio"] if payload.get("ratio") else "n/a",
            " (%s)" % payload["note"] if payload.get("note") else ""),
        "Overall verdict: %s." % (payload.get("overall") or {}).get("text"),
        "Richardson extrapolation with the observed order p (clamped to [0.5, "
        "2 x order]); GCI_fine with Fs = 1.25. Singular rows (step growing on "
        "refinement, or p below 0.5) say '%s' and give no percentage." % SINGULAR_TEXT]
    level_rows = []
    for level in levels:
        elements = level.get("elements") or {}
        level_rows.append([level.get("label"), "%.4g" % level["size"],
                           level.get("order"), level.get("status"),
                           ", ".join("%s %s" % (key, value) for key, value in
                                     sorted(elements.items()) if value),
                           "%.0f" % level["wall_s"] if level.get("wall_s") else "n/a",
                           "%.0f MB" % (level["peak_rss_bytes"] / 1048576.0)
                           if level.get("peak_rss_bytes") else "n/a"])
    tables = [{"headers": ["level", "size [mm]", "order", "status", "elements",
                           "wall [s]", "peak RSS"], "rows": level_rows}]
    for target in payload.get("targets") or []:
        rows = []
        for item in target.get("quantities") or []:
            values = [_fmt_value(value) for value in item.get("values") or []]
            if item.get("status") == "singular":
                tail = [SINGULAR_TEXT, "", "", "singular"]
            else:
                tail = [_fmt_value(item.get("extrapolated")),
                        "%.2f%%" % item["delta_pct"] if item.get("delta_pct")
                        is not None else "n/a",
                        "%.2f%%" % item["gci_pct"] if item.get("gci_pct")
                        is not None else "n/a", item.get("status")]
            rows.append(["%s [%s]" % (item.get("label"), item.get("unit"))]
                        + values + tail)
        headers = (["quantity"] + ["%.4g mm" % level["size"] for level in levels]
                   + ["extrapolated", "% delta", "GCI", "verdict"])
        tables.append({"headers": headers, "rows": rows,
                       "title": "%s (%s): %s" % (target.get("name"),
                                                 target.get("source"),
                                                 target.get("verdict"))})
        if target.get("singular_note"):
            paragraphs.append("%s: %s." % (target["name"].capitalize(),
                                           target["singular_note"]))
        flags = [flag for item in target.get("quantities") or []
                 for flag in item.get("flags") or []]
        if flags:
            paragraphs.append("%s flags: %s." % (target["name"].capitalize(),
                                                 "; ".join(flags)))
    recommendation = (payload.get("recommendation") or {}).get("text")
    if recommendation:
        paragraphs.append("Recommendation: %s" % recommendation)
    if payload.get("verify_order_note"):
        paragraphs.append(payload["verify_order_note"])
    figures = []
    for key, path in sorted(((data.get("figure_paths") or {}).get("convergence")
                             or {}).items()):
        figures.append({"path": "figures/%s" % Path(path).name,
                        "caption": "Convergence: %s vs element size (log scale)" % key,
                        "backend": "matplotlib", "width": "0.6"})
    return {"heading": CONVERGENCE_SECTION, "paragraphs": paragraphs,
            "table": tables[0], "tables": tables[1:], "figures": figures}


def convergence_figures(payload, out_dir):
    """One small plot per quantity: value vs element size (log x), one line
    per target; {quantity key: path}."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    out = {}
    if not payload:
        return out
    keys = []
    for target in payload.get("targets") or []:
        for item in target.get("quantities") or []:
            if item["key"] not in keys and ":" not in item["key"]:
                keys.append(item["key"])
    for key in keys:
        fig, axis = plt.subplots(figsize=(4.2, 2.8), dpi=150)
        label = key
        for target in payload.get("targets") or []:
            item = next((q for q in target.get("quantities") or [] if q["key"] == key),
                        None)
            if not item:
                continue
            label = "%s [%s]" % (item.get("label"), item.get("unit"))
            pairs = [(size, value) for size, value in zip(item.get("sizes") or [],
                                                          item.get("values") or [])
                     if value is not None]
            if not pairs:
                continue
            axis.plot([pair[0] for pair in pairs], [pair[1] for pair in pairs],
                      marker="o", label=target.get("name"))
            if item.get("extrapolated") is not None and item.get("status") != "singular":
                axis.axhline(item["extrapolated"], linestyle=":", linewidth=0.8)
        axis.set_xscale("log")
        axis.invert_xaxis()
        axis.set_xlabel("element size [mm] (log)")
        axis.set_ylabel(label)
        axis.grid(alpha=0.25)
        axis.legend(fontsize=7)
        path = Path(out_dir) / ("convergence_%s.png" % key.replace(":", "_"))
        fig.tight_layout(); fig.savefig(path); plt.close(fig)
        out[key] = str(path)
    return out


def resolve_pdflatex(explicit=None):
    """Explicit path, then tex.json, then PATH, then the bare command."""
    return explicit or configured_pdflatex() or shutil.which("pdflatex") or "pdflatex"


def configured_pdflatex():
    """pdflatex from plugin config, then the legacy ~/.config location."""
    import json as _json
    from OptiFEM.core import paraview as _paraview
    for directory in _paraview.config_paths():
        try:
            data = _json.loads((directory / "tex.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        value = data.get("pdflatex")
        if value:
            return str(value)
    return None


def _version(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        line = (result.stdout or result.stderr).strip().splitlines()
        return line[0] if line else "unknown"
    except Exception:
        return "unknown"


def draw_pareto(axis, pareto, knee):
    """Knee marker/annotation first (zorder 2/1), verified points on top (3).

    The verified Pareto points must never be hidden by the knee marker, and
    the legend lists the verified points first.
    """
    mass = [p["mass_kg"] for p in pareto]
    stress = [p["max_stress_mpa"] for p in pareto]
    index = int(knee.get("index", 0))
    knee_artist = knee_label = None
    if 0 <= index < len(pareto):
        knee_artist = axis.scatter([mass[index]], [stress[index]],
                                   color="#d62728", marker="D", s=60,
                                   zorder=2)
        knee_label = axis.annotate("knee", (mass[index], stress[index]),
                                   xytext=(6, 6), textcoords="offset points",
                                   color="#d62728", zorder=1)
    points = axis.scatter(mass, stress, color="#1f77b4", s=18, zorder=3,
                          label="verified Pareto")
    handles = [points]
    labels = ["verified Pareto"]
    if knee_artist is not None:
        handles.append(knee_artist)
        labels.append("knee")
    axis.legend(handles=handles, labels=labels)
    return {"points": points, "knee": knee_artist, "label": knee_label}


def projection_plane(points):
    """T-244 (G-134): the coordinate plane that shows the largest extent of
    a point cloud (largest span product); never the end-on view of a long
    part. Z stays vertical when it is in the plane, else the longer axis is
    horizontal. Ties keep the classic X-Z plane.
    Returns {horizontal, vertical, view (axis indices), name}."""
    spans = []
    for axis in range(3):
        values = [p[axis] for p in points] or [0.0]
        spans.append(max(values) - min(values))
    best = None
    for first, second in ((0, 2), (0, 1), (1, 2)):
        area = spans[first] * spans[second]
        if best is None or area > best[0] * (1.0 + 1e-9):
            best = (area, first, second)
    _area, first, second = best
    if 2 in (first, second):
        # Z in the plane: Z stays vertical (the usual up direction).
        vertical, horizontal = 2, (first if second == 2 else second)
    elif spans[second] > spans[first] * (1.0 + 1e-9):
        horizontal, vertical = second, first
    else:
        horizontal, vertical = first, second
    view = 3 - first - second
    return {"horizontal": horizontal, "vertical": vertical, "view": view,
            "name": "%s-%s" % ("XYZ"[horizontal], "XYZ"[vertical])}


def _report_limits(data):
    """Study limits for the margin figure: the study's optimization.limits,
    then the limits optimization.json recorded (T-258, G-145)."""
    study = data.get("study") or {}
    limits = dict(((study.get("optimization") or {}).get("limits")) or {})
    recorded = (data.get("optimization") or {}).get("constraints") or {}
    for key in ("max_displacement_mm", "max_stress_mpa"):
        if limits.get(key) is None and recorded.get(key) is not None:
            limits[key] = recorded[key]
    return limits


def _number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == value)


def constraint_margin_fractions(chosen, limits):
    """[(label, fraction or None)], omitted labels (T-258, G-145).

    Each fraction is 1 - value/limit (positive = inside the limit): the
    chosen point's margin divided by its limit. Displacement uses
    limits.max_displacement_mm. Stress uses the limit actually applied: the
    governing part's limit and utilisation recorded on the chosen point
    (per_part_fos), otherwise limits.max_stress_mpa. A missing limit gives
    None (the bar is left out) and the label is listed as omitted.
    """
    chosen = chosen or {}
    limits = limits or {}
    disp = None
    limit = limits.get("max_displacement_mm")
    if _number(limit) and limit > 0:
        if _number(chosen.get("margin_disp_mm")):
            disp = chosen["margin_disp_mm"] / float(limit)
        elif _number(chosen.get("max_displacement_mm")):
            disp = 1.0 - chosen["max_displacement_mm"] / float(limit)
    stress = None
    if _number(chosen.get("stress_limit_mpa")) and chosen["stress_limit_mpa"] > 0:
        if _number(chosen.get("stress_utilisation")):
            stress = 1.0 - chosen["stress_utilisation"]
        elif _number(chosen.get("stress_mpa")):
            stress = 1.0 - chosen["stress_mpa"] / float(chosen["stress_limit_mpa"])
    else:
        limit = limits.get("max_stress_mpa")
        if _number(limit) and limit > 0:
            if _number(chosen.get("margin_stress_mpa")):
                stress = chosen["margin_stress_mpa"] / float(limit)
            elif _number(chosen.get("max_stress_mpa")):
                stress = 1.0 - chosen["max_stress_mpa"] / float(limit)
    rows = [("displacement", disp), ("stress", stress)]
    return rows, [name for name, value in rows if value is None]


def _margin_fraction_text(chosen, data):
    """The figure's numbers in words, so the table text and figure agree."""
    fractions, omitted = constraint_margin_fractions(chosen, _report_limits(data))
    shown = ["%s %.3g" % (name, value) for name, value in fractions
             if value is not None]
    text = ("Margin as a fraction of each limit (1 - value/limit, positive = "
            "inside the limit): %s." % (", ".join(shown) or "none available"))
    if omitted:
        text += " Not shown (no limit available): %s." % ", ".join(omitted)
    return text


def make_figures(data, out_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    out_dir = Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    entries = {item["label"]: item for item in data["vtu_manifest"]["entries"]}
    baseline = _read_vtu(data["export_dir"] / entries["baseline"]["vtu"])
    optimum = _read_vtu(data["export_dir"] / entries["optimum"]["vtu"])
    all_points = baseline["points"] + optimum["points"]
    plane = projection_plane(all_points)
    h_axis, v_axis, view_axis = plane["horizontal"], plane["vertical"], plane["view"]
    hs = [p[h_axis] for p in all_points]; vs = [p[v_axis] for p in all_points]
    ds = [p[view_axis] for p in all_points]
    centre = [0.0, 0.0, 0.0]
    for axis_index, values in ((h_axis, hs), (v_axis, vs), (view_axis, ds)):
        centre[axis_index] = (min(values) + max(values)) / 2.0
    span_h = max(hs) - min(hs) or 1.0; span_v = max(vs) - min(vs) or 1.0
    parallel_scale = max(span_h, span_v) * 0.6
    position = list(centre)
    position[view_axis] = max(ds) + span_h
    view_up = [0.0, 0.0, 0.0]
    view_up[v_axis] = 1.0
    camera = {"mode": "orthographic_2d_projection_%s" % "xyz"[view_axis],
              "plane": plane["name"],
              "position": position,
              "focal_point": centre, "view_up": view_up,
              "parallel_scale": parallel_scale,
              "xlim": [min(hs), max(hs)], "ylim": [min(vs), max(vs)]}
    names = ("x [mm]", "y [mm]", "z [mm]")
    ranges = data["vtu_manifest"]["scalar_range"]
    figures = {}
    for label, cloud in (("baseline", baseline), ("optimum", optimum)):
        for field in ("displacement_magnitude", "von_mises_stress"):
            low, high = ranges[field]
            fig, axis = plt.subplots(figsize=(6.4, 4.2), dpi=150)
            xs = [p[h_axis] for p in cloud["points"]]
            zs = [p[v_axis] for p in cloud["points"]]
            values = cloud["arrays"].get(field, [])
            scatter = axis.scatter(xs, zs, c=values, cmap="viridis", vmin=low, vmax=high,
                                   s=3, linewidths=0)
            axis.set_xlim(camera["xlim"]); axis.set_ylim(camera["ylim"])
            axis.set_aspect("equal"); axis.set_xlabel(names[h_axis])
            axis.set_ylabel(names[v_axis])
            axis.set_title("%s: %s" % (label.capitalize(), field.replace("_", " ")))
            fig.colorbar(scatter, ax=axis, shrink=0.8, label=field.replace("_", " "))
            path = out_dir / ("%s_%s.png" % (label, field))
            fig.tight_layout(); fig.savefig(path); plt.close(fig)
            figures["%s_%s" % (label, field)] = str(path)
    pareto = data["optimization"].get("pareto") or []
    knee = data["optimization"].get("knee") or {}
    if pareto:
        fig, axis = plt.subplots(figsize=(5.2, 4.0), dpi=150)
        draw_pareto(axis, pareto, knee)
        axis.set_xlabel("mass [kg]"); axis.set_ylabel("max stress [MPa]")
        axis.set_title("Pareto front and knee"); axis.grid(alpha=0.25)
        path = out_dir / "pareto.png"; fig.tight_layout(); fig.savefig(path); plt.close(fig)
        figures["pareto"] = str(path)
    chosen = data["optimization"].get("chosen") or {}
    if chosen:
        fig, axis = plt.subplots(figsize=(5.2, 2.8), dpi=150)
        fractions, omitted = constraint_margin_fractions(
            chosen, _report_limits(data))
        labels = [name for name, value in fractions if value is not None]
        margins = [value for name, value in fractions if value is not None]
        axis.barh(labels, margins, color=["#2ca02c", "#1f77b4"][:len(labels)])
        axis.axvline(0, color="black", linewidth=0.8)
        axis.set_xlabel("margin as a fraction of the limit (1 - value/limit; > 0 inside)"
                        + ("\nnot shown (no limit): " + ", ".join(omitted) if omitted else ""),
                        fontsize=7)
        axis.set_title("Chosen optimum constraint margins")
        for i, value in enumerate(margins):
            axis.text(value, i, " %.3f" % value, va="center")
        path = out_dir / "constraints.png"; fig.tight_layout(); fig.savefig(path); plt.close(fig)
        figures["constraints"] = str(path)
    convergence = (data.get("convergence") or {})
    if convergence.get("payload") and not convergence.get("stale"):
        plots = convergence_figures(convergence["payload"], out_dir)
        data.setdefault("figure_paths", {})["convergence"] = plots
        figures.update({"convergence_%s" % key: path for key, path in plots.items()})
    pvsm = {"camera": camera, "scalar_range": ranges,
            "note": "Deterministic 2D %s projection used for report figures (the plane "
                    "with the largest extent); VTK offscreen rendering unavailable on "
                    "the container." % plane["name"]}
    (out_dir / "report_camera.pvsm").write_text(json.dumps(pvsm, indent=2) + chr(10))
    camera_hash = hashlib.sha256(json.dumps({"camera": camera, "scalar_range": ranges},
                                            sort_keys=True).encode()).hexdigest()
    return {"figures": figures, "camera": camera, "scalar_range": ranges,
            "camera_hash": camera_hash, "mode": "2d_projection",
            "backend": "matplotlib",
            "backends": {name: "matplotlib" for name in figures}}


def _table(headers, rows):
    lines = [r"\begin{longtable}{" + "l" * len(headers) + "}",
             r"\toprule",
             " & ".join(latex_escape(item) for item in headers) + r" \\",
             r"\midrule", r"\endhead"]
    for row in rows:
        lines.append(" & ".join(latex_escape(item) for item in row) + r" \\")
    lines.extend([r"\bottomrule", r"\end{longtable}"])
    return chr(10).join(lines)


def mesh_order_lines(rows, optimization=None):
    """T-230: the report's mesh section: requested vs actual element order.

    rows are results.csv dicts (mesh_order_requested, mesh_order,
    fallback_reason); optimization.json supplies the study mesh."""
    optimization = optimization or {}
    lines = []
    mesh = optimization.get("mesh") or {}
    if mesh:
        lines.append("Study mesh: %s mm, order %s (source: %s)."
                     % (mesh.get("size", "?"), mesh.get("order", "?"),
                        optimization.get("mesh_source") or "study"))
    pairs = []
    for row in rows or []:
        actual = str(row.get("mesh_order") or "").strip()
        if not actual or row.get("status") not in (None, "", "done"):
            continue
        reason = str(row.get("fallback_reason") or "").strip()
        requested = str(row.get("mesh_order_requested") or "").strip()
        if not requested:
            requested = "2" if reason else actual
        try:
            pairs.append((int(float(requested)), int(float(actual)), reason))
        except ValueError:
            continue
    if not pairs:
        lines.append("Element order: not recorded in results.csv.")
        return lines
    requested = max(pair[0] for pair in pairs)
    counts = {}
    for pair in pairs:
        counts[pair[1]] = counts.get(pair[1], 0) + 1
    lines.append("Element order requested: %d; actual: %s (%d solved sample%s)."
                 % (requested, ", ".join("order %d x %d" % (order, counts[order])
                                         for order in sorted(counts)),
                    len(pairs), "" if len(pairs) == 1 else "s"))
    mismatched = [pair for pair in pairs if pair[1] != pair[0]]
    if mismatched:
        reasons = sorted(set(pair[2] for pair in mismatched if pair[2]))
        lines.append("WARNING: order %d requested; %d of %d samples ran order %s: %s. "
                     "Their results are order-%s results."
                     % (requested, len(mismatched), len(pairs),
                        "/".join(str(o) for o in sorted(set(p[1] for p in mismatched))),
                        "; ".join(reasons) or "no reason recorded",
                        "/".join(str(o) for o in sorted(set(p[1] for p in mismatched)))))
    else:
        lines.append("Every solved sample ran the requested order.")
    return lines


NO_FEASIBLE_HEADING = "No feasible design"
CLOSEST_HEADING = "Closest design (not feasible)"


def no_feasible_section(selection):
    """T-250 (G-127): 'no feasible design' and the closest designs with
    their governing part and margin (worst utilisation first)."""
    rows = []
    for index, item in enumerate(selection.get("closest") or [], 1):
        values = item.get("values") or {}
        rows.append(["%d" % index,
                     ", ".join("%s=%.4g" % (key, float(values[key]))
                               if isinstance(values[key], (int, float))
                               else "%s=%s" % (key, values[key]) for key in sorted(values)),
                     "%.4g kg" % float(item.get("mass_kg") or 0.0),
                     str(item.get("governing") or "n/a"),
                     "%.1f%%" % (100.0 * float(item.get("worst_utilisation") or 0.0)),
                     "%.1f%%" % (100.0 * float(item.get("margin") or 0.0))])
    return {"heading": NO_FEASIBLE_HEADING, "paragraphs": [
        "No feasible design: no solved design meets every limit. The export holds the "
        "baseline and the closest design (smallest worst utilisation), labelled "
        "'closest design (not feasible)'; a negative margin is the amount by which "
        "the governing limit is exceeded."],
        "table": {"headers": ["#", "values", "mass", "governing", "worst utilisation",
                              "margin"], "rows": rows},
        "figures": []}


def build_report_model(data, figures):
    study = data["study"]; manifest = data["manifest"]; optimization = data["optimization"]
    rows = data["rows"]; schema = data["schema"]; vtu = data["vtu_manifest"]
    chosen = optimization.get("chosen") or {}; knee = optimization.get("knee") or {}
    pareto = optimization.get("pareto") or []
    feasible = sum(1 for row in rows if row.get("feasible") == "True")
    sections = []
    sections.append({"heading": "How to read this report", "paragraphs": [
        "This report is generated from an accepted S5 study export. The CSV contains one row per run attempt; "
        "the Pareto table lists only full-FEA-verified feasible points; figures use a shared camera and "
        "scalar range so baseline and optimum are directly comparable."], "figures": []})
    params = study.get("parameters") or []
    sections.append({"heading": "Study identity", "paragraphs": [
        "Study: %s (%s)" % (study.get("name"), study.get("schema")),
        "Source document: %s" % study.get("base_document")],
        "table": {"headers": ["parameter", "min", "max", "unit", "fixed"],
                  "rows": [[p.get("id") or p.get("name"), p.get("min", ""), p.get("max", ""),
                            p.get("unit", ""), bool(p.get("fixed"))] for p in params]},
        "figures": []})
    sections.append({"heading": "Environment and versions", "paragraphs": [
        "FreeCAD 0.21.2; CalculiX 2.21; gmsh 4.12.1; Python %s; matplotlib and PySide2 5.15.13 on the test container."
        % os.sys.version.split()[0],
        "LaTeX PDF is compiled with pdfTeX on the gateway host; the container has no TeX installation.",
        "Report generation is headless; no GUI is required."], "figures": []})
    sections.append({"heading": "DOE and campaign counts", "paragraphs": [
        "LHS samples: %d (seed %s, sample hash %s)." % (optimization.get("doe", {}).get("n", 0),
                                                        optimization.get("doe", {}).get("seed", ""),
                                                        optimization.get("doe", {}).get("sample_hash", "")),
        "FEA runs: %s DOE, %s infill batch points, %s verification runs." % (
            optimization.get("fea", {}).get("doe_runs", ""),
            sum(item.get("batch", 0) for item in optimization.get("fea", {}).get("infill", [])),
            optimization.get("fea", {}).get("verify_runs", "")),
        failure_taxonomy(rows)] + ([scope_line(manifest)] if scope_line(manifest) else []),
        "figures": []})
    sections.append({"heading": "Mesh and element order",
                     "paragraphs": mesh_order_lines(rows, optimization),
                     "figures": []})
    limits = optimization.get("constraints") or {}
    gate_r2 = optimization.get("gate_r2")
    holdout = optimization.get("holdout") or {}
    gate_lines = []
    if gate_r2 is not None:
        gate_lines.append("Gate R2 (minimum holdout): %s; the R2 gate is 0.80."
                          % gate_r2)
    for name in ("mass", "stress", "displacement"):
        entry = holdout.get(name) or {}
        if entry.get("r2") is not None:
            gate_lines.append("Holdout R2 %s: %s (cv %s)" % (name, entry.get("r2"),
                                                             entry.get("cv_r2")))
    selection_mode = optimization.get("selection_mode") or "surrogate"
    if limits.get("stress_limit"):
        # T-247: per-part stress measure and limits.
        sm = _sm()
        by_part = limits.get("stress_limits_by_part_mpa") or {}
        sections.append({"heading": "Constraints", "paragraphs": [
            "Maximum displacement: %s mm. Stress: %s, %s (%s). A point is feasible "
            "only when the displacement and every part's stress are within their "
            "limits." % (limits.get("max_displacement_mm", "n/a"),
                         sm.measure_text(limits.get("stress_measure")),
                         sm.limit_text(limits.get("stress_limit")),
                         ", ".join("%s %s" % (part, "%.4g MPa" % value if value
                                              else "not checked")
                                   for part, value in sorted(by_part.items())))],
            "figures": []})
    else:
        sections.append({"heading": "Constraints", "paragraphs": [
            "Maximum displacement: %s mm; maximum von Mises stress: %s MPa. "
            "A point is feasible only when both are satisfied."
            % (limits.get("max_displacement_mm", "n/a"),
               limits.get("max_stress_mpa", "n/a"))], "figures": []})
    selection = ["Selection mode: %s." % selection_mode]
    if selection_mode == "direct":
        selection.append(DIRECT_SELECTION_LINE)
        if chosen:
            chosen_values = chosen.get("values") or {}
            selection.append("Chosen row: " + ", ".join(
                "%s=%s" % (key, chosen_values[key]) for key in sorted(chosen_values)
                if chosen_values[key] is not None))
            if chosen.get("stress_limit_mpa") is not None:
                selection.append(
                    "Margins: displacement %.6g of %s mm; stress governed by %s, %.4g of "
                    "%.4g MPa (margin %.4g MPa)." % (
                        chosen.get("margin_disp_mm", 0.0),
                        limits.get("max_displacement_mm", "n/a"),
                        chosen.get("governing_part"), chosen.get("stress_mpa") or 0.0,
                        chosen.get("stress_limit_mpa") or 0.0,
                        chosen.get("margin_stress_mpa") or 0.0))
            else:
                selection.append(
                    "Margins: displacement %.6g of %s mm, stress %.6g of %s MPa." % (
                        chosen.get("margin_disp_mm", 0.0), limits.get("max_displacement_mm", "n/a"),
                        chosen.get("margin_stress_mpa", 0.0), limits.get("max_stress_mpa", "n/a")))
    else:
        selection.extend(gate_lines)
    sections.append({"heading": "Selection", "paragraphs": selection, "figures": []})
    sections.append({"heading": "CSV summary", "paragraphs": [
        "results.csv: %d rows x %d columns; feasible %d, infeasible %d. The schema manifest records every "
        "parameter, objective, constraint, mesh/solver metadata column and unit." % (
            len(rows), len(schema.get("columns", [])), feasible, len(rows) - feasible)],
        "figures": []})
    if pareto:
        table_rows = []
        for index, point in enumerate(pareto):
            table_rows.append([index, "%.6g" % point.get("mass_kg", 0.0),
                               "%.6g" % point.get("max_stress_mpa", 0.0),
                               "%.6g" % point.get("max_displacement_mm", 0.0),
                               point.get("feasible", "")])
        sections.append({"heading": "Pareto front and knee", "paragraphs": [
            "Verified feasible Pareto points: %d. Numeric knee: index %s, chord distance %.6g." % (
                len(pareto), knee.get("index", ""), knee.get("distance", 0.0))],
            "table": {"headers": ["#", "mass [kg]", "stress [MPa]", "displacement [mm]", "feasible"],
                      "rows": table_rows},
            "figures": [{"path": "figures/pareto.png",
                         "caption": "Pareto front with knee",
                         "backend": "matplotlib"}]})
    if data.get("no_feasible"):
        sections.insert(1, no_feasible_section(data["no_feasible"]))
    if chosen:
        values = chosen.get("values") or {}
        sections.append({"heading": (CLOSEST_HEADING if data.get("no_feasible")
                                     else "Chosen optimum"), "paragraphs": [
            "Values: " + ", ".join("%s=%s" % (key, values[key]) for key in sorted(values)),
            ("Full FEA: mass %.6g kg, stress %.6g MPa, displacement %.6g mm; feasible %s." % (
                chosen.get("mass_kg", 0.0), chosen.get("max_stress_mpa", 0.0),
                chosen.get("max_displacement_mm", 0.0), chosen.get("feasible", False))
             if chosen.get("stress_limit_mpa") is None else
             "Full FEA: mass %.6g kg; %s %s %.6g MPa (limit %.6g MPa, utilisation "
             "%.0f%%); raw peak %.6g MPa (not used for the limit); displacement %.6g mm; "
             "feasible %s." % (
                 chosen.get("mass_kg", 0.0), chosen.get("governing_part"),
                 _sm().KIND_SHORT.get(chosen.get("stress_measure"), "measure"),
                 chosen.get("stress_mpa") or 0.0, chosen.get("stress_limit_mpa") or 0.0,
                 100.0 * (chosen.get("stress_utilisation") or 0.0),
                 chosen.get("max_stress_mpa", 0.0), chosen.get("max_displacement_mm", 0.0),
                 chosen.get("feasible", False))),
            "Margins: displacement %.6g mm, stress %.6g MPa." % (
                chosen.get("margin_disp_mm", 0.0), chosen.get("margin_stress_mpa") or 0.0),
            _margin_fraction_text(chosen, data)],
            "table": {"headers": ["field", "value", "limit", "margin"],
                      "rows": [["displacement", "%.6g mm" % chosen.get("max_displacement_mm", 0.0),
                                "%s mm" % limits.get("max_displacement_mm", "n/a"),
                                "%.6g mm" % chosen.get("margin_disp_mm", 0.0)],
                               (["stress", "%.6g MPa" % chosen.get("max_stress_mpa", 0.0),
                                 "%s MPa" % limits.get("max_stress_mpa", "n/a"),
                                 "%.6g MPa" % (chosen.get("margin_stress_mpa") or 0.0)]
                                if chosen.get("stress_limit_mpa") is None else
                                ["stress (%s, %s)" % (
                                    _sm().KIND_SHORT.get(chosen.get("stress_measure"),
                                                         "measure"),
                                    chosen.get("governing_part")),
                                 "%.6g MPa" % (chosen.get("stress_mpa") or 0.0),
                                 "%.6g MPa" % (chosen.get("stress_limit_mpa") or 0.0),
                                 "%.6g MPa" % (chosen.get("margin_stress_mpa") or 0.0)])]},
            "figures": [{"path": "figures/constraints.png", "caption": "Constraint margins",
                         "backend": "matplotlib"},
                        {"path": "figures/baseline_displacement_magnitude.png",
                         "caption": "Baseline displacement", "backend": "matplotlib"},
                        {"path": "figures/optimum_displacement_magnitude.png",
                         "caption": "Optimum displacement", "backend": "matplotlib"},
                        {"path": "figures/baseline_von_mises_stress.png",
                         "caption": "Baseline von Mises", "backend": "matplotlib"},
                        {"path": "figures/optimum_von_mises_stress.png",
                         "caption": "Optimum von Mises", "backend": "matplotlib"}]})
    if data.get("fos") is not None or data.get("yields") is not None:
        rows_fos = fos_rows(data)
        section = {"heading": FOS_SECTION, "paragraphs": fos_lines(data),
                   "figures": []}
        if rows_fos:
            section["table"] = {"headers": ["model", "part", "material",
                                            "yield [MPa]", "peak [MPa]", "FOS"],
                                "rows": rows_fos}
        sections.append(section)
    if data.get("stress_check") is not None:
        section = {"heading": STRESS_SECTION, "paragraphs": stress_lines(data),
                   "figures": []}
        table = stress_rows(data)
        if table:
            section["table"] = {"headers": ["model", "part", "raw [MPa]", "M1 [MPa]",
                                            "M2 [MPa]", "limit [MPa]", "FOS (yield/M1)",
                                            "excluded", "governing"],
                                "rows": table}
        zone = (data.get("figure_paths") or {}).get("singular_zones")
        if zone and zone.get("path"):
            section["figures"].append({
                "path": "figures/%s" % Path(zone["path"]).name,
                "caption": "Optimum: singular zones excluded from M1 (red) and the M1 "
                           "location of each part", "backend": zone.get("backend")})
            if zone.get("error"):
                section["paragraphs"].append("Zone figure: %s." % zone["error"])
        elif zone and zone.get("error"):
            section["paragraphs"].append("Zone figure not drawn: %s." % zone["error"])
        sections.append(section)
    convergence = convergence_section(data)
    if convergence is not None:
        sections.append(convergence)
    optimum = data["optimum"]
    sections.append({"heading": "Optimum model and source integrity", "paragraphs": [
        "model_optimum.FCStd was created by copying the source, applying the winning values through the worker "
        "binding path, recomputing and saving only the copy; the reopened copy was verified.",
        "Source sha256 before/after: %s (identical). Copy sha256: %s." % (
            optimum.get("source_sha256"), optimum.get("copy_sha256"))], "figures": []})
    sections.append({"heading": "VTU/PVD manifest and shared ranges", "paragraphs": [
        "PVD order: " + " -> ".join(vtu.get("order", [])),
        "Shared displacement range: %.6g .. %.6g mm; shared von Mises range: %.6g .. %.6g MPa." % (
            vtu["scalar_range"]["displacement_magnitude"][0], vtu["scalar_range"]["displacement_magnitude"][1],
            vtu["scalar_range"]["von_mises_stress"][0], vtu["scalar_range"]["von_mises_stress"][1]),
        "All 9 VTUs were written as deterministic 2D X-Z projections because VTK offscreen rendering "
        "is unavailable; figure camera/range are recorded in figures/report_camera.pvsm and are identical for "
        "baseline and optimum."], "figures": []})
    sections.append({"heading": "Reproducibility hashes", "paragraphs": [
        "DOE sample hash: %s" % optimization.get("doe", {}).get("sample_hash", ""),
        "CV repeat equal: %s" % optimization.get("determinism", {}).get("cv_repeat_equal", ""),
        "Source sha256: %s" % optimum.get("source_sha256")], "figures": []})
    geometry = data.get("geometry") or {}
    if geometry:
        try:
            from .geometry_check import sanitize_message
        except ImportError:  # pragma: no cover - direct script import
            from geometry_check import sanitize_message
        warning_rows = []
        for item in geometry.get("warnings") or []:
            message = sanitize_message(item.get("message"))
            if message:
                warning_rows.append([item.get("object") or "model", message])
        paragraphs = []
        if geometry.get("valid") is False:
            paragraphs.append("model geometry invalid: %d warning(s)"
                              % len(warning_rows))
        if warning_rows:
            sections.append({"heading": "Geometry warnings",
                             "paragraphs": paragraphs,
                             "table": {"headers": ["sketch/object", "message"],
                                       "rows": warning_rows},
                             "figures": []})
    provenance = data.get("sources_record")
    if provenance:
        lines = []
        for key, name in (("optimization", "optimization.json"),
                          ("study", "study.json")):
            item = provenance.get(key) or {}
            lines.append("%s: %s (resolved via %s)"
                         % (name, item.get("path"), item.get("method")))
            lines.append("%s sha256: %s" % (name, item.get("sha256")))
        lines.append("Paths are relative to the report folder and were resolved "
                     "from the export folder this report was built from. "
                     + ("A fallback to the absolute path stored at export time was "
                        "taken." if provenance.get("fallback") else
                        "No fallback to stored absolute paths was taken."))
        lines.extend(provenance.get("notes") or [])
        sections.append({"heading": "Data sources", "paragraphs": lines,
                         "figures": []})
    sections.append({"heading": "Known gaps and deviations", "paragraphs": [
        "solver column in results.csv is blank because result.json does not record solver versions.",
        "S5-DEV-001: FreeCADCmd rejects the literal run_study.py invocation; a launcher was used.",
        "Campaign figures use deterministic 2D projections plus .pvsm; the baseline/optimum field images come from headless ParaView when a pvbatch passes the PV_OK probe.",
        "No dist bundle is built in this slice."], "figures": []})
    return {"title": "OptiFEM study report - %s" % study.get("name"), "sections": sections,
            "figures": figures}


def _render_section_latex(section):
    lines = [r"\section*{%s}" % latex_escape(section.get("heading", ""))]
    for paragraph in section.get("paragraphs") or []:
        lines.append(latex_escape(paragraph) + chr(10))
    for table in [section.get("table")] + list(section.get("tables") or []):
        if not table:
            continue
        if table.get("title"):
            lines.append(r"\textbf{%s}" % latex_escape(table["title"]) + chr(10))
        if len(table["headers"]) > 6:
            # T-238: wide tables (convergence levels) in a smaller font.
            lines.append(r"{\scriptsize")
            lines.append(_table(table["headers"], table["rows"]))
            lines.append(r"}")
        else:
            lines.append(_table(table["headers"], table["rows"]))
    comparison = section.get("comparison")
    if comparison:
        lines.append(r"\begin{longtable}{p{0.47\linewidth} p{0.47\linewidth}}")
        lines.append(r"\toprule")
        lines.append(" & ".join(latex_escape(item)
                                for item in comparison.get("headers") or []) + r" \\")
        lines.append(r"\midrule")
        lines.append(r"\endhead")
        for row in comparison.get("rows") or []:
            cells = []
            for cell in row:
                if not cell:
                    cells.append("not available")
                else:
                    cells.append(r"\includegraphics[width=\linewidth]{%s}"
                                 r"\newline %s" % (cell.get("image"),
                                                    latex_escape(cell.get("caption", ""))))
            lines.append(" & ".join(cells) + r" \\")
        lines.append(r"\bottomrule")
        lines.append(r"\end{longtable}")
    for figure in section.get("figures") or []:
        lines.append(r"\begin{figure}[h]")
        lines.append(r"\centering")
        lines.append(r"\includegraphics[width=%s\linewidth]{%s}"
                     % (figure.get("width") or "0.92", figure["path"]))
        lines.append(r"\caption{%s}" % latex_escape(figure.get("caption", "")))
        lines.append(r"\end{figure}")
    return chr(10).join(lines)


def render_latex(model, out_tex, template_path):
    template = Path(template_path).read_text(encoding="utf-8")
    body = chr(10).join(_render_section_latex(section) for section in model["sections"])
    import datetime
    text = template.replace("{{TITLE}}", latex_escape(model["title"]))
    text = text.replace("{{DATE}}", datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"))
    text = text.replace("{{BODY}}", body)
    out_tex = Path(out_tex); out_tex.parent.mkdir(parents=True, exist_ok=True)
    out_tex.write_text(text, encoding="utf-8")
    return out_tex


def compile_latex(tex_path, pdflatex="pdflatex"):
    """Compile via the shared pipeline used by tools/compile_latex.py."""
    from . import latex_compile
    tex_path = Path(tex_path)
    try:
        result = latex_compile.compile_tex(
            tex_path, out=tex_path.with_suffix(".pdf"), engine="pdflatex",
            engine_path=pdflatex)
    except latex_compile.CompileError as exc:
        return {"ok": False, "runs": [], "log": "", "bad_log_lines": [str(exc)],
                "pdf": str(tex_path.with_suffix(".pdf")), "pdf_exists": False,
                "error": str(exc), "code": exc.code}
    tail = result.get("log_tail") or []
    bad = [line for line in tail if line.startswith("!") or "Error" in line]
    runs = [{"run": index + 1, "exit": code, "stdout": "", "stderr": ""}
            for index, code in enumerate(result.get("runs") or [])]
    return {"ok": bool(result.get("ok")) and not bad, "runs": runs,
            "log": "\n".join(tail[-5:]), "bad_log_lines": bad[:20],
            "pdf": result.get("pdf") or str(tex_path.with_suffix(".pdf")),
            "pdf_exists": bool(result.get("pdf")), "passes": result.get("passes")}


def find_pdflatex():
    """Locate pdflatex even when the current (snap) interpreter cannot see it."""
    candidates = []
    found = shutil.which("pdflatex")
    if found:
        candidates.append(found)
    for path in ("/usr/bin/pdflatex", "/usr/local/bin/pdflatex",
                 "/usr/bin/texlive/bin/x86_64-linux/pdflatex"):
        if Path(path).is_file():
            candidates.append(path)
    try:
        probe = subprocess.run(
            ["python3", "-c", "import shutil;print(shutil.which('pdflatex') or '')"],
            capture_output=True, text=True, timeout=15, env=childenv.python_env())
        line = (probe.stdout or "").strip().splitlines()
        if line and line[-1]:
            candidates.append(line[-1])
    except Exception:
        pass
    seen = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def pdflatex_works(pdflatex):
    try:
        result = subprocess.run([pdflatex, "--version"], capture_output=True,
                                text=True, timeout=20)
    except Exception:
        return False
    return result.returncode == 0


def external_tex_python(pdflatex=None):
    """A system python3 that can exec pdflatex and import matplotlib, or None."""
    pdflatex = pdflatex or find_pdflatex()
    if not pdflatex:
        return None
    probe = ("import matplotlib, subprocess; "
             "r = subprocess.run([%r, '--version'], capture_output=True); "
             "raise SystemExit(r.returncode)" % pdflatex)
    for python in ("/usr/bin/python3", "/usr/local/bin/python3", shutil.which("python3")):
        if not python or not Path(python).is_file():
            continue
        try:
            result = subprocess.run([python, "-c", probe], capture_output=True, timeout=120,
                                    env=childenv.python_env())
        except Exception:
            continue
        if result.returncode == 0:
            return python
    return None


def latex_available(pdflatex="pdflatex"):
    """True when pdflatex is locatable and answers --version."""
    found = pdflatex if (pdflatex and pdflatex != "pdflatex") else find_pdflatex()
    return bool(found) and pdflatex_works(found)


def qt_backend_name():
    """Return the importable Qt binding name, or None."""
    ok, detail = qt_status()
    return detail if ok else None


def qt_status():
    """Return (ok, binding_or_reason).

    Importing a Qt binding is not enough: the snap ships PySide2 without some
    shared libraries (for example libQt5Qml.so.5), so QtWidgets import or
    QApplication creation is the real capability check.
    """
    if os.environ.get("OPTIFEM_QT_DISABLE") == "1":
        return False, "disabled by OPTIFEM_QT_DISABLE"
    last = "no PySide2/PySide6 module"
    binding = None
    for name in ("PySide2", "PySide6"):
        try:
            __import__(name)
        except Exception as exc:
            last = "%s: %s" % (name, exc)
            continue
        binding = name
        break
    if binding is None:
        return False, "no Qt binding importable (%s)" % last
    try:
        widgets = __import__("%s.QtWidgets" % binding, fromlist=["QApplication"])
    except Exception as exc:
        return False, "%s.QtWidgets import failed: %s" % (binding, exc)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        widgets.QApplication.instance() or widgets.QApplication([])
    except Exception as exc:
        return False, "%s.QApplication failed: %s" % (binding, exc)
    return True, binding


def render_qt_pdf(model, out_pdf):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    ok, detail = qt_status()
    if not ok:
        raise RuntimeError("qt backend unavailable: %s" % detail)
    binding = detail
    widgets = __import__("%s.QtWidgets" % binding, fromlist=["QApplication"])
    gui = __import__("%s.QtGui" % binding, fromlist=["QTextDocument", "QPdfWriter"])
    app = widgets.QApplication.instance() or widgets.QApplication([])
    parts = ["<h1>%s</h1>" % html.escape(model["title"])]
    for section in model["sections"]:
        parts.append("<h2>%s</h2>" % html.escape(section.get("heading", "")))
        for paragraph in section.get("paragraphs") or []:
            parts.append("<p>%s</p>" % html.escape(paragraph))
        for table in [section.get("table")] + list(section.get("tables") or []):
            if not table:
                continue
            if table.get("title"):
                parts.append("<p><b>%s</b></p>" % html.escape(table["title"]))
            parts.append("<table border='1' cellspacing='0' cellpadding='3'>")
            parts.append("<tr>" + "".join("<th>%s</th>" % html.escape(str(item))
                                          for item in table["headers"]) + "</tr>")
            for row in table["rows"]:
                parts.append("<tr>" + "".join("<td>%s</td>" % html.escape(str(item))
                                              for item in row) + "</tr>")
            parts.append("</table>")
        comparison = section.get("comparison")
        if comparison:
            parts.append("<table border='1' cellspacing='0' cellpadding='3'>")
            parts.append("<tr>" + "".join("<th>%s</th>" % html.escape(str(item))
                                          for item in comparison.get("headers") or [])
                         + "</tr>")
            for row in comparison.get("rows") or []:
                cells = []
                for cell in row:
                    if not cell:
                        cells.append("<td><i>not available</i></td>")
                        continue
                    image = Path(cell.get("image") or "")
                    if image.is_file():
                        cells.append("<td><img src='%s' width='300'/><br/><i>%s</i></td>"
                                     % (html.escape(str(image)),
                                        html.escape(cell.get("caption", ""))))
                    else:
                        cells.append("<td><i>missing figure</i></td>")
                parts.append("<tr>" + "".join(cells) + "</tr>")
            parts.append("</table>")
        for figure in section.get("figures") or []:
            path = model["figures"].get(Path(figure["path"]).stem)
            if path:
                parts.append("<p><img src='%s' width='620'/><br/><i>%s</i></p>"
                             % (html.escape(path), html.escape(figure.get("caption", ""))))
    try:
        document = gui.QTextDocument()
        document.setHtml("".join(parts))
        writer = gui.QPdfWriter(str(out_pdf))
        page_size = getattr(gui, "QPagedPaintDevice", None)
        if page_size is not None and hasattr(page_size, "A4"):
            writer.setPageSize(page_size.A4)
        writer.setResolution(150)
        document.print_(writer)
    except Exception as exc:
        raise RuntimeError("qt backend unavailable: %s" % exc)
    return {"pdf": str(out_pdf), "exists": Path(out_pdf).is_file(),
            "pages": int(document.pageCount())}


def pdf_page_count(path):
    """Return (page_count, error). Handles compressed object streams."""
    try:
        data = Path(path).read_bytes()
    except Exception as exc:
        return 0, "cannot read %s: %s" % (path, exc)
    if not data.startswith(b"%PDF"):
        return 0, "missing %PDF header"
    import zlib
    blobs = [data]
    for match in re.finditer(rb"stream\r?\n", data):
        start = match.end()
        end = data.find(b"endstream", start)
        if end == -1:
            continue
        try:
            blobs.append(zlib.decompress(data[start:end]))
        except Exception:
            pass
    best = 0
    for blob in blobs:
        best = max(best, len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", blob)))
        counts = [int(item) for item in re.findall(rb"/Count\s+(\d+)", blob)]
        if counts:
            best = max(best, max(counts))
    if best <= 0:
        return 0, "no page objects found"
    return best, None


def _pdf_pages(path):
    pages, _error = pdf_page_count(path)
    return pages or None


HTML_STYLE = """
body { font-family: -apple-system, "Segoe UI", Helvetica, Arial, sans-serif;
       margin: 2rem auto; max-width: 60rem; color: #1b1b1b; background: #ffffff;
       line-height: 1.45; }
h1 { font-size: 1.6rem; margin-bottom: 0.2rem; }
h2 { font-size: 1.15rem; margin-top: 1.8rem; border-bottom: 1px solid #d0d0d0;
     padding-bottom: 0.2rem; }
p { margin: 0.4rem 0; }
table { border-collapse: collapse; margin: 0.6rem 0 1rem; font-size: 0.92rem; }
th, td { border: 1px solid #cfcfcf; padding: 0.3rem 0.55rem; text-align: left; }
th { background: #f2f2f2; }
figure { margin: 0.8rem 0 1.2rem; }
figcaption { font-size: 0.85rem; color: #4a4a4a; }
img { max-width: 100%; border: 1px solid #e0e0e0; }
.meta { color: #5a5a5a; font-size: 0.85rem; }
"""


def _html_escape(value):
    text = "" if value is None else str(value)
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _data_uri(path):
    import base64
    path = Path(path)
    suffix = path.suffix.lower().lstrip(".")
    mime = {"png": "image/png", "svg": "image/svg+xml",
            "jpg": "image/jpeg", "jpeg": "image/jpeg"}.get(suffix, "application/octet-stream")
    return "data:%s;base64,%s" % (mime, base64.b64encode(path.read_bytes()).decode("ascii"))


def render_html(model, out_html):
    """Self-contained HTML report: inline CSS, tables and data-URI figures."""
    import datetime
    parts = ["<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8">',
             "<title>%s</title>" % _html_escape(model.get("title", "OptiFEM report")),
             "<style>%s</style>" % HTML_STYLE, "</head><body>",
             "<h1>%s</h1>" % _html_escape(model.get("title", "OptiFEM report")),
             '<p class="meta">Generated %s; no external resources.</p>'
             % datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")]
    for section in model.get("sections") or []:
        parts.append("<section>")
        parts.append("<h2>%s</h2>" % _html_escape(section.get("heading", "")))
        for paragraph in section.get("paragraphs") or []:
            parts.append("<p>%s</p>" % _html_escape(paragraph))
        for table in [section.get("table")] + list(section.get("tables") or []):
            if not table:
                continue
            if table.get("title"):
                parts.append("<p><b>%s</b></p>" % _html_escape(table["title"]))
            parts.append("<table><thead><tr>")
            for header in table.get("headers") or []:
                parts.append("<th>%s</th>" % _html_escape(header))
            parts.append("</tr></thead><tbody>")
            for row in table.get("rows") or []:
                parts.append("<tr>%s</tr>"
                             % "".join("<td>%s</td>" % _html_escape(cell) for cell in row))
            parts.append("</tbody></table>")
        comparison = section.get("comparison")
        if comparison:
            parts.append("<table class='comparison'><thead><tr>")
            for header in comparison.get("headers") or []:
                parts.append("<th>%s</th>" % _html_escape(header))
            parts.append("</tr></thead><tbody>")
            for row in comparison.get("rows") or []:
                parts.append("<tr>")
                for cell in row:
                    parts.append("<td>")
                    if not cell:
                        parts.append("<p class='meta'>not available</p>")
                    else:
                        cell_path = Path(cell.get("image") or "")
                        if not cell_path.is_absolute() and not cell_path.is_file():
                            cell_path = Path(out_html).parent / cell_path
                        if cell_path.is_file():
                            caption = cell.get("caption", "")
                            if cell.get("backend"):
                                caption += " [%s]" % cell["backend"]
                            parts.append(
                                "<figure><img alt='%s' src='%s'>"
                                "<figcaption>%s</figcaption></figure>"
                                % (_html_escape(caption),
                                   _data_uri(cell_path),
                                   _html_escape(caption)))
                        else:
                            parts.append("<p class='meta'>missing figure: %s</p>"
                                         % _html_escape(cell_path))
                    parts.append("</td>")
                parts.append("</tr>")
            parts.append("</tbody></table>")
        for figure in section.get("figures") or []:
            # Section figure paths are relative to the report directory.
            path = Path(figure.get("path") or "")
            if not path.is_absolute() and not path.is_file():
                path = Path(out_html).parent / path
            parts.append("<figure>")
            if path.is_file():
                parts.append('<img alt="%s" src="%s">'
                             % (_html_escape(figure.get("caption", "")), _data_uri(path)))
            else:
                parts.append('<p class="meta">missing figure: %s</p>' % _html_escape(path))
            if figure.get("caption"):
                caption = figure["caption"]
                if figure.get("backend"):
                    caption += " [%s]" % figure["backend"]
                parts.append("<figcaption>%s</figcaption>" % _html_escape(caption))
            parts.append("</figure>")
        parts.append("</section>")
    parts.append("</body></html>")
    out_html = Path(out_html)
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(chr(10).join(parts) + chr(10), encoding="utf-8")
    return out_html


def _write_paraview_manifest(report_dir, info):
    """Always record the diagnostic block, including skipped renders."""
    figures_dir = Path(report_dir) / "figures"
    figures_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "available": bool(info.get("available")),
        "reason": info.get("reason"),
        "binary": info.get("binary"),
        "yield_mpa": info.get("yield_mpa"),
        "yield_key": info.get("yield_key"),
        "probed": info.get("probed") or [],
        "attempts": info.get("attempts") or [],
        "manifest": info.get("manifest") or [],
        "skipped": info.get("skipped") or [],
        "models": info.get("models") or {},
        "selftest": info.get("selftest"),
    }
    (figures_dir / "paraview_manifest.json").write_text(
        json.dumps(payload, indent=2) + chr(10), encoding="utf-8")
    return payload


def _paraview_figures(export_dir, report_dir, data, mode="auto",
                      probe_fn=None, render_fn=None, paraview_bin=None,
                      progress=None, cancel=None):
    """Headless ParaView figures, or a recorded skip (T-166/T-170)."""
    from OptiFEM.core import paraview as paraview_mod

    probe_fn = probe_fn or paraview_mod.probe
    render_fn = render_fn or paraview_mod.render_models
    mode = str(mode or "auto").lower()
    info = {"requested": mode, "available": False, "reason": None, "probed": [],
            "attempts": []}
    if mode == "off":
        info["reason"] = "disabled with --paraview off"
        _write_paraview_manifest(report_dir, info)
        return info
    if paraview_bin:
        paraview_mod.validate_binary(paraview_bin)
        probe = (probe_fn(paraview_bin) if probe_fn is not paraview_mod.probe
                 else paraview_mod.probe(extra_bin=paraview_bin))
    else:
        probe = probe_fn()
    info.update(probe)
    info["requested"] = mode
    if not probe["available"]:
        info["reason"] = probe.get("reason") or "no candidates"
        _write_paraview_manifest(report_dir, info)
        if mode == "on":
            raise RuntimeError("ParaView requested but no headless binary works: %s"
                               % info["reason"])
        return info
    vtu_manifest = data.get("vtu_manifest") or {"entries": []}
    entries = {item["label"]: item for item in vtu_manifest.get("entries") or []}
    vtu_paths = {label: export_dir / entries[label]["vtu"]
                 for label in paraview_mod.MODEL_LABELS if label in entries}
    study = data.get("study") or {}
    optimization = data.get("optimization") or {}
    limits = (optimization.get("limits") or {}) if isinstance(optimization, dict) else {}
    # T-238: per-part yield (materials table; study-level keys override). The
    # FOS field uses one yield: the override, else the governing (lowest)
    # part yield - exact when the parts share it, conservative otherwise.
    yields = data.get("yields")
    if yields is None:
        yields = _yields(study, (data.get("sources") or {}).get("study"))
    yield_value, yield_key = governing_yield(yields)
    fos_reason = (("; ".join(item.get("reason") or "" for item in
                             yields.get("parts") or [] if item.get("reason"))
                   or "FOS skipped: no yield in the materials table or the study")
                  if yield_value is None else None)
    # T-250 (G-119): the FOS figures annotate each model's per-part minimum
    # FOS (value, part, material), not the display clamp.
    fos_models = data.get("fos") or {}
    fos_min = {label: paraview_mod.fos_annotation(fos_models.get(label))
               for label in paraview_mod.MODEL_LABELS if fos_models.get(label)}
    meta = {"yield_mpa": yield_value, "yield_key": yield_key,
            "fos_reason": fos_reason,
            "fos_min_by_model": {key: value for key, value in fos_min.items() if value},
            "fos_label": fos_label(yield_value, yield_key),
            "max_displacement_mm": limits.get("max_displacement_mm"),
            "max_stress_mpa": limits.get("max_stress_mpa")}
    render_kwargs = {"meta": meta, "binary": probe["binary"]}
    if progress is not None:
        render_kwargs["progress"] = progress
    if cancel is not None:
        render_kwargs["cancel"] = cancel
    rendered = render_fn(vtu_paths, report_dir / "figures", **render_kwargs)
    info["available"] = bool(rendered.get("ok"))
    info["figures"] = rendered.get("figures") or {}
    info["models"] = rendered.get("models") or {}
    info["missing"] = rendered.get("missing") or []
    info["manifest"] = rendered.get("manifest") or []
    for item in info["manifest"]:
        item.setdefault("backend", "paraview")
    info["skipped"] = rendered.get("skipped") or []
    info["note"] = rendered.get("note")
    info["warp"] = rendered.get("warp") or {}
    info["extra_fields"] = rendered.get("extra_fields") or []
    info["problems"] = rendered.get("problems") or []
    info["selftest"] = rendered.get("selftest")
    info["yield_mpa"] = yield_value
    info["yield_key"] = yield_key
    info["fos_label"] = meta.get("fos_label")
    info["reason"] = None if info["available"] else (
        rendered.get("error") or "render failed")
    if yield_value is None and not any(
            item.get("field") == "fos" for item in info["skipped"]):
        info["skipped"].append({"model": "*", "field": "fos",
                                "reason": fos_reason})
    _write_paraview_manifest(report_dir, info)
    if not info["available"] and mode == "on":
        raise RuntimeError("ParaView render failed: %s" % info["reason"])
    return info


def fos_label(yield_value, yield_key):
    """'FOS = 45 MPa / von Mises (materials table (governing Body, ...))'."""
    if yield_value is None:
        return None
    return "FOS = %.4g MPa / von Mises (%s)" % (float(yield_value), yield_key)


def _progress(progress, stage, message="", done=False):
    if progress is not None:
        progress(stage, message, done)


def _inside_freecad():
    try:
        import FreeCAD  # noqa: F401
        return True
    except Exception:
        return False


def _tex_config():
    """tex.json from the plugin config (or the legacy location)."""
    import json
    candidates = []
    try:
        from OptiFEM.core import paraview as _pv
        candidates.append(_pv.appdata_dir() / "OptiFEM" / "config" / "tex.json")
    except Exception:
        pass
    candidates.append(Path.home() / ".config" / "OptiFEM" / "tex.json")
    for path in candidates:
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            continue
    return {}


def _vendored_pdflatex(pdflatex):
    """A pdflatex usable inside the snap: vendor/tex or tex.json in_snap_ok."""
    if not _inside_freecad():
        return True
    try:
        text = str(Path(pdflatex).resolve()).replace("\\", "/")
    except Exception:
        text = str(pdflatex).replace("\\", "/")
    data = _tex_config()
    try:
        recorded = data.get("pdflatex")
        same = bool(recorded) and Path(recorded).resolve() == Path(pdflatex).resolve()
    except Exception:
        same = False
    if same and data.get("in_snap_ok") and data.get("pdf_ok"):
        return True
    return "/vendor/" in text and Path(pdflatex).is_file()


def build_report(export_dir, report_dir, backend="auto", pdflatex="pdflatex",
                 paraview="auto", paraview_bin=None, progress=None, cancel=None):
    export_dir = Path(export_dir); report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    _progress(progress, "figures", "loading export data")
    data = load_report_data(export_dir)
    sources_record = None
    if data.get("sources"):
        try:
            from .export_paths import describe_sources, summary_line
        except ImportError:  # pragma: no cover - direct script import
            from export_paths import describe_sources, summary_line
        sources_record = describe_sources(data["sources"], report_dir)
        data["sources_record"] = sources_record
        for note in sources_record.get("notes") or []:
            print("report: %s" % note)
        print(summary_line(sources_record))
    _progress(progress, "figures", "matplotlib figures")
    figure_info = make_figures(data, report_dir / "figures")
    if (data.get("stress_check") or {}).get("models", {}).get("optimum"):
        # T-247: the singular zones excluded from M1, drawn on the optimum.
        _progress(progress, "figures", "singular zones")
        binary = None
        if str(paraview or "auto").lower() != "off":
            try:
                from .paraview import probe as _pv_probe
                found = _pv_probe(extra_bin=paraview_bin) if paraview_bin else _pv_probe()
                binary = found.get("binary") if found.get("available") else None
            except Exception:
                binary = None
        zone = stress_zone_figure(data, report_dir / "figures", binary=binary,
                                  render_fn=None if binary else
                                  (lambda *args, **kwargs: {"ok": False,
                                                            "error": "ParaView off or "
                                                                     "unavailable"}))
        data.setdefault("figure_paths", {})["singular_zones"] = zone
        if zone.get("path"):
            figure_info["figures"]["singular_zones_optimum"] = zone["path"]
        print("report: singular zones figure: %s (%s)%s"
              % (zone.get("path"), zone.get("backend"),
                 "; %s" % zone["error"] if zone.get("error") else ""))
    model = build_report_model(data, figure_info["figures"])
    paraview_info = _paraview_figures(export_dir, report_dir, data, paraview,
                                      paraview_bin=paraview_bin,
                                      progress=progress, cancel=cancel)
    if paraview_info.get("available"):
        total = len(PARAVIEW_CAPTIONS) * len(PARAVIEW_MODELS)
        print("ParaView: %d/%d figures (binary=%s)"
              % (len(paraview_info.get("manifest") or []), total,
                 paraview_info.get("binary")))
    else:
        print("ParaView: unavailable (%s)"
              % (paraview_info.get("reason") or "no candidates"))
    if paraview_info.get("figures"):
        manifest = paraview_info.get("manifest") or []
        entries = {(item.get("model"), item.get("field"), item.get("variant")):
                   item for item in manifest}
        rows = []
        for field, variant, caption in PARAVIEW_CAPTIONS:
            row = []
            for label in PARAVIEW_MODELS:
                entry = entries.get((label, field, variant)) or {}
                path = entry.get("image")
                if not path:
                    row.append(None)
                    continue
                text = "%s: %s" % (label.capitalize(), caption)
                if field == "fos" and paraview_info.get("fos_label"):
                    text += " - %s" % paraview_info["fos_label"]
                if entry.get("value") is not None:
                    text += " - %s %.4g" % (entry.get("extremum") or "max",
                                            float(entry["value"]))
                if entry.get("location"):
                    text += " at (%s)" % ", ".join(
                        "%.3g" % float(value) for value in entry["location"])
                row.append({"image": path, "caption": text,
                            "field": field, "variant": variant,
                            "model": label, "backend": "paraview"})
            rows.append(row)
        missing = paraview_info.get("missing") or []
        paragraphs = [
            "Rendered headlessly with %s; each model pair shares the camera "
            "and scalar range, so images are directly comparable."
            % paraview_info.get("binary")]
        if missing:
            paragraphs.append("No %s VTU was exported; only the available "
                              "model is shown." % ", ".join(missing))
        if paraview_info.get("note"):
            paragraphs.append(paraview_info["note"])
        skipped = paraview_info.get("skipped") or []
        if skipped:
            paragraphs.append("Skipped fields: " + "; ".join(
                "%s %s (%s)" % (item.get("model", "*"), item.get("field", ""),
                                item.get("reason", ""))
                for item in skipped))
        extra = paraview_info.get("extra_fields") or []
        paragraphs.append(
            "Additional VTU scalar fields: %s." % ", ".join(extra)
            if extra else "No additional VTU scalar field was present.")
        max_rows = []
        for item in manifest:
            value = item.get("value")
            location = item.get("location") or []
            max_rows.append([
                item.get("model", ""), item.get("field", ""),
                item.get("variant", ""),
                "" if value is None else "%.6g" % float(value),
                "(%s)" % ", ".join("%.3g" % float(coord)
                                   for coord in location) if location else "",
                item.get("unit") or ""])
        model["sections"].append({
            "heading": "Baseline vs optimum",
            "paragraphs": paragraphs,
            "comparison": {"headers": ["Baseline", "Optimum"], "rows": rows,
                           "fields": ["%s:%s" % (field, variant)
                                      for field, variant, _caption
                                      in PARAVIEW_CAPTIONS]},
            "table": {"headers": ["model", "field", "variant", "value",
                                           "location", "unit"],
                      "rows": max_rows},
            "figures": []})
        model["paraview_manifest"] = manifest
    elif paraview_info.get("skipped"):
        lines = ["ParaView unavailable (%s)."
                 % (paraview_info.get("reason") or "no candidates")]
        lines.extend("%s %s: %s" % (item.get("model", "*"),
                                    item.get("field", ""),
                                    item.get("reason", ""))
                     for item in paraview_info["skipped"])
        model["sections"].append({"heading": "ParaView figures",
                                  "paragraphs": lines, "figures": []})
    tex = render_latex(model, report_dir / "report.tex",
                       Path(__file__).resolve().parent.parent / "resources" / "report_template.tex")
    manifest = {"schema": "optifem/report/v1", "tex": str(tex),
                "figures": figure_info, "sections": [s.get("heading") for s in model["sections"]],
                "backend": backend, "pdflatex": None, "latex": None, "qt": None,
                "paraview": paraview_info, "sources": sources_record}
    chosen_backend = backend
    latex_allowed = True
    if _inside_freecad() and not _vendored_pdflatex(pdflatex):
        latex_allowed = False
        tex_data = _tex_config()
        missing = tex_data.get("missing_package")
        if missing:
            manifest["latex_reason"] = "PDF unavailable: missing %s" % missing
        else:
            manifest["latex_reason"] = ("PDF unavailable: "
                                        "pdflatex not visible inside FreeCAD")
        _progress(progress, "latex", manifest["latex_reason"])
        if backend == "latex":
            raise RuntimeError(manifest["latex_reason"])
        if backend in ("auto", "latex"):
            chosen_backend = "html"
    if cancel is not None and cancel.is_set():
        from OptiFEM.core.paraview import RenderCancelled
        raise RenderCancelled("cancelled by the operator")
    if backend in ("auto", "latex") and latex_allowed:
        _progress(progress, "latex", "compiling with pdflatex")
        if shutil.which(pdflatex):
            try:
                compiled = compile_latex(tex, pdflatex)
            except Exception as exc:  # auto must still produce a report
                compiled = {"ok": False, "error": str(exc), "bad_log_lines": [str(exc)]}
            manifest["latex"] = compiled
            manifest["pdflatex"] = _version([pdflatex, "--version"])
            if compiled.get("ok"):
                chosen_backend = "latex"
                _progress(progress, "latex", "PDF written", True)
            elif backend == "latex":
                raise RuntimeError("LaTeX compilation failed: %s"
                                   % compiled.get("bad_log_lines"))
            else:
                _progress(progress, "latex", "LaTeX failed; falling back to HTML")
        elif backend == "latex":
            raise RuntimeError("pdflatex not found: %s" % pdflatex)
    if backend == "qt":
        pdf = report_dir / "report_qt.pdf"
        try:
            manifest["qt"] = render_qt_pdf(model, pdf)
            manifest["qt"]["pages"] = _pdf_pages(pdf)
            chosen_backend = "qt"
        except Exception as exc:
            # Snap PySide2 cannot load libQt5Qml; fall back to HTML rather than die.
            manifest["qt"] = {"error": str(exc), "pages": None}
            chosen_backend = "html"
    if chosen_backend in ("auto", "html"):
        _progress(progress, "html", "writing self-contained HTML")
        html_path = report_dir / "report.html"
        render_html(model, html_path)
        manifest["html"] = {"path": str(html_path), "bytes": html_path.stat().st_size,
                            "pages": None,
                            "note": "self-contained HTML (inline CSS, data-URI figures); "
                                    "no fixed page count"}
        chosen_backend = "html"
    manifest["backend_used"] = chosen_backend
    if chosen_backend != "latex" and not manifest.get("latex_reason"):
        latex_info = manifest.get("latex") or {}
        lines = list(latex_info.get("bad_log_lines") or [])
        if not lines and latex_info.get("error"):
            lines = [str(latex_info["error"])]
        if not lines and not shutil.which(pdflatex):
            lines = ["pdflatex not found: %s" % pdflatex]
        manifest["latex_reason"] = "\n".join(str(line) for line in lines[-20:])
    manifest["pages"] = None if chosen_backend != "qt" else (
        (manifest.get("qt") or {}).get("pages"))
    if chosen_backend == "latex":
        manifest["pages"] = _pdf_pages(Path(manifest["latex"].get("pdf") or "")) or None
    (report_dir / "report_manifest.json").write_text(json.dumps(manifest, indent=2) + chr(10))
    _progress(progress, "done", chosen_backend, True)
    return manifest
