"""T-233 (G-115): the result signature of a sample.

A sample's result depends on its varied parameter values (the parameter
hash, core.study_db.canonical_hash) AND on everything else the solve used.
The result signature is a stable hash of that "everything else", so a
finished row counts as done (reused) only for a run with the same inputs.
Every consumer uses it: the run store (one row per (param_hash, signature)),
run_batch enqueue/claim/resume, the optimize DOE/infill/verify reuse, the
progress counts, the surrogate training set and the direct-selection
candidates (they are built from those rows only), the export/report scope,
Apply optimum and the Run tab stale banner.

Components (each hashed separately, so a mismatch can say what changed):

* mesh     -- the effective mesh of the run: size and order after the CLI
              overrides (--mesh-size/--mesh-order) and any extra mesh keys.
              The REQUESTED order, not the actual order after a fallback;
              the worker records the actual order separately
              (result.json "result_signature.actual_mesh_order").
* strategy -- the joint/contact model (study "joint_model", default
              "detailed").
* model    -- SHA-256 of the base model file (the FreeCAD document) bytes.
* inputs   -- canonical hash of the solve inputs in the worker job: parts and
              their materials (the material table rows used, without the
              CSV path or row number), loads, boundary conditions, contacts,
              node sets, couplings/bolts and solver options that the worker
              reads, the values of fixed (non-varied) parameters and the
              held parameters.

Explicitly NOT part of the signature (they never change a result): workers,
threads per worker, the per-sample timeout, the selection mode, the limits
and objectives, the number of samples, the seed, the study name, file paths
(the model path, the materials CSV path), the run id and folders, the
FreeCAD launcher path and every UI setting (study.ui, study-ui-settings.json).

Rows written before T-233 carry no signature. derive_legacy() rebuilds one
only when it is provable: result.json names the mesh size and the requested
order, the variant's job.json was written before its result.json and runs
the same mesh, the job's model file is the current model (same bytes, not
modified after the job was written) and the job's inputs equal the current
ones. Anything else is non-matching: the sample is re-run, never counted as
done.

Pure Python: no FreeCAD, no Qt.
"""

import hashlib
import json
import os
from collections import OrderedDict
from pathlib import Path

from OptiFEM.core import mesh_settings

VERSION = 1

# Job keys that never change a result (see the module docstring).
EXCLUDED_JOB_KEYS = ("id", "document", "workdir", "result", "timeout_s",
                     "threads_per_worker", "freecad_cli", "result_signature",
                     "mesh", "parameters", "held_parameters", "run_token")
# Material row keys that only say where the row came from.
EXCLUDED_MATERIAL_KEYS = ("source", "row")
# Study keys that are run settings, never solve inputs (documentation and
# the study fallback of inputs_from_study()).
EXCLUDED_STUDY_KEYS = ("name", "ui", "optimization", "objective", "output",
                       "schema", "base_document", "materials_file", "mesh",
                       "derived_from", "joint_model", "units")
NOT_RESULT_RELEVANT = ("workers", "threads per worker", "timeout",
                       "selection mode", "limits and objectives", "samples",
                       "seed", "study name", "file paths", "UI settings")
COMPONENTS = ("mesh", "strategy", "model", "inputs")
COMPONENT_TITLES = {"mesh": "mesh", "strategy": "contact model",
                    "model": "model file", "inputs": "study inputs",
                    "scoring": "stress scoring"}
# T-247 (B-007): how a solved result is SCORED (the stress measure and the
# limit kind, core.stress_measure.scoring). It is a component only when the
# study scores other than the default (raw peak, one MPa limit), so the
# signatures of older studies are unchanged; rows scored differently never
# mix. The solve components above stay the same, so a solved row can be
# re-scored (run_study.py --rescore) without solving again.
SCORING = "scoring"
ALL_COMPONENTS = COMPONENTS + (SCORING,)

_MODEL_CACHE = {}


# ------------------------------------------------------------- hashing
def _normalise(value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        if number != number:
            return "nan"
        return round(number, 12)
    if isinstance(value, dict):
        return {str(key): _normalise(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalise(item) for item in value]
    return value


def canonical(value):
    """Stable sha256 of a JSON-able value (key order and int/float free)."""
    payload = json.dumps(_normalise(value), sort_keys=True,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def model_sha(path):
    """SHA-256 of the model file bytes ('' when missing); cached per
    (path, size, mtime) so the Run tab banner stays cheap."""
    if not path:
        return ""
    path = Path(path)
    try:
        stat = path.stat()
    except OSError:
        return ""
    key = (str(path.resolve()), stat.st_size, stat.st_mtime_ns)
    cached = _MODEL_CACHE.get(key)
    if cached:
        return cached
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return ""
    value = digest.hexdigest()
    _MODEL_CACHE[key] = value
    return value


def mesh_key(mesh):
    """Canonical mesh dict: size, order and any extra mesh keys."""
    if not isinstance(mesh, dict):
        return None
    merged = {key: value for key, value in mesh.items()
              if key not in ("size", "size_mm", "order")}
    normal = mesh_settings.normalise(mesh)
    merged["size"] = round(float(normal["size"]), 6)
    merged["order"] = int(normal["order"])
    return merged


def strategy_of(study):
    return str((study or {}).get("joint_model") or "detailed")


def varied_names(study):
    """Names whose values are sampled (or derived from sampled ones): they
    are in the parameter hash, never in the signature."""
    try:
        from OptiFEM.core import parameters
        space = parameters.build_space(study or {})
        return {variable["name"] for variable in space.variables
                if not variable.get("fixed")}
    except Exception:
        names = set()
        for item in (study or {}).get("parameters") or []:
            if isinstance(item, dict) and not item.get("fixed"):
                names.add(item.get("id") or item.get("name"))
        return names


def _strip_material(row):
    if not isinstance(row, dict):
        return row
    return {key: value for key, value in row.items()
            if key not in EXCLUDED_MATERIAL_KEYS}


def _has_weight_load(loads):
    return any(isinstance(item, dict) and str(item.get("type", "")).lower() == "weight"
               for item in (loads or []))


def inputs_payload(job, varied=()):
    """The solve inputs of a worker job, without varied values or paths."""
    job = job or {}
    varied = set(varied or ())
    payload = {key: value for key, value in job.items()
               if key not in EXCLUDED_JOB_KEYS}
    if isinstance(payload.get("materials"), dict):
        payload["materials"] = {name: _strip_material(row) for name, row
                                in payload["materials"].items()}
    if "material" in payload:
        payload["material"] = _strip_material(payload["material"])
    fixed = {}
    for item in job.get("parameters") or []:
        if not isinstance(item, dict):
            continue
        binding = item.get("binding") or {}
        name = binding.get("name")
        if name in varied:
            continue
        fixed[str(name)] = {"binding": binding, "value": item.get("value")}
    payload["fixed_parameters"] = fixed
    if _has_weight_load(job.get("loads")):
        # T-258 (G-147): weight loads are now kg x g; older results used the
        # raw kg as newtons and must re-solve. Other studies are unchanged.
        payload["weight_load_units"] = "kg_x_g"
    payload["held_parameters"] = sorted(str(name) for name in
                                        (job.get("held_parameters") or [])
                                        if name not in varied)
    return payload


def components_from_job(job, varied, model, strategy):
    return OrderedDict([
        ("mesh", canonical(mesh_key(job.get("mesh") or {}) or {})),
        ("strategy", canonical(strategy)),
        ("model", model or ""),
        ("inputs", canonical(inputs_payload(job, varied))),
    ])


def signature_of(components):
    """The signature: hash of the component hashes (and the version)."""
    data = {"version": VERSION}
    data.update({key: (components or {}).get(key) for key in COMPONENTS})
    if (components or {}).get(SCORING):
        data[SCORING] = components[SCORING]
    return canonical(data)


def scoring_of(study):
    """The scoring dict of a study (None for the default raw scoring)."""
    try:
        from OptiFEM.core import stress_measure
        return stress_measure.scoring(study)
    except ValueError:
        raise
    except Exception:
        return None


def with_scoring(components, study):
    """components plus the study's scoring hash (when it is not default)."""
    comps = OrderedDict(components or {})
    comps.pop(SCORING, None)
    scoring = scoring_of(study)
    if scoring:
        comps[SCORING] = canonical(scoring)
    return comps


def _info(components, mesh, strategy, model_path=None):
    return {"signature": signature_of(components), "version": VERSION,
            "components": dict(components), "mesh": mesh,
            "mesh_text": mesh_settings.text(mesh) if mesh else "unknown",
            "strategy": strategy,
            "model": str(model_path) if model_path else None}


def for_job(job, study, base_document=None):
    """Signature info of one worker job of `study`."""
    model = model_sha(base_document or (job or {}).get("document"))
    strategy = strategy_of(study)
    comps = components_from_job(job or {}, varied_names(study), model, strategy)
    comps = with_scoring(comps, study)
    return _info(comps, mesh_key((job or {}).get("mesh") or {}), strategy,
                 base_document or (job or {}).get("document"))


def inputs_from_study(study):
    """Fallback inputs hash when no job can be built (e.g. a materials
    table is missing): the study minus run settings and varied values."""
    study = dict(study or {})
    for key in EXCLUDED_STUDY_KEYS:
        study.pop(key, None)
    varied = varied_names(study)
    study["parameters"] = [item for item in (study.get("parameters") or [])
                           if not (isinstance(item, dict) and
                                   (item.get("id") or item.get("name")) in varied)]
    if _has_weight_load(study.get("loads")):
        study["weight_load_units"] = "kg_x_g"
    return canonical(study)


def for_study(study, base_document, mesh=None, job=None):
    """Signature info of a run of `study` (the effective mesh, i.e. after
    --mesh-size/--mesh-order, unless `mesh` overrides it: verify)."""
    if job is None:
        try:
            from OptiFEM.core import runner
            job = runner.study_to_job(study, runner.model_values(study),
                                      base_document, ".")
        except Exception:
            job = None
    if mesh is None:
        mesh = (job or {}).get("mesh") or mesh_settings.effective_mesh(study)
    if job is not None:
        job = dict(job, mesh=dict(mesh))
        return for_job(job, study, base_document)
    strategy = strategy_of(study)
    comps = OrderedDict([
        ("mesh", canonical(mesh_key(mesh) or {})),
        ("strategy", canonical(strategy)),
        ("model", model_sha(base_document)),
        ("inputs", inputs_from_study(study)),
    ])
    comps = with_scoring(comps, study)
    return _info(comps, mesh_key(mesh), strategy, base_document)


def stamp(job, info):
    """Put the signature into a job (the worker copies it to result.json)."""
    if info:
        job["result_signature"] = {"signature": info["signature"],
                                   "version": info["version"],
                                   "components": dict(info["components"]),
                                   "mesh": info.get("mesh"),
                                   "strategy": info.get("strategy")}
    return job


# --------------------------------------------------------- legacy rows
def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def result_mesh(result):
    """(size, requested order) recorded in a result.json, or None."""
    if not isinstance(result, dict):
        return None
    mesh = result.get("mesh") if isinstance(result.get("mesh"), dict) else {}
    size = mesh.get("mesh_size_requested", mesh.get("mesh_size"))
    order = result.get("mesh_order_requested",
                       mesh.get("mesh_order_requested"))
    if size is None or order is None:
        return None
    try:
        return (round(float(size), 6), int(order))
    except (TypeError, ValueError):
        return None


def describe_result(result):
    """Short mesh text of a result.json: '6 mm, order 2' or 'order 1,
    89638 elements' when the size was never recorded."""
    if not isinstance(result, dict):
        return "no result"
    known = result_mesh(result)
    mesh = result.get("mesh") if isinstance(result.get("mesh"), dict) else {}
    if known:
        return mesh_settings.text(known)
    bits = []
    order = result.get("mesh_order", mesh.get("mesh_order"))
    if order:
        bits.append("order %s" % order)
    if mesh.get("elements"):
        bits.append("%s elements" % mesh["elements"])
    return ", ".join(bits) or "mesh not recorded"


def derive_legacy(variant, current, study, base_document):
    """(info or None, reason) for a row written before T-233.

    `variant` is the row's variant folder, `current` the run's signature
    info. info is the row's signature when it is provable (see the module
    docstring); otherwise None with the reason the row is not reused."""
    variant = Path(variant)
    result_path = variant / "run" / "result.json"
    result = _read_json(result_path)
    if result is None:
        return None, "no result.json"
    mesh = result_mesh(result)
    if mesh is None:
        # Size or requested order never recorded: not provable.
        return None, "different mesh: %s" % describe_result(result)
    job_path = variant / "job.json"
    job = _read_json(job_path)
    if job is None:
        return None, "no job.json"
    try:
        job_time = job_path.stat().st_mtime
        result_time = result_path.stat().st_mtime
    except OSError:
        return None, "no job.json"
    if job_time > result_time + 1.0:
        return None, "job.json rewritten after the result (%s)" \
            % describe_result(result)
    if mesh_settings.signature(job.get("mesh") or {}) != mesh:
        return None, "different mesh: %s" % describe_result(result)
    document = job.get("document")
    current_model = (current or {}).get("components", {}).get("model") or \
        model_sha(base_document)
    if not document or not Path(document).is_file():
        return None, "model file of the run not found"
    try:
        if Path(document).stat().st_mtime > job_time + 1.0:
            return None, "model file changed after the run"
    except OSError:
        return None, "model file of the run not found"
    if model_sha(document) != current_model:
        return None, "different model file"
    extra = {key: value for key, value in (mesh_key(job.get("mesh")) or {}).items()
             if key not in ("size", "order")}
    legacy_mesh = {"size": mesh[0], "order": mesh[1]}
    legacy_mesh.update(extra)
    job = dict(job, mesh=legacy_mesh)
    comps = components_from_job(job, varied_names(study), current_model,
                                strategy_of(study))
    return _info(comps, mesh_key(legacy_mesh), strategy_of(study), document), None


def difference(row_info, current):
    """Short reason a row's signature differs from the current one."""
    if not row_info:
        return "no signature"
    mine = row_info.get("components") or {}
    if not mine:
        return "different signature (%s)" % short(row_info.get("signature"))
    theirs = (current or {}).get("components") or {}
    changed = [key for key in ALL_COMPONENTS if mine.get(key) != theirs.get(key)]
    if not changed:
        return "different signature"
    if changed[0] == "mesh":
        text = row_info.get("mesh_text") or (
            mesh_settings.text(row_info.get("mesh")) if row_info.get("mesh")
            else "unknown")
        extra = [COMPONENT_TITLES[key] for key in changed[1:]]
        return "different mesh: %s%s" % (text, ("; also " + ", ".join(extra))
                                         if extra else "")
    return "different %s" % ", ".join(COMPONENT_TITLES[key] for key in changed)


def recorded_info(variant):
    """The signature info a signed row's variant recorded (job.json, then
    result.json), or None."""
    variant = Path(variant)
    for path in (variant / "run" / "result.json", variant / "job.json"):
        data = _read_json(path)
        recorded = (data or {}).get("result_signature")
        if isinstance(recorded, dict) and recorded.get("signature"):
            info = dict(recorded)
            if info.get("mesh"):
                info["mesh_text"] = mesh_settings.text(info["mesh"])
            return info
    return None


# ------------------------------------------------------- classification
FINISHED = ("done", "failed")


def classify(rows, current, store_dir, study, base_document):
    """Decide which row of one parameter hash a run with signature
    `current` may use.

    Returns {"row": row or None, "adopt": bool, "derived": bool,
    "ignored": [(row, reason)]}: "row" has the run's signature (or is a
    provable legacy row, or an unfinished legacy row with no result, both
    to be adopted); "ignored" are finished rows of other meshes/inputs that
    are kept but never counted as done."""
    signature = (current or {}).get("signature")
    rows = list(rows or [])
    exact = [row for row in rows if row.get("signature") == signature]
    ignored = []
    chosen, adopt, derived = None, False, False
    if exact:
        chosen = exact[-1]
    pending_legacy = []
    for row in rows:
        if row is chosen or row.get("signature") == signature:
            continue
        variant = Path(store_dir) / "variants" / _variant_name(row)
        if row.get("signature") is None:
            if row.get("status") not in FINISHED:
                pending_legacy.append(row)
                continue
            info, reason = derive_legacy(variant, current, study, base_document)
            if info is not None and info["signature"] == signature and chosen is None:
                chosen, adopt, derived = row, True, True
                continue
            if info is not None:
                reason = difference(info, current)
            if row.get("status") == "done" or reason:
                ignored.append((row, reason or "no signature"))
            continue
        if row.get("status") in FINISHED:
            ignored.append((row, difference(recorded_info(variant), current)))
    if chosen is None and pending_legacy:
        # An unfinished legacy row has no result to mismatch: this run
        # takes it over (it gets this signature).
        chosen, adopt = pending_legacy[-1], True
    return {"row": chosen, "adopt": adopt, "derived": derived,
            "ignored": ignored}


def _variant_name(row):
    name = (row or {}).get("variant")
    return str(name) if name else str((row or {}).get("param_hash") or "")[:16]


def resolve(store, values, current, store_dir, study, base_document):
    """classify() one parameter vector against a RunStore and make the row
    this run uses: adopt a provable legacy row, else enqueue a new row with
    the signature (an older row of another signature is never touched).
    Returns (row, plan) where plan is classify()'s dict plus "new"."""
    from OptiFEM.core import study_db
    digest = study_db.canonical_hash(values)
    plan = classify(store.rows_for(digest), current, store_dir, study,
                    base_document)
    signature = current["signature"]
    plan["new"] = False
    row = plan["row"]
    if row is not None and plan["adopt"]:
        if not store.set_signature(row["run_id"], signature):
            row = None
    if row is None:
        plan["new"] = store.enqueue(values, signature=signature)
        row = store.get(digest, signature)
    else:
        row = store.get_row(row["run_id"])
    plan["row"] = row
    return row, plan


# ------------------------------------------------------------ messages
def _reason_group(reason):
    reason = str(reason or "no signature")
    head = reason.split(":", 1)
    return head[0].strip(), (head[1].strip() if len(head) > 1 else "")


def ignored_text(reasons):
    """'7 earlier results ignored (different mesh: order 1, 34560-89638
    elements)' from a list of reasons; '' when empty."""
    reasons = [str(item) for item in reasons or []]
    if not reasons:
        return ""
    groups = OrderedDict()
    for reason in reasons:
        kind, detail = _reason_group(reason)
        groups.setdefault(kind, []).append(detail)
    parts = []
    for kind, details in groups.items():
        details = [item for item in details if item]
        if not details:
            parts.append(kind)
            continue
        parts.append("%s: %s" % (kind, _merge_details(details)))
    return "%d earlier result%s ignored (%s)" % (
        len(reasons), "" if len(reasons) == 1 else "s", "; ".join(parts))


def _merge_details(details):
    """Join mesh details; element counts become a min-max range."""
    import re
    elements = []
    texts = OrderedDict()
    for detail in details:
        match = re.search(r"(\d+) elements", detail)
        if match:
            elements.append(int(match.group(1)))
        text = re.sub(r",?\s*\d+ elements", "", detail).strip(" ,")
        texts.setdefault(text or "", True)
    text = ", ".join(item for item in texts if item)
    if elements:
        low, high = min(elements), max(elements)
        span = ("%d elements" % low) if low == high else \
            ("%d–%d elements" % (low, high))
        text = ("%s, %s" % (text, span)) if text else span
    return text


def _plural(count, word):
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def reuse_text(reused, ignored_reasons, to_run, mesh_text=None, resume=True,
               incomplete=0, kept_aside=0, label=False):
    """The line Start/Resume print and show (T-233; T-235 adds the
    incomplete results Resume re-runs and the earlier results a fresh Start
    keeps aside). label=True prefixes 'resuming: ' / 'fresh start: '."""
    if resume:
        head = "reusing %s with the same mesh/inputs" % _plural(
            reused, "finished sample")
        if label:
            head = "resuming: " + head
    elif label:
        head = "fresh start: re-solving %s" % _plural(to_run, "sample")
    else:
        head = "not reusing finished samples (fresh start)"
    if mesh_text:
        head += " (%s)" % mesh_text
    parts = [head]
    if resume and incomplete:
        parts.append("%s (re-run)" % _plural(incomplete, "incomplete result"))
    if not resume and kept_aside:
        parts.append("%s kept aside (run.previous)"
                     % _plural(kept_aside, "earlier result"))
    ignored = ignored_text(ignored_reasons)
    if ignored:
        parts.append(ignored)
    parts.append("%d to run" % to_run)
    return "; ".join(parts)


# ------------------------------------------------ result completeness (T-235)
RESULT_NAME = "result.json"
FRD_NAME = "job.frd"
DAT_NAME = "job.dat"
PREVIOUS_DIR = "run.previous"
FRD_END = b"9999"
FRD_MIN_BYTES = 200
_FRD_SCAN_CHUNK = 1 << 20


def _size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def _frd_has_results(path):
    """True when an frd holds a displacement block (' -4  DISP')."""
    marker = b"-4  DISP"
    tail = b""
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(_FRD_SCAN_CHUNK)
                if not chunk:
                    return False
                if marker in tail + chunk:
                    return True
                tail = chunk[-len(marker):]
    except OSError:
        return False


def frd_problem(path, expected_bytes=None, scan=True):
    """Why a solver result file (job.frd) is not usable, or None.

    expected_bytes: the size the worker recorded after parsing it (T-235);
    a different size means a later solve overwrote or truncated it. Without
    a record the file must end with the frd end marker (9999) and, when
    scan, hold a displacement block."""
    path = Path(path)
    size = _size(path)
    if size is None:
        return "%s missing" % path.name
    if expected_bytes is not None:
        try:
            expected = int(expected_bytes)
        except (TypeError, ValueError):
            expected = None
        if expected is not None and size < expected:
            return "%s %d B, truncated (the solve wrote %d B)" % (
                path.name, size, expected)
        if expected is not None and size != expected:
            return "%s %d B, overwritten or truncated (the solve wrote %d B)" % (
                path.name, size, expected)
        if expected is not None:
            return None
    if size < FRD_MIN_BYTES:
        return "%s %d B, truncated" % (path.name, size)
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, size - 256))
            tail = handle.read()
    except OSError as exc:
        return "%s unreadable (%s)" % (path.name, exc)
    if FRD_END not in tail:
        return "%s %d B, no end marker, truncated" % (path.name, size)
    if scan and not _frd_has_results(path):
        return "%s %d B, no displacement results" % (path.name, size)
    return None


def check_result(variant, signature=None, frd=True):
    """T-235: is the variant's run/result.json a complete result of the
    variant's latest solve? Returns {"ok", "reason", "result"}.

    A result counts only when result.json exists, parses, has status ok,
    carries the expected signature (when it records one), belongs to the
    latest solve (its run_token equals job.json's; without tokens it must
    not be older than job.json, which the runner rewrites before every
    solve) and its solver output is complete (job.frd with the size the
    worker recorded; legacy results: end marker and a displacement block).
    A missing job.frd is accepted only for results that never recorded
    one (pre-T-235 results, stub workers, pruned bulk files)."""
    variant = Path(variant)
    run_dir = variant / "run"
    result_path = run_dir / RESULT_NAME
    out = {"ok": False, "reason": None, "result": None}
    if not result_path.is_file():
        out["reason"] = "no result.json"
        return out
    result = _read_json(result_path)
    if result is None:
        out["reason"] = "result.json unreadable"
        return out
    out["result"] = result
    if result.get("status") != "ok":
        out["reason"] = "result.json status %s" % (result.get("status") or "missing")
        return out
    recorded = result.get("result_signature")
    if signature and isinstance(recorded, dict) and recorded.get("signature") \
            and recorded["signature"] != signature:
        out["reason"] = "result.json of another signature (%s)" % short(
            recorded["signature"])
        return out
    job_path = variant / "job.json"
    job = _read_json(job_path)
    job_token = (job or {}).get("run_token")
    result_token = result.get("run_token")
    outputs = result.get("outputs") if isinstance(result.get("outputs"), dict) \
        else {}
    frd_path = run_dir / FRD_NAME
    if frd and frd_path.exists():
        problem = frd_problem(frd_path, outputs.get(FRD_NAME))
        if problem:
            out["reason"] = "result incomplete (%s)" % problem
            return out
    elif frd and outputs.get(FRD_NAME) is not None and not result.get("pruned"):
        out["reason"] = "result incomplete (%s missing)" % FRD_NAME
        return out
    if job_token and result_token:
        if job_token != result_token:
            out["reason"] = "result.json from an earlier solve (run token differs)"
            return out
    elif job is not None:
        try:
            job_time = job_path.stat().st_mtime
            result_time = result_path.stat().st_mtime
        except OSError:
            job_time = result_time = 0.0
        if job_time > result_time + 1.0:
            out["reason"] = "result.json from an earlier solve (older than job.json)"
            return out
    out["ok"] = True
    return out


RESUME_ACTION = "re-run with Resume"
# T-237 (G-118): export/report cannot fix an incomplete optimize sample, and
# resuming them again would loop; their refusals name the stage to run.
OPTIMIZE_ACTION = "run --optimize --resume first"


def incomplete_text(reason, param_hash=None, action=RESUME_ACTION):
    """'sample 1fa915f8: result incomplete (job.frd 80 B); re-run with
    Resume' (optimize/Resume) or '...; run --optimize --resume first'
    (export/report refusals, action=OPTIMIZE_ACTION)."""
    head = "sample %s: " % str(param_hash)[:8] if param_hash else ""
    reason = str(reason or "result incomplete")
    if not reason.startswith("result"):
        reason = "result incomplete (%s)" % reason
    return "%s%s; %s" % (head, reason, action or RESUME_ACTION)


# ------------------------------------------------------------ staleness
INPUTS_STALE_TEMPLATE = ("Results were computed with different study inputs "
                         "(%s changed) \u2014 re-run required")
SCORING_STALE_TEXT = ("Results were scored with a different stress measure or "
                      "limit \u2014 re-score them (run_study.py --rescore) or re-run")


def _base_document(study, study_path=None, workdir=None):
    raw = (study or {}).get("base_document")
    if not raw:
        return None
    path = Path(str(raw)).expanduser()
    if path.is_absolute():
        return path
    if study_path:
        return Path(study_path).resolve().parent / path
    if workdir:
        return Path(workdir).resolve().parent / path
    return path


def _optimization(workdir, optimization):
    if optimization is not None or not workdir:
        return optimization
    data = _read_json(Path(workdir) / "optimization.json")
    return data


def staleness(study, workdir=None, optimization=None, study_path=None,
              use_override=True, only=None):
    """T-233: are the results still those of the study as it is now?

    A mesh change keeps the T-222 result (core.mesh_settings.staleness and
    its wording). Otherwise, when optimization.json records the result
    signature of its DOE rows, any other component that differs (contact
    model, model file, study inputs) makes the results stale too, with a
    short reason. Results without a recorded signature are compared on the
    mesh only (nothing else is known)."""
    mesh = mesh_settings.staleness(study, workdir, optimization=optimization,
                                   use_override=use_override, only=only)
    if mesh.get("stale"):
        return dict(mesh, reason="mesh", changed=["mesh"])
    optimization = _optimization(workdir, optimization)
    if only and only != "optimization.json":
        return dict(mesh, reason=None, changed=[])
    recorded = (optimization or {}).get("result_signature") \
        if isinstance(optimization, dict) else None
    components = (recorded or {}).get("components") if isinstance(recorded, dict) else None
    if not isinstance(components, dict):
        return dict(mesh, reason=None, changed=[])
    try:
        current = for_study(study, _base_document(study, study_path, workdir),
                            mesh=mesh_settings.effective_mesh(study, use_override))
    except Exception:
        return dict(mesh, reason=None, changed=[])
    changed = [key for key in ("strategy", "model", "inputs")
               if components.get(key) and
               components.get(key) != current["components"].get(key)]
    if components.get(SCORING) != current["components"].get(SCORING):
        # T-247: the results were scored with another stress measure/limit.
        changed.append(SCORING)
    if not changed:
        return dict(mesh, reason=None, changed=[])
    titles = ", ".join(COMPONENT_TITLES[key] for key in changed)
    if changed == [SCORING]:
        return dict(mesh, stale=True, reason="scoring", changed=changed,
                    artifact="optimization.json", source="recorded signature",
                    message=SCORING_STALE_TEXT)
    return dict(mesh, stale=True, reason="inputs", changed=changed,
                artifact="optimization.json", source="recorded signature",
                message=INPUTS_STALE_TEMPLATE % titles)


def short(signature):
    return str(signature or "")[:12]


# T-239: the toolchain (FreeCAD, gmsh, ccx, python, where it ran) is recorded
# in every result.json as metadata. It is deliberately NOT a signature
# component: the snap and the offload container are held to the same results
# by the toolchain parity gate (bamboo golden fixture), so remote and local
# rows of the same inputs are interchangeable.
TOOLCHAIN_KEY = "toolchain"
TOOLCHAIN_TOOLS = ("freecad", "gmsh", "ccx", "python")


def toolchain_of(result):
    """{freecad, gmsh, ccx, python, runtime, ...} of a result.json dict: its
    'toolchain' block, else the tool versions of 'versions' (older results)."""
    result = result if isinstance(result, dict) else {}
    recorded = result.get(TOOLCHAIN_KEY)
    if isinstance(recorded, dict) and recorded:
        return dict(recorded)
    versions = result.get("versions") if isinstance(result.get("versions"), dict) else {}
    found = {key: versions.get(key) for key in TOOLCHAIN_TOOLS if versions.get(key)}
    return found or None


def toolchain_text(toolchain):
    """'FreeCAD 1.1.4, gmsh 4.13.1, ccx 2.21 (container)' or ''."""
    if not toolchain:
        return ""
    parts = ["%s %s" % (title, toolchain.get(key)) for key, title in
             (("freecad", "FreeCAD"), ("gmsh", "gmsh"), ("ccx", "ccx"))
             if toolchain.get(key)]
    where = toolchain.get("runtime")
    return ", ".join(parts) + (" (%s)" % where if where else "")


__all__ = ["VERSION", "EXCLUDED_JOB_KEYS", "EXCLUDED_MATERIAL_KEYS",
           "NOT_RESULT_RELEVANT", "COMPONENTS", "ALL_COMPONENTS", "SCORING",
           "scoring_of", "with_scoring", "canonical", "model_sha",
           "mesh_key", "strategy_of", "varied_names", "inputs_payload",
           "components_from_job", "signature_of", "for_job", "for_study",
           "stamp", "result_mesh", "describe_result",
           "derive_legacy", "difference", "recorded_info", "classify",
           "resolve", "ignored_text", "reuse_text", "short", "staleness",
           "INPUTS_STALE_TEMPLATE", "check_result", "frd_problem",
           "incomplete_text", "RESUME_ACTION", "TOOLCHAIN_KEY", "toolchain_of",
           "toolchain_text", "OPTIMIZE_ACTION", "RESULT_NAME", "FRD_NAME", "PREVIOUS_DIR"]
