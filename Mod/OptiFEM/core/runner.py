"""S4 batch runner: queue, worker pool, resume, failure taxonomy.

Each variant runs in its own subprocess with its own temporary document copy;
the study's source document is never opened in place. The SQLite store keys
every parameter vector by a canonical hash, so a killed batch resumes without
duplicates or gaps.
"""

import hashlib
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from OptiFEM.core import hardware, materials as materials_mod
from OptiFEM.core import mesh_advisor, mesh_settings, parameters
from OptiFEM.core import study as study_mod, study_db
from OptiFEM.core import childenv, fasteners, result_signature
from OptiFEM.core import parts as parts_mod

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PER_RUN_BYTES = 430542          # measured 0.41 MiB per variant (T-059)
DEFAULT_DISK_SAFETY = 1.5
DEFAULT_KEEP_BULK = None


class RunnerDiskError(RuntimeError):
    """Raised before a campaign when free disk cannot hold the projection."""


class RunnerMemoryError(RuntimeError):
    """Raised before a campaign when one run cannot fit in available RAM."""


def free_disk_bytes(path):
    usage = shutil.disk_usage(str(path))
    return int(usage.free)


def disk_check(workdir, planned_variants, per_run_bytes=None,
               safety=DEFAULT_DISK_SAFETY, mode="refuse"):
    """Project campaign disk use; refuse (or warn) when free space is short."""
    per_run = int(per_run_bytes or DEFAULT_PER_RUN_BYTES)
    required = int(planned_variants * per_run * safety)
    free = free_disk_bytes(workdir)
    ok = free >= required
    if not ok and mode == "refuse":
        raise RunnerDiskError(
            "free disk %d bytes < required %d bytes for %d variants"
            % (free, required, planned_variants))
    return {"free_bytes": free, "required_bytes": required,
            "per_run_bytes": per_run, "safety": safety, "ok": ok}

FAILURE_PATTERNS = (
    ("R001", ("out of memory: stopped to protect the machine",)),
    ("G001", ("recompute failed",)),
    ("G002", ("solid count",)),
    ("G003", ("invalid solid", "zero volume", "non-positive volume")),
    ("P001", ("binding missing", "object not found", "missing node set")),
    ("P002", ("coupling",)),
    ("M001", ("gmsh", "mesher", "mesh failed")),
    ("M002", ("poor mesh quality", "nonpositive jacobian", "jacobian", "aspect ratio")),
    ("C001", ("contact unresolved", "selection.cpp")),
    ("C002", ("contact sanity",)),
    ("S001", ("non-convergence", "does not converge", "too many iterations")),
    ("S002", ("timeout", "timed out", "killed")),
    ("S003", ("parse failure", "jsondecode", "frd parse")),
    ("D001", ("deckererror", "must be an object", "contact card")),
)


RESIDUAL_RE = re.compile(r"largest\s+residual\s+force\s*=\s*[^\n\r]*", re.I)


def residual_line(text):
    """The ccx 'largest residual force = ...' line from a log, or None."""
    match = RESIDUAL_RE.search(text or "")
    return match.group(0).strip() if match else None


def classify_failure(text, returncode=0, timed_out=False):
    """Map a failure log/exit to a SPEC section 9 code, never dropping it."""
    if timed_out:
        return "S002"
    # Non-convergence evidence wins over the exit code: ccx exits 201 after
    # 'largest residual force ...' means the solve did not converge (S001),
    # not that the deck was rejected (S004). T-159 addendum.
    lowered = (text or "").lower()
    if ("largest residual force" in lowered or "no convergence" in lowered
            or "did not converge" in lowered):
        return "S001"
    # Exit-code mapping: ccx 201 means it rejected the input deck
    # (material/EOF), and 139/134 mean the solver crashed. Neither is UNKNOWN.
    if returncode in (139, 134, 136, -11):
        return "S005"
    if returncode == 201:
        return "S004"
    lowered = (text or "").lower()
    for code, needles in FAILURE_PATTERNS:
        if any(needle in lowered for needle in needles):
            return code
    return "UNKNOWN"


RETRYABLE_CODES = frozenset({"M001", "S001", "S002", "S003"})


def classify_exception(exc):
    """(code, detail) for an uncaught worker exception: always S009 (T-159)."""
    return "S009", "%s: %s" % (type(exc).__name__, exc)
SOLVER_TAIL_LINES = 20

FAILURE_MESSAGES = {
    "G001": "FreeCAD recompute failed while applying parameters; open the base model, run Recompute, and fix the failing feature.",
    "G002": "The recomputed model has an unexpected solid count; check the part structure and boolean features.",
    "G003": "The recomputed solid is invalid or has non-positive volume; repair the geometry before re-running.",
    "P001": "A parameter binding is missing (object, property, or node set); check study.json bindings and node_sets.",
    "P002": "The coupling was skipped or failed; check the coupling definition and its parameters.",
    "M001": "Gmsh meshing failed; inspect the geometry, mesh size, and the gmsh message in worker.log.",
    "M002": "Mesh quality is too poor (non-positive Jacobian or aspect ratio); reduce the mesh size or simplify the geometry.",
    "C001": "Contact could not be resolved; check the contact pairs, faces, and tolerance.",
    "C002": "The contact sanity check failed; inspect contact faces, gap, and penalty settings.",
    "S001": "ccx did not converge; check load steps, contact stiffness, and boundary conditions.",
    "S002": "The solve exceeded its timeout and was killed; raise study.solver.timeout_s or reduce the mesh.",
    "S003": "Solver output could not be parsed; check the .frd/.dat files and the ccx version.",
    "S004": "ccx rejected the input deck (exit 201); check the material cards (*ELASTIC/*DENSITY order) and the last solver lines.",
    "S005": "ccx crashed (exit 139/134); the deck may use a card this ccx build cannot handle; see the last solver lines.",
    "D001": "the deck could not be assembled (contact/surface entries); see the worker traceback and the contact schema.",
    "S009": "A worker raised an uncaught exception; the exception class and message are in result.json and the run log.",
    "R001": "out of memory: stopped to protect the machine; the memory watchdog killed this run because MemAvailable fell below half the reserve. Use a coarser mesh or fewer workers.",
}
OOM_CODE = "R001"
OOM_TEXT = "out of memory: stopped to protect the machine"


def _stamp_result(result_path, code, detail=None):
    """Make result.json carry the classified failure_code (T-159)."""
    path = Path(result_path)
    payload = {}
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            payload = {}
    payload["status"] = payload.get("status") or "failed"
    payload["failure_code"] = code
    error = payload.get("error")
    if not isinstance(error, dict):
        error = {}
    if code == "S001":
        residual = residual_line(detail)
        if residual:
            error.setdefault("message", residual)
            error.setdefault("residual", residual)
    payload["error"] = error or {"type": "", "message": (detail or "")[-500:]}
    try:
        write_json_atomic(path, payload)
    except OSError:
        pass
    return path


def _stamp_oom(result_path):
    """R001 rows carry the watchdog text as their error message."""
    path = Path(result_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    payload["error"] = {"type": "MemoryWatchdog", "message": OOM_TEXT}
    try:
        write_json_atomic(path, payload)
    except OSError:
        return None
    return path


def _result_exception(result_path):
    """'TypeError: first line' from a failed run's result.json, or None."""
    try:
        payload = json.loads(Path(result_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    error = payload.get("error") or {}
    kind = error.get("type") or ""
    message = error.get("message") or ""
    solver = payload.get("solver") or {}
    if not kind and not message:
        return None
    text = ("%s: %s" % (kind, message)).strip(": ") if kind else message
    if solver.get("tail"):
        text += " | solver tail: " + " / ".join(
            [line for line in str(solver["tail"]).splitlines() if line.strip()][-6:])
    return text


def _log_tail(text, lines=4):
    """Last non-empty lines of a worker log, never cut mid-word."""
    rows = [row.strip() for row in str(text or "").splitlines() if row.strip()]
    return rows[-lines:]


def failure_message(code, command=None, path=None, exit_code=None, detail=None,
                    exception=None, worker_tail=None, result_path=None):
    """Actionable message for a SPEC failure code; never a bare traceback."""
    text = FAILURE_MESSAGES.get(
        code, "Unclassified failure; inspect worker.log for the raw traceback.")
    parts = [text]
    if exception:
        parts.append("exception: %s" % exception)
    if command:
        parts.append("command: %s" % command)
    if path:
        parts.append("path: %s" % path)
    if result_path:
        parts.append("result: %s" % result_path)
    if exit_code is not None:
        parts.append("exit: %s" % exit_code)
    if code == "S001":
        residual = residual_line(detail)
        if residual:
            parts.append("residual: %s" % residual)
    tail = _log_tail(worker_tail or detail)
    if tail:
        parts.append("worker.log: %s" % " / ".join(tail))
    return " | ".join(parts)


def is_retryable(code):
    return code in RETRYABLE_CODES


EXPECTED_VERSIONS = {
    "freecad": ("0.21.2", "1.1.1"),
    "ccx": ("2.21",),
    "gmsh": ("4.12.1",),
}


def version_warnings(versions):
    """Warn (never fail) when a recorded toolchain differs from the matrix."""
    warnings = []
    for tool, allowed in EXPECTED_VERSIONS.items():
        actual = str((versions or {}).get(tool) or "").strip()
        if not actual:
            warnings.append("%s version not recorded" % tool)
        elif actual not in allowed:
            warnings.append("%s %s not in tested matrix %s"
                            % (tool, actual, ", ".join(allowed)))
    return warnings


FREECAD_CANDIDATES = ("freecad.cmd", "freecadcmd", "FreeCADCmd")


def cli_command():
    """Resolved FreeCAD console launcher as [absolute_path, "-c"].

    Snap installs ship freecad.cmd and older containers ship freecadcmd, so the
    snap entry point is tried first. OPTIFEM_FREECAD overrides the search with
    an absolute path or a name on PATH.
    """
    override = os.environ.get("OPTIFEM_FREECAD")
    if override:
        if os.path.isabs(override):
            found = override if (os.path.isfile(override)
                                 and os.access(override, os.X_OK)) else None
        else:
            found = shutil.which(override)
        if found:
            return [os.path.abspath(found), "-c"]
        raise RuntimeError("OPTIFEM_FREECAD=%r is not an executable FreeCAD CLI "
                           "(absolute path or a name on PATH)" % override)
    for name in FREECAD_CANDIDATES:
        found = shutil.which(name)
        if found:
            return [os.path.abspath(found), "-c"]
    raise RuntimeError("no FreeCAD console binary found: tried %s; set "
                       "OPTIFEM_FREECAD to an absolute path"
                       % ", ".join(FREECAD_CANDIDATES))


def cli_path():
    """Absolute path of the resolved FreeCAD CLI (for logging/result.json)."""
    return cli_command()[0]


def worker_payload(job_path):
    script = ("import runpy, sys; sys.argv=['worker.py', %r]; "
              "runpy.run_path('worker.py', run_name='__main__')" % str(job_path))
    return script


def resolve_materials(study, base_dir):
    """Look up every part's material by exact name (P012 when missing).

    One materials_file may mix isotropic and orthotropic rows; the deck gets the
    validated rows, so it never falls back to a placeholder MAT.
    """
    referenced = []
    for part in study.get("parts") or []:
        name = part.get("material")
        if name:
            referenced.append((str(part.get("name") or "?"), str(name)))
    if not referenced:
        fallback = study.get("material") or {}
        if fallback.get("name"):
            return {str(fallback["name"]): dict(fallback)}, {}
        raise ValueError("P012: study has no material for any part")
    filename = study.get("materials_file") or "materials.csv"
    path = Path(base_dir) / filename
    if not path.is_file():
        # G-065: a part's own material is never replaced by study.material;
        # an inline study.material is used only when it IS every part's material.
        fallback = study.get("material") or {}
        name = str(fallback.get("name") or "")
        if name and all(material == name for _, material in referenced):
            return {name: dict(fallback)}, {}
        raise ValueError("P012: materials file %r not found for parts %s"
                         % (filename, "; ".join("%s uses %r" % item for item in referenced)))
    axis = ((study.get("material") or {}).get("axis") or "global")
    rows = materials_mod.import_csv(path, axis=axis)
    lookup = materials_mod.lookup(rows)
    materials = {}
    part_materials = {}
    missing = []
    for part_name, material_name in referenced:
        row = lookup.get(material_name)
        if row is None:
            missing.append((part_name, material_name))
            continue
        materials[material_name] = dict(row)
        part_materials[part_name] = material_name
    if missing:
        detail = "; ".join("%s uses %r" % item for item in missing)
        raise ValueError("P012: material not found (%s); available in %s: %s"
                         % (detail, filename, ", ".join(sorted(lookup)) or "none"))
    return materials, part_materials


def study_to_job(study, values, base_document, workdir, threads_per_worker=1):
    """Translate an optifem/study/v1 document into a worker job.

    threads_per_worker (T-227) is the ccx thread count of this job."""
    parameters_payload, held = job_parameters(study, values)
    return _job_from(study, values, base_document, parameters_payload, held,
                     threads_per_worker)


def job_parameters(study, values):
    """(parameter payload, held names) for one value mapping: the bindings the
    worker writes (also used by evaluate_volumes, T-232)."""
    parameters_payload = []
    held = []
    for parameter in study.get("parameters") or []:
        name = parameter.get("id") or parameter.get("name")
        if name not in values:
            continue
        if values[name] is None:
            # A binding with no model value is held, never sampled as null.
            held.append(name)
            continue
        binding = dict(parameter.get("binding") or {})
        binding["name"] = name
        if binding.get("kind") in ("constraint", "sketch_constraint"):
            binding.setdefault("object", binding.get("sketch", ""))
            # Never invent an index: a missing key must surface as P010, not 0.
            if binding.get("constraint_index") is None and binding.get("index") is not None:
                binding["constraint_index"] = binding["index"]
        parameters_payload.append({"binding": binding, "value": values[name]})
    return parameters_payload, held


def _job_from(study, values, base_document, parameters_payload, held,
              threads_per_worker=1):
    materials, part_materials = resolve_materials(study, Path(base_document).parent)
    material = next(iter(materials.values()), {})
    job = {
        "materials": materials,
        "part_materials": part_materials,
        "id": "%s-%s" % (study.get("name", "study"), study_db.canonical_hash(values)[:10]),
        "document": str(base_document),
        "workdir": "run",
        "result": "result.json",
        "mesh": mesh_settings.effective_mesh(study),
        "material": material,
        "loads": study.get("loads") or [],
        "boundaries": study.get("constraints") or [],
        # Contact graph: {"pairs": [...], "overrides": [...]}. The worker
        # resolves each locked/accepted pair against its own variant mesh.
        "contacts": study.get("contacts") or {},
        "parts": [str(part.get("name")) for part in (study.get("parts") or [])
                  if part.get("name")],
        "part_volumes": {str(part.get("name")): part.get("volume_mm3")
                         for part in (study.get("parts") or [])
                         if isinstance(part.get("volume_mm3"), (int, float))},
        "node_sets": study.get("node_sets") or {},
        "parameters": parameters_payload,
        "held_parameters": held,
        "expected": study.get("expected") or {},
        "reaction_node_set": study.get("reaction_node_set"),
        "timeout_s": (study.get("solver") or {}).get("timeout_s", 1800),
        "threads_per_worker": max(1, int(threads_per_worker or 1)),
    }
    # T-255/T-257 (F-08): study.json "bolts" -> job["bolts"] (normalized; no-op without
    # fasteners). Here, not in a wrapper, so every caller (and the result signature)
    # sees the same job regardless of which module was imported first.
    fasteners.attach_study_bolts(job, study, Path(base_document).parent)
    # T-251 (G-016): the material axis of each orthotropic part; the worker
    # turns it into a direction on the variant's CAD. Absent for isotropic
    # studies, so their job.json is unchanged.
    axes = {part: axis for part, axis in parts_mod.study_part_axes(study).items()
            if (materials.get(part_materials.get(part)) or {}).get("model")
            == "orthotropic"}
    if axes:
        job["part_axes"] = axes
    return job


# ------------------------------------------------- process tree (T-223)
def _proc_status(pid, keys=("VmRSS:", "VmHWM:")):
    values = {}
    try:
        text = Path("/proc/%d/status" % int(pid)).read_text(
            encoding="ascii", errors="replace")
    except (OSError, ValueError):
        return None
    for line in text.splitlines():
        for key in keys:
            if line.startswith(key):
                try:
                    values[key[:-1]] = int(line.split()[1]) * 1024
                except (IndexError, ValueError):
                    pass
    return values


def _children(pid):
    found = []
    task_dir = Path("/proc/%d/task" % int(pid))
    try:
        tasks = list(task_dir.iterdir())
    except OSError:
        tasks = []
    have_file = False
    for task in tasks:
        try:
            text = (task / "children").read_text(encoding="ascii")
            have_file = True
        except OSError:
            continue
        found.extend(int(item) for item in text.split() if item.isdigit())
    if have_file:
        return found
    # Kernels without /proc/<pid>/task/<tid>/children: scan ppid.
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="ascii", errors="replace")
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        if ppid == int(pid):
            found.append(int(entry.name))
    return found


def descendants(pid):
    """Every live descendant pid of `pid` (ccx runs in its own session, so
    the process group alone would miss it)."""
    seen = []
    queue = [int(pid)]
    while queue:
        current = queue.pop()
        for child in _children(current):
            if child not in seen and child != int(pid):
                seen.append(child)
                queue.append(child)
    return seen


def tree_rss(pid):
    """Summed VmRSS of `pid` and all its descendants (bytes)."""
    total = 0
    for member in [int(pid)] + descendants(pid):
        status = _proc_status(member) or {}
        total += status.get("VmRSS", 0)
    return total


def kill_tree(pid, sig=signal.SIGKILL):
    """Signal a worker's process group and every descendant (any session)."""
    killed = []
    members = descendants(pid)
    try:
        os.killpg(os.getpgid(int(pid)), sig)
        killed.append(int(pid))
    except OSError:
        try:
            os.kill(int(pid), sig)
            killed.append(int(pid))
        except OSError:
            pass
    for member in members:
        try:
            try:
                os.killpg(os.getpgid(member), sig)
            except OSError:
                os.kill(member, sig)
            killed.append(member)
        except OSError:
            pass
    return killed


def _peak_rss(pid, stop, interval=0.25):
    """Peak RSS of the worker's whole process tree (worker + gmsh/ccx).

    max(worker VmHWM, highest sampled sum of VmRSS over the tree); ccx runs
    in its own session, so descendants are followed by parent pid.
    """
    peak = 0
    while not stop.is_set():
        status = _proc_status(pid)
        if status is None:
            break
        peak = max(peak, status.get("VmHWM", 0), tree_rss(pid))
        stop.wait(interval)
    return peak


# ------------------------------------------ worker registry / stop flag
CAMPAIGN_DIR = "campaign"
WORKERS_FILE = "workers.jsonl"
STOP_FLAG = "stop.flag"


def workers_path(root):
    return Path(root) / CAMPAIGN_DIR / WORKERS_FILE


def stop_flag_path(root):
    return Path(root) / CAMPAIGN_DIR / STOP_FLAG


def registry_root(variant_dir):
    """<root>/variants/<hash> -> <root> (the run directory owning the row)."""
    variant_dir = Path(variant_dir)
    if variant_dir.parent.name == "variants":
        return variant_dir.parent.parent
    return variant_dir


def register_worker(root, pid, job_path=None):
    """Append one spawned worker (pid, pgid, job) to <root>/campaign/workers.jsonl."""
    try:
        pgid = os.getpgid(int(pid))
    except OSError:
        pgid = int(pid)
    entry = {"pid": int(pid), "pgid": int(pgid), "job": str(job_path or ""),
             "owner": os.getpid(), "started": time.time()}
    path = workers_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + chr(10))
    except OSError:
        pass
    return entry


def read_workers(root):
    path = workers_path(root)
    entries = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries
    for line in lines:
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries


def clear_stop_flags(root):
    """T-225: a launch that actually starts clears the Stop it resumes from:
    its own <root>/campaign/stop.flag and, for a pilot-<token> run dir, the
    work directory's flag written by the same Stop (the guard also looks at
    ancestors, and a quick Resume would otherwise see it as new)."""
    root = Path(root)
    targets = [stop_flag_path(root)]
    if root.name.startswith("pilot-"):
        targets.append(stop_flag_path(root.parent))
    cleared = []
    for path in targets:
        try:
            path.unlink()
            cleared.append(str(path))
        except OSError:
            pass
    return cleared


def write_stop_flag(root, reason="stopped by user"):
    path = stop_flag_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"epoch": time.time(), "reason": reason,
                                "pid": os.getpid()}) + chr(10), encoding="utf-8")
    return path


def _flag_epoch(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return float(payload.get("epoch") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        try:
            return Path(path).stat().st_mtime
        except OSError:
            return None


def stop_requested(path, since=0.0, levels=3):
    """True when <path or an ancestor up to `levels`>/campaign/stop.flag was
    written at or after `since` (a flag older than this run is ignored)."""
    current = Path(path)
    for _ in range(levels + 1):
        epoch = _flag_epoch(stop_flag_path(current))
        if epoch is not None and epoch >= float(since or 0) - 1.0:
            return True
        if current.parent == current:
            break
        current = current.parent
    return False


class CampaignGuard:
    """T-223 defence in depth for one campaign process.

    - stop flag: no new sample starts once <workdir>/campaign/stop.flag is
      newer than the campaign;
    - memory watchdog: below the reserve no new sample starts; below half
      the reserve the newest running sample is killed and marked R001.
    """

    def __init__(self, root, started=None, meminfo_path=None, reserve=None,
                 interval=1.0, wait_s=120.0, enabled=True):
        self.root = Path(root)
        self.started = float(started if started is not None else time.time())
        self.meminfo_path = meminfo_path
        info = mesh_advisor.meminfo(meminfo_path) or {}
        self.reserve = int(reserve if reserve is not None
                           else mesh_advisor.reserve_bytes(info.get("total")))
        self.interval = float(interval)
        self.wait_s = float(wait_s)
        self.enabled = bool(enabled)
        self.lock = threading.Lock()
        self.active = {}
        self.oom = set()
        self.events = []
        self.memory_stopped = False
        self._halt = threading.Event()
        self._thread = None

    # -- state
    def available(self):
        info = mesh_advisor.meminfo(self.meminfo_path)
        return info["available"] if info else None

    def stopped(self):
        return stop_requested(self.root, self.started)

    def memory_low(self):
        if not self.enabled:
            return False
        available = self.available()
        return available is not None and available < self.reserve

    def note(self, text):
        with self.lock:
            self.events.append({"epoch": time.time(), "text": text})
        print("optifem: memory watchdog: %s" % text, file=sys.stderr, flush=True)

    def may_launch(self):
        """'ok' | 'stop' (stop flag) | 'memory' (stayed low, launching ends)."""
        if self.stopped():
            return "stop"
        if not self.memory_low():
            return "ok"
        self.note("MemAvailable below the %s reserve; not launching new samples"
                  % mesh_advisor.format_bytes(self.reserve))
        deadline = time.time() + self.wait_s
        while time.time() < deadline:
            if self.stopped():
                return "stop"
            if not self.memory_low():
                return "ok"
            with self.lock:
                busy = bool(self.active)
            if not busy:
                break
            time.sleep(min(2.0, self.interval * 2))
        if self.memory_low():
            self.memory_stopped = True
            self.note("memory stayed below the reserve; stopped launching (rows "
                      "stay pending and resumable)")
            return "memory"
        return "ok"

    # -- registry
    def register(self, process, job_path=None):
        with self.lock:
            self.active[process.pid] = {"process": process, "started": time.time(),
                                        "job": str(job_path or "")}

    def unregister(self, pid):
        with self.lock:
            self.active.pop(pid, None)

    def killed_for_memory(self, pid):
        with self.lock:
            return pid in self.oom

    # -- watchdog
    def check_once(self):
        if not self.enabled:
            return None
        available = self.available()
        if available is None or available >= self.reserve / 2.0:
            return None
        with self.lock:
            candidates = sorted(self.active.items(),
                                key=lambda item: item[1]["started"], reverse=True)
            candidates = [item for item in candidates if item[0] not in self.oom]
        if not candidates:
            return None
        pid, entry = candidates[0]
        with self.lock:
            self.oom.add(pid)
        self.note("MemAvailable %s < half the %s reserve: killed run pid %d (%s)"
                  % (mesh_advisor.format_bytes(available),
                     mesh_advisor.format_bytes(self.reserve), pid, entry["job"]))
        kill_tree(pid)
        return pid

    def start(self):
        if not self.enabled or self._thread is not None:
            return self

        def loop():
            while not self._halt.wait(self.interval):
                try:
                    self.check_once()
                except Exception:
                    pass

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._halt.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._thread = None

    def summary(self):
        with self.lock:
            return {"reserve_bytes": self.reserve, "memory_stopped": self.memory_stopped,
                    "oom_killed": len(self.oom), "events": list(self.events),
                    "stop_requested": self.stopped()}


def _run_one(command, job_path, workdir, timeout, stub=False, guard=None,
             registry=None):
    stdout_path = Path(workdir) / "worker.log"
    # T-226: per-sample time on the monotonic clock (a suspend never counts).
    started = time.monotonic()
    with open(stdout_path, "w", encoding="utf-8") as log:
        arguments = [str(job_path)] if stub else [worker_payload(job_path)]
        process = subprocess.Popen(
            command + arguments, cwd=str(ROOT),
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            env=childenv.env_for(command, PYTHONPATH=str(ROOT / "Mod")))
        # T-223: the worker runs in its own session with cwd outside the
        # workdir, so --stop needs its pid/pgid on record.
        register_worker(registry if registry is not None else registry_root(workdir),
                        process.pid, job_path)
        if guard is not None:
            guard.register(process, job_path)
        stop = threading.Event()
        peak = {"value": 0}

        def monitor():
            peak["value"] = _peak_rss(process.pid, stop)

        thread = threading.Thread(target=monitor, daemon=True)
        thread.start()
        timed_out = False
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(process.pid)
            returncode = process.wait()
        stop.set()
        thread.join(timeout=2)
        oom = bool(guard is not None and guard.killed_for_memory(process.pid))
        if guard is not None:
            guard.unregister(process.pid)
    wall = time.monotonic() - started
    log_text = stdout_path.read_text(encoding="utf-8", errors="replace")
    if oom:
        log_text += "\n%s\n" % OOM_TEXT
    return {"returncode": returncode, "timed_out": timed_out, "wall_time": wall,
            "peak_rss": peak["value"], "log": log_text, "oom": oom}


DEFAULT_TIMEOUT_S = 1800


def effective_timeout(study=None, timeout=None):
    """(seconds, source) of the per-sample solver timeout (T-225).

    The CLI flag (--timeout, which the Run tab always passes) wins over
    study.solver.timeout_s, which wins over the 1800 s default. The clock is
    process.wait(timeout=...), i.e. time.monotonic: system suspend does not
    count against it.
    """
    try:
        if timeout is not None and int(timeout) > 0:
            return int(timeout), "cli"
    except (TypeError, ValueError):
        pass
    value = ((study or {}).get("solver") or {}).get("timeout_s")
    try:
        if value is not None and int(value) > 0:
            return int(value), "study"
    except (TypeError, ValueError):
        pass
    return DEFAULT_TIMEOUT_S, "default"


HOST_LABEL_ENV = "OPTIFEM_HOST_LABEL"


def measurement_host(environ=None):
    """Where a measurement was taken (T-245): OPTIFEM_HOST_LABEL (set for an
    offload container to the remote host's name), else this machine's name."""
    import socket
    environ = os.environ if environ is None else environ
    label = str(environ.get(HOST_LABEL_ENV) or "").strip()
    if label:
        return label[:64]
    try:
        return socket.gethostname() or None
    except OSError:
        return None


def record_measurement(store, run_id, study=None, host=None):
    """study.db measurement record of one finished row (T-245, G-129): its
    peak RSS with elements, nodes, order, size, contact type and part count
    from the run folder. False when the row has no usable peak (it never
    reached the solver) or the record cannot be written."""
    try:
        with store._lock:
            row = store.get_row(run_id)
            if not row or not row.get("peak_rss_bytes"):
                return False
            if row.get("result_path"):
                run_dir = Path(row["result_path"]).parent
            else:
                run_dir = study_db.variant_dir(store.path.parent, row) / "run"
            record = mesh_advisor.measurement_from_run(
                row, run_dir, study=study,
                host=host if host is not None else measurement_host())
            if record is None:
                return False
            return study_db.record_measurement(store.connection, record)
    except Exception:
        return False


def record_peak(store, run_id, peak_bytes, study=None):
    """study.db runs.peak_rss_bytes for one row (T-223, core.db migration),
    plus its measurement record (T-245)."""
    from OptiFEM.core import db as db_mod
    try:
        with store._lock:
            db_mod.record_peak_rss(store.connection, run_id, peak_bytes)
    except Exception:
        return False
    record_measurement(store, run_id, study=study)
    return True


def stage_calibration(roots, study):
    """The first calibration found in `roots` (run directory, its parent...)."""
    for candidate in roots or []:
        if not candidate:
            continue
        try:
            calib = mesh_advisor.calibration(candidate, study)
        except Exception:
            calib = None
        if calib:
            return calib
    return None


def model_volume(study, base_document):
    """Volume (mm3) of the study parts in a temporary copy of the model, or
    None (no FreeCAD in this process, no model, no solids).

    T-231 (G-112): the launch guard needs a volume to estimate the elements
    when no run of the study exists yet. The source is never opened in place.
    """
    import tempfile
    try:
        import FreeCAD
        from OptiFEM.core import document
    except Exception:
        return None
    try:
        source = Path(base_document)
        if not source.is_file():
            return None
    except (TypeError, OSError):
        return None
    work = Path(tempfile.mkdtemp(prefix="optifem-volume-"))
    doc = None
    try:
        doc = document.open_base(source, work)
        try:
            doc.recompute()
        except Exception:
            pass
        info = mesh_advisor.document_bbox(doc, study)
        return (info or {}).get("volume_mm3")
    except Exception:
        return None
    finally:
        if doc is not None:
            try:
                FreeCAD.closeDocument(doc.Name)
            except Exception:
                pass
        shutil.rmtree(str(work), ignore_errors=True)


# ------------------------------------------- design volumes (T-232, G-113)
VOLUME_CACHE = "design-volumes.json"
BASE_KEY = "base"


def _open_copy(source, work):
    """Open a temporary copy of `source` (hidden where FreeCAD allows it)."""
    import FreeCAD
    source = Path(source).resolve()
    copy = Path(work) / source.name
    if copy.resolve() == source:
        raise ValueError("refusing to open the source document in place")
    shutil.copy2(str(source), str(copy))
    try:
        return FreeCAD.openDocument(str(copy), True)
    except TypeError:
        return FreeCAD.openDocument(str(copy))


def _part_names(study, doc):
    names = [str(part.get("name")) for part in (study or {}).get("parts") or []
             if isinstance(part, dict) and part.get("name")]
    if names:
        return names
    try:
        from OptiFEM.core import parts as parts_mod
        return [str(ref.name) for ref in parts_mod.list_solids(doc)]
    except Exception:
        return []


def evaluate_volumes(study, base_document, value_sets):
    """CAD volume (mm3) of the study parts for each value mapping, or None
    when the CAD cannot be evaluated here (no FreeCAD, no model).

    One temporary copy of the model is opened (never the source), each
    mapping's bindings are written as the worker writes them, the copy is
    recomputed and the parts' Shape.Volume summed (core.mass.shape_volumes,
    as the worker's mass does). `None` in `value_sets` means the base model
    as saved and must come first. A design that does not recompute gives
    None in its slot.
    """
    import tempfile
    try:
        import FreeCAD
        from OptiFEM.core import document, mass as mass_mod
        from OptiFEM.core import parts as parts_mod
    except Exception:
        return None
    try:
        source = Path(base_document)
        if not source.is_file():
            return None
    except (TypeError, OSError):
        return None
    work = Path(tempfile.mkdtemp(prefix="optifem-volumes-"))
    doc = None
    results = []
    try:
        try:
            doc = _open_copy(source, work)
        except Exception:
            return None
        names = _part_names(study, doc)
        for values in value_sets:
            volume = None
            try:
                if values is not None:
                    payload, _held = job_parameters(study, values)
                    for parameter in payload:
                        ref = document.binding_ref(parameter["binding"],
                                                   parameter["binding"].get("name") or "?")
                        document.write_parameter(doc, ref, parameter["value"])
                if document.recompute(doc):
                    invalid = [obj for obj in getattr(doc, "Objects", [])
                               if "Invalid" in (getattr(obj, "State", None) or [])]
                    if not invalid:
                        try:
                            solids = parts_mod.list_solids(doc)
                        except Exception:
                            solids = []
                        total = sum(mass_mod.shape_volumes(doc, names, solids).values())
                        volume = float(total) if total > 0 else None
            except Exception:
                volume = None
            results.append(volume)
        return results
    finally:
        if doc is not None:
            try:
                FreeCAD.closeDocument(doc.Name)
            except Exception:
                pass
        shutil.rmtree(str(work), ignore_errors=True)


def _file_sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except (OSError, TypeError):
        return None


def _read_volume_cache(path, sha, parts):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(payload, dict) or payload.get("document_sha256") != sha \
            or payload.get("parts") != parts:
        return {}
    volumes = payload.get("volumes") or {}
    return {str(key): float(value) for key, value in volumes.items()
            if isinstance(value, (int, float)) and value > 0}


def cached_volumes(study, base_document, value_sets, cache_dir=None,
                   evaluator=None, write=True):
    """({key: volume or None}, cad_available) for the base model (key
    "base") and each value mapping (key = canonical parameter hash).

    Volumes are cached per parameter hash in <cache_dir>/design-volumes.json,
    keyed by the model's SHA-256 and the study parts (a changed model
    invalidates the cache). `evaluator` (tests) replaces evaluate_volumes.
    """
    evaluator = evaluator or (lambda sets: evaluate_volumes(study, base_document, sets))
    sha = _file_sha(base_document)
    parts = sorted(str(part.get("name")) for part in (study or {}).get("parts") or []
                   if isinstance(part, dict) and part.get("name"))
    cache_path = Path(cache_dir) / VOLUME_CACHE if cache_dir else None
    known = _read_volume_cache(cache_path, sha, parts) if (cache_path and sha) else {}
    keys = [BASE_KEY] + [study_db.canonical_hash(values) for values in value_sets]
    todo, todo_keys, seen = [], [], set()
    for key, values in zip(keys, [None] + list(value_sets)):
        if key in known or key in seen:
            continue
        seen.add(key)
        todo.append(values)
        todo_keys.append(key)
    available = True
    if todo:
        if todo[0] is not None:
            # The base model must be evaluated before any value is written.
            todo.insert(0, None)
            todo_keys.insert(0, None)
        found = evaluator(todo)
        if found is None:
            available = False
            found = [None] * len(todo)
        for key, volume in zip(todo_keys, found):
            if key is not None and volume:
                known[key] = float(volume)
        if cache_path and sha and write and any(found):
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                write_json_atomic(cache_path, {
                    "document": str(base_document), "document_sha256": sha,
                    "parts": parts, "volumes": known,
                    "note": "T-232: CAD volume (mm3) of the study parts per "
                            "parameter hash; 'base' is the model as saved"})
            except OSError:
                pass
    return {key: known.get(key) for key in keys}, available


def design_volumes(study, base_document, values_list=None, bounds=False,
                   cache_dir=None, evaluator=None, base_volume=None, write=True,
                   source=None):
    """mesh_advisor.volume_basis() of the designs a stage will run.

    `values_list` are the planned samples (pilot, campaign, optimize DOE,
    infill or verify points). `bounds=True` evaluates the parameter-range
    corners instead (or in addition: the larger wins), for stages whose
    samples are not known before launch. `base_volume` (calibration or
    declared volumes) is used when the model itself cannot be evaluated;
    then the basis is base x VOLUME_FALLBACK_FACTOR and says so.
    """
    values_list = list(values_list or [])
    collected = {}

    def evaluate(sets):
        found, ok = cached_volumes(study, base_document, sets, cache_dir=cache_dir,
                                   evaluator=evaluator, write=write)
        collected.update(found)
        collected.setdefault("_available", ok)
        if not ok:
            collected["_available"] = False
            return None
        return [found.get(study_db.canonical_hash(values)) for values in sets]

    bases = []
    names = [variable["name"] for variable in mesh_advisor.sampled_variables(study)[1]]
    if values_list:
        volumes = evaluate(values_list)
        base = collected.get(BASE_KEY) or base_volume
        samples = [{"values": values, "hash": study_db.canonical_hash(values),
                    "volume_mm3": (volumes or [None] * len(values_list))[index]}
                   for index, values in enumerate(values_list)]
        bases.append(mesh_advisor.volume_basis(
            base, samples, source=source or "planned samples", names=names,
            evaluated=volumes is not None))
    if bounds or not values_list:
        corner = mesh_advisor.bound_volumes(study, evaluate)
        base = collected.get(BASE_KEY) or base_volume
        if corner is None:
            # Nothing is sampled: every design is the base model.
            if collected.get(BASE_KEY) is None:
                evaluate([])
                base = collected.get(BASE_KEY) or base_volume
            if collected.get(BASE_KEY):
                bases.append({"volume_mm3": float(base), "base_volume_mm3": float(base),
                              "ratio": 1.0, "source": "base model",
                              "text": "base model (no sampled parameter): V = %.0f mm3"
                                      % float(base),
                              "short": "base model", "largest": None,
                              "samples": 0, "evaluated": 1, "per_sample": {}})
            else:
                bases.append(mesh_advisor.volume_basis(base, [], source="designs"))
        else:
            for point in corner["points"]:
                point["hash"] = study_db.canonical_hash(point["values"])
            bases.append(mesh_advisor.volume_basis(
                base, corner["points"], source="parameter bounds",
                method=corner["method"], names=corner["names"],
                evaluated=corner.get("evaluated", True)))
    basis = mesh_advisor.largest_basis(*bases)
    if basis is not None:
        basis["cad_available"] = bool(collected.get("_available", True))
    return basis


def model_values(study):
    """The study's base design as a value mapping (each parameter's value)."""
    space = parameters.build_space(study)
    return {variable["name"]: variable.get("value") for variable in space.variables}


def memory_guard(study, workers, workdir=None, include_verify=False,
                 allow_overcommit=False, info=None, calib=None, volume_mm3=None,
                 volume_fn=None, volumes=None):
    """Launch guard (T-223): reduce workers to fit, or refuse.

    Returns (workers, plan). Raises RunnerMemoryError when one run does not
    fit and allow_overcommit is False.

    T-231 (G-112): never a blind admission. Without a measured peak for the
    study's (order, contact) the plan uses the conservative defaults with
    the estimated elements; `volume_fn` (called only when no calibration and
    no declared volume gives one) supplies the model volume. Without any
    volume at most 1 worker is admitted.
    """
    if calib is None and workdir:
        # The run directory first, then its parent: a pilot runs in
        # <workdir>/pilot-<token>, beside the earlier pilots.
        calib = stage_calibration((Path(workdir), Path(workdir).parent), study)
    if (volume_mm3 is None and volume_fn is not None
            and not (volumes or {}).get("volume_mm3")
            and not (calib or {}).get("volume_mm3")
            and not mesh_advisor.study_volume(study)):
        try:
            volume_mm3 = volume_fn()
        except Exception:
            volume_mm3 = None
    plan = mesh_advisor.launch_plan(study, workers, workdir=None,
                                    include_verify=include_verify, info=info,
                                    calib=calib, volume_mm3=volume_mm3,
                                    volume_info=volumes)
    if plan.get("refuse"):
        if allow_overcommit:
            print("optifem: WARNING --allow-memory-overcommit: %s; launching %d "
                  "worker(s) anyway, the machine may swap or hang"
                  % (plan["message"], int(workers or 1)), file=sys.stderr, flush=True)
            plan["overcommit"] = True
            return int(workers or 1), plan
        raise RunnerMemoryError("memory: %s" % plan["message"])
    if plan.get("reduced"):
        # T-227: the guard only ever lowers workers (threads per worker stay
        # as set; the per-run estimate does not depend on threads).
        plan["workers"] = max(1, min(int(plan["workers"]), int(workers or 1)))
        if allow_overcommit:
            print("optifem: WARNING --allow-memory-overcommit: %s; keeping %d "
                  "worker(s)" % (plan["message"], int(workers or 1)),
                  file=sys.stderr, flush=True)
            plan["overcommit"] = True
            return int(workers or 1), plan
        print("optifem: memory: %s" % plan["message"], file=sys.stderr, flush=True)
        return int(plan["workers"]), plan
    if plan.get("message"):
        print("optifem: memory: %s" % plan["message"], file=sys.stderr, flush=True)
    else:
        print("optifem: memory: %s" % plan.get("basis", "no basis"),
              file=sys.stderr, flush=True)
    if plan.get("basis") and plan.get("no_basis"):
        print("optifem: memory basis: %s" % plan["basis"], file=sys.stderr,
              flush=True)
    if plan.get("volume_basis"):
        print("optifem: memory volume: %s" % plan["volume_basis"], file=sys.stderr,
              flush=True)
    return int(workers or 1), plan


class ProbeGate:
    """T-231 (G-112): how many samples of one stage may run at once.

    With a measured memory basis the gate is just the worker limit. Without
    one the first sample runs alone as a probe; when it ends, `resolve()`
    returns (limit, still_probing) from the peak it recorded: the workers
    the budget allows (never above the setting), 0 to stop launching, or
    (1, True) when the probe measured nothing (failed before the solver).
    """

    def __init__(self, limit, probing=False, resolve=None, note=None, first=None):
        self.requested = max(1, int(limit or 1))
        # T-232: while probing, only the sample keyed `first` (the largest
        # planned design) may take the probe slot.
        self.first = first
        self.probing = bool(probing and resolve is not None)
        self.limit = 1 if self.probing else self.requested
        self.resolve = resolve
        self.running = 0
        self.probes = 0
        self.stopped = False
        self.events = []
        self._note = note
        self._cond = threading.Condition()
        if self.probing:
            self.note("no measured memory basis: the first sample runs alone "
                      "as a probe (workers 1 of %d)" % self.requested)

    def note(self, text):
        self.events.append(text)
        if self._note is not None:
            self._note(text)
        else:
            print("optifem: memory probe: %s" % text, file=sys.stderr, flush=True)

    def _waiting_for_first(self, key):
        return (self.probing and self.first is not None and self.probes == 0
                and key != self.first)

    def acquire(self, key=None):
        """Wait for a slot; False when launching has stopped."""
        with self._cond:
            while self.limit > 0 and (self.running >= self.limit
                                      or self._waiting_for_first(key)):
                self._cond.wait(1.0)
            if self.limit <= 0:
                return False
            self.running += 1
            return True

    def release(self, ran=True, key=None):
        with self._cond:
            self.running = max(0, self.running - 1)
            if key is not None and key == self.first:
                self.first = None
            if ran and self.probing:
                self.probes += 1
                try:
                    limit, still, text = self.resolve()
                except Exception as exc:
                    limit, still, text = 1, True, "probe not evaluated: %s" % exc
                self.probing = bool(still)
                self.limit = 1 if still else max(0, min(self.requested, int(limit)))
                self.stopped = self.limit <= 0
                self.note(text)
            self._cond.notify_all()

    def summary(self):
        return {"requested": self.requested, "limit": self.limit,
                "probing": self.probing, "probes": self.probes,
                "stopped": self.stopped, "events": list(self.events),
                "probe_sample": getattr(self, "probe_sample", None)}


def stage_gate(study, workers, roots, mesh=None, info_fn=None, enabled=True,
               calib=None, note=None, volumes=None, first=None):
    """ProbeGate for one stage of `study` at `mesh` (default: its effective
    mesh): probing when no measured peak exists for (order, contact).

    T-232: `volumes` (design_volumes()) sizes the post-probe plan for the
    largest planned design; `first` keys the sample that must be the probe
    (the largest design) where samples are acquired by key (_run_fea)."""
    workers = max(1, int(workers or 1))
    if not enabled:
        return ProbeGate(workers)
    mesh = mesh_settings.normalise(mesh) if mesh else mesh_settings.effective_mesh(study)
    size, order = float(mesh["size"]), int(mesh["order"])
    contact = mesh_advisor.contact_kind(study)
    if calib is None:
        calib = stage_calibration(roots, study)
    if mesh_advisor.has_memory_basis(calib, order, contact):
        return ProbeGate(workers)
    combo = mesh_advisor._combo_text(order, contact)

    def resolve():
        now = stage_calibration(roots, study)
        if not mesh_advisor.has_memory_basis(now, order, contact):
            return 1, True, ("the probe recorded no peak for %s (it did not "
                             "reach the solver); the next sample is a probe too"
                             % combo)
        info = info_fn() if info_fn is not None else None
        plan = mesh_advisor.memory_plan(size, order, workers, calib=now, info=info,
                                        contact=contact, volume_info=volumes)
        if plan.get("refuse"):
            return 0, False, ("probe measured: %s; no further sample starts "
                              "(rows stay pending and resumable)" % plan["message"])
        allowed = max(1, min(workers, int(plan.get("workers") or 1)))
        return allowed, False, ("probe measured (%s): ~%s per run; workers %d of %d"
                                % (plan.get("basis", ""),
                                   mesh_advisor.format_bytes(plan.get("per_run_bytes")),
                                   allowed, workers))

    return ProbeGate(workers, probing=True, resolve=resolve, note=note, first=first)


def probe_text(volumes):
    """'the probe is the largest planned sample (<label>, V = ...)' or ''."""
    largest = (volumes or {}).get("largest") or {}
    if not largest.get("hash"):
        return ""
    base = (volumes or {}).get("base_volume_mm3")
    ratio_text = (", %.2f x base" % (float(largest["volume_mm3"]) / float(base))
                  if base else "")
    return ("the probe is the largest planned sample (%s; V = %.0f mm3%s)"
            % (largest.get("label") or largest["hash"][:16],
               float(largest["volume_mm3"]), ratio_text))


def claim_row(store, worker, prefer=None, signature=study_db.RunStore._ANY):
    """store.claim(), except that the pending row whose param_hash is
    `prefer` is claimed first (T-232: the probe is the largest design).
    With a signature only rows of that signature are claimed (T-233)."""
    if prefer:
        with store._lock, store.connection:
            if signature is study_db.RunStore._ANY:
                row = store.connection.execute(
                    "SELECT run_id FROM runs WHERE status = 'pending' AND param_hash = ?",
                    (prefer,)).fetchone()
            else:
                row = store.connection.execute(
                    "SELECT run_id FROM runs WHERE status = 'pending' AND param_hash = ?"
                    " AND IFNULL(signature, '') = IFNULL(?, '')",
                    (prefer, signature)).fetchone()
            if row is not None:
                store.connection.execute(
                    "UPDATE runs SET status='running', attempt=attempt+1, worker=?,"
                    " started_at=?, finished_at=NULL, failure_code=NULL"
                    " WHERE run_id = ?", (worker, study_db._now(), row["run_id"]))
        if row is not None:
            return store.get_row(row["run_id"])
    if signature is study_db.RunStore._ANY:
        return store.claim(worker)
    return store.claim(worker, signature)


def prepare_variants(study, samples, seed=0):
    space = parameters.build_space(study)
    values = parameters.sample_lhs(space, samples, seed)
    encoded = [parameters.encode(space, row) for row in values]
    ordered = parameters.order_space_filling(encoded, encoded)
    ordered_values = [decode_with_space(space, row) for row in ordered]
    return space, ordered_values


def decode_with_space(space, row):
    return parameters.decode(space, row)


def measured_per_run_bytes(workdir):
    """Median size of completed run dirs; None when nothing has completed."""
    sizes = []
    for result in Path(workdir).glob("variants/*/run/result.json"):
        total = 0
        for path in result.parent.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
        sizes.append(total)
    return int(statistics.median(sizes)) if sizes else None


# ------------------------------------------- fresh start / resume (T-235)
def new_run_token():
    """A fresh token for one solve: the runner writes it into job.json and
    the worker copies it into result.json, so a result.json that survived
    from an earlier solve of the same variant is never taken for this one."""
    import uuid
    return uuid.uuid4().hex


def write_job(job_path, job):
    """Write a job.json with a fresh run token (T-235)."""
    job = dict(job, run_token=new_run_token())
    Path(job_path).write_text(json.dumps(job, indent=2) + chr(10), encoding="utf-8")
    return job


def retire_run(variant_dir, signature=None, keep=None):
    """Clear <variant>/run before a solve or a fresh Start (T-235, G-116).

    A complete result (result_signature.check_result) is moved aside
    atomically to <variant>/run.previous (one generation: an older
    run.previous is replaced); anything else there (a failed or killed
    solve: partial job.frd/job.dat, a stale result.json) is deleted, keeping
    the last good run.previous. keep: the caller's earlier verdict (taken
    before it rewrote job.json with a new run token). Returns "kept",
    "discarded" or None."""
    variant_dir = Path(variant_dir)
    run = variant_dir / "run"
    if not run.exists():
        return None
    if keep is None:
        keep = result_signature.check_result(variant_dir, signature)["ok"]
    if keep:
        previous = variant_dir / result_signature.PREVIOUS_DIR
        if previous.exists():
            shutil.rmtree(previous, ignore_errors=True)
        os.rename(str(run), str(previous))
        return "kept"
    shutil.rmtree(run, ignore_errors=True)
    if run.exists():
        # Something could not be removed: at least no result.json survives.
        try:
            (run / result_signature.RESULT_NAME).unlink()
        except OSError:
            pass
    return "discarded"


def _row_pid(row):
    worker = row.get("worker") or ""
    if "@" not in worker:
        return 0
    try:
        return int(worker.rsplit("@", 1)[1])
    except ValueError:
        return 0


def reconcile_running(store):
    """Dead owners -> pending (attempt+1); live owners are left alone."""
    reconciled = kept = 0
    for row in store.rows():
        if row["status"] != "running":
            continue
        pid = _row_pid(row)
        alive = False
        if pid:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        if alive and pid != os.getpid():
            kept += 1
            continue
        store.reconcile(row["run_id"])
        reconciled += 1
    return reconciled, kept


def prune_bulk(store, workdir, keep_bulk, result_name="result.json"):
    """Delete bulk files beyond the newest keep_bulk completed variants."""
    if keep_bulk is None or keep_bulk < 0:
        return 0
    workdir = Path(workdir)
    done = [row for row in store.rows() if row["status"] == "done"]
    pruned = 0
    for row in done[:max(0, len(done) - int(keep_bulk))]:
        variant_dir = study_db.variant_dir(workdir, row)
        if not variant_dir.is_dir():
            continue
        result_path = variant_dir / "run" / result_name
        if result_path.is_file():
            # T-235: a result whose solver files were pruned stays complete.
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and not payload.get("pruned"):
                    payload["pruned"] = True
                    write_json_atomic(result_path, payload)
            except (OSError, ValueError):
                pass
        for path in sorted(variant_dir.rglob("*"), reverse=True):
            if path.is_file():
                if path.name in (result_name, "job.json"):
                    continue
                path.unlink()
            elif path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    pass
        pruned += 1
    return pruned


# ------------------------------------------------------ live progress (T-226)
PROGRESS_FILE = "progress.json"
PROGRESS_SCHEMA = "optifem/progress/v1"
PROGRESS_HEARTBEAT_S = 10.0
ETA_WINDOW = 10
ETA_RANGE_SPREAD = 0.25


def progress_path(store_dir):
    """<store>/campaign/progress.json: the live progress of one store."""
    return Path(store_dir) / CAMPAIGN_DIR / PROGRESS_FILE


def boot_id():
    """Kernel boot id: a monotonic stamp is only comparable within one boot."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def write_json_atomic(path, payload):
    """Write JSON through a temp file and os.replace (readers never see half)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%d.%d.tmp" % (path.name, os.getpid(),
                                            threading.get_ident()))
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=1, sort_keys=True) + chr(10))
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    os.replace(str(tmp), str(path))
    return path


def read_progress(path):
    """The progress payload at path (a store dir or the file), or None."""
    path = Path(path)
    if path.is_dir():
        path = progress_path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != PROGRESS_SCHEMA:
        return None
    payload["path"] = str(path)
    return payload


def phase_of(store_dir):
    """doe / infill / verify / convergence / campaign from an optimize (or
    T-238 convergence level) store directory."""
    store_dir = Path(store_dir)
    names = (store_dir.name, store_dir.parent.name)
    if store_dir.parent.name == "convergence" or store_dir.name == "convergence":
        return "convergence"
    if any(name.startswith("verify") for name in names):
        return "verify"
    if store_dir.name.startswith("infill"):
        return "infill"
    if store_dir.name == "doe":
        return "doe"
    return "campaign"


class ProgressTracker:
    """Writes <store>/campaign/progress.json on every sample start/finish and
    on a heartbeat (T-226). Counts cover THIS stage's planned samples only;
    rows already finished when the stage starts (resume, cache) count as done
    and are flagged 'reused'. Per-sample durations come from a monotonic
    clock, so a suspend never inflates them.
    """

    def __init__(self, store_dir, stage, planned, phase=None, root=None,
                 token=None, mesh=None, workers=1, initial=None, plan=None,
                 prior=None, clock=None, wallclock=None,
                 heartbeat_s=PROGRESS_HEARTBEAT_S, extra=None):
        self.path = progress_path(store_dir)
        self.clock = clock or time.monotonic
        self.wallclock = wallclock or time.time
        self.heartbeat_s = heartbeat_s
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        initial = dict(initial or {})
        self.status = {}
        for digest in planned:
            self.status.setdefault(str(digest), "pending")
        self.reused = 0
        for digest, state in initial.items():
            digest = str(digest)
            if digest not in self.status:
                continue
            if state in ("done", "failed", "skipped"):
                self.status[digest] = state
                if state == "done":
                    self.reused += 1
        self.running_since = {}
        previous = read_progress(self.path) or {}
        same = (previous.get("stage") == stage and previous.get("mesh") == mesh
                and previous.get("phase") == (phase or phase_of(store_dir)))
        # A resumed stage keeps the measured durations of its earlier part.
        self.sample_times = [float(item) for item in
                             (previous.get("sample_times") or [])] if same else []
        self.heartbeat = 0
        now = self.clock()
        self.started_mono = now
        self.last_event_mono = now
        self.meta = {
            "schema": PROGRESS_SCHEMA, "stage": stage,
            "phase": phase or phase_of(store_dir),
            "store": str(Path(store_dir)), "root": str(Path(root or store_dir)),
            "token": token, "pid": os.getpid(), "boot_id": boot_id(),
            "mesh": mesh, "workers": int(workers or 1),
            "plan": list(plan or []), "prior_s": None, "prior_source": None,
            "started_epoch": self.wallclock(), "started_mono": now,
            "hashes": list(self.status),
        }
        if prior:
            self.meta["prior_s"] = prior.get("time_per_run_s")
            self.meta["prior_source"] = prior.get("source")
        if extra:
            self.meta.update(extra)
        self.state = "running"

    # -- events
    def set_workers(self, workers):
        with self._lock:
            self.meta["workers"] = int(workers or 1)
            self.write()

    def start(self, digest):
        with self._lock:
            digest = str(digest)
            self.status[digest] = "running"
            self.running_since[digest] = self.clock()
            self.last_event_mono = self.clock()
            self.write()

    def finish(self, digest, status, wall_s=None):
        with self._lock:
            digest = str(digest)
            begun = self.running_since.pop(digest, None)
            if status not in ("done", "failed", "skipped"):
                status = "failed"
            self.status[digest] = status
            if wall_s is None and begun is not None:
                wall_s = self.clock() - begun
            if status in ("done", "failed") and wall_s and float(wall_s) > 0:
                self.sample_times.append(round(float(wall_s), 3))
                self.sample_times = self.sample_times[-50:]
            self.last_event_mono = self.clock()
            self.write()

    def release(self, digest):
        """A sample killed by Stop goes back to pending (resumable)."""
        with self._lock:
            digest = str(digest)
            self.running_since.pop(digest, None)
            self.status[digest] = "pending"
            self.last_event_mono = self.clock()
            self.write()

    # -- output
    def counts(self):
        counts = {key: 0 for key in ("pending", "running", "done", "failed",
                                     "skipped")}
        for state in self.status.values():
            counts[state] = counts.get(state, 0) + 1
        counts["total"] = len(self.status)
        return counts

    def payload(self):
        with self._lock:
            now = self.clock()
            data = dict(self.meta)
            data.update(self.counts())
            data.update({
                "reused": self.reused, "state": self.state,
                "sample_times": list(self.sample_times),
                "running_mono": sorted(self.running_since.values()),
                "heartbeat": self.heartbeat, "heartbeat_mono": now,
                "last_event_mono": self.last_event_mono,
                "updated_epoch": self.wallclock()})
            return data

    def write(self):
        with self._lock:
            try:
                write_json_atomic(self.path, self.payload())
            except OSError:
                pass

    def beat(self):
        with self._lock:
            self.heartbeat += 1
            self.write()

    def begin(self):
        self.write()
        if self.heartbeat_s and self.heartbeat_s > 0:
            def loop():
                while not self._stop.wait(self.heartbeat_s):
                    self.beat()
            self._thread = threading.Thread(target=loop, daemon=True)
            self._thread.start()
        return self

    def close(self, state="finished"):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        with self._lock:
            self.state = state
            self.running_since = {}
            for digest, value in list(self.status.items()):
                if value == "running":
                    self.status[digest] = "pending"
            self.write()


def _quantile(values, q):
    values = sorted(values)
    if not values:
        return None
    position = (len(values) - 1) * float(q)
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def eta_estimate(remaining, workers, durations=(), inflight=(), prior_s=None,
                 prior_source=None, later=(), window=ETA_WINDOW):
    """Time left for `remaining` samples (T-226).

    ETA = remaining / effective workers x median per-sample time of the last
    `window` finished samples of this stage, minus the time the running
    samples already spent (both monotonic). Before any sample finishes the
    mesh estimate `prior_s` is used and the result is labelled 'estimate'.
    `later` adds later phases: [{"total", "workers", "scale"}], each sample
    costing scale x the per-sample time (verify: the elements ratio).
    Returns {eta_s, low_s, high_s, basis, median_s, samples, reason}.
    """
    remaining = max(0, int(remaining or 0))
    recent = [float(item) for item in list(durations or [])[-int(window):]
              if item and float(item) > 0]
    if recent:
        per = statistics.median(recent)
        basis = "measured"
        if len(recent) >= 3:
            low_per, high_per = _quantile(recent, 0.25), _quantile(recent, 0.75)
        else:
            low_per, high_per = min(recent), max(recent)
    elif prior_s and float(prior_s) > 0:
        per = float(prior_s)
        basis = "estimate"
        low_per, high_per = per, per
    else:
        return {"eta_s": None, "low_s": None, "high_s": None, "basis": None,
                "median_s": None, "samples": 0,
                "reason": ("no sample finished yet and no mesh estimate"
                           if remaining else "nothing left")}

    def total_for(per_sample):
        spent = [min(max(0.0, float(item)), 0.95 * per_sample)
                 for item in (inflight or [])]
        effective = max(1, min(int(workers or 1), remaining)) if remaining else 1
        work = max(0.0, remaining * per_sample - sum(spent))
        seconds = work / effective
        for phase in later or ():
            count = int(phase.get("total") or 0)
            if count <= 0:
                continue
            lane = max(1, min(int(phase.get("workers") or 1), count))
            seconds += count * per_sample * float(phase.get("scale") or 1.0) / lane
        return seconds

    eta = total_for(per)
    low, high = total_for(low_per), total_for(high_per)
    if per > 0 and (high_per - low_per) / per <= ETA_RANGE_SPREAD:
        low = high = eta
    return {"eta_s": round(eta, 1), "low_s": round(low, 1), "high_s": round(high, 1),
            "basis": basis, "median_s": round(per, 3), "samples": len(recent),
            "source": prior_source if basis == "estimate" else "this stage",
            "reason": None}


def progress_view(progress, now_mono=None, current_boot=None, finished=None):
    """Counts, ages and ETA of one progress payload, as --status reports them.

    Ages use the monotonic clock of the same boot (suspend does not count);
    after a reboot they fall back to wall-clock time.
    """
    progress = progress or {}
    now_mono = time.monotonic() if now_mono is None else float(now_mono)
    same_boot = (current_boot if current_boot is not None else boot_id()) == \
        progress.get("boot_id")
    if same_boot and progress.get("heartbeat_mono") is not None:
        heartbeat_age = max(0.0, now_mono - float(progress["heartbeat_mono"]))
        event_age = max(0.0, now_mono - float(progress.get("last_event_mono")
                                              or progress["heartbeat_mono"]))
        inflight = [max(0.0, now_mono - float(item))
                    for item in progress.get("running_mono") or []]
    else:
        heartbeat_age = max(0.0, time.time() - float(progress.get("updated_epoch")
                                                     or time.time()))
        event_age = heartbeat_age
        inflight = []
    total = int(progress.get("total") or 0)
    done = int(progress.get("done") or 0)
    failed = int(progress.get("failed") or 0)
    skipped = int(progress.get("skipped") or 0)
    running = int(progress.get("running") or 0)
    remaining = max(0, total - done - failed - skipped)
    later = []
    plan = progress.get("plan") or []
    ids = [item.get("id") for item in plan]
    current = progress.get("plan_id")
    if current in ids:
        later = [item for item in plan[ids.index(current) + 1:]]
    eta = eta_estimate(remaining, progress.get("workers") or 1,
                       progress.get("sample_times") or [], inflight,
                       progress.get("prior_s"), progress.get("prior_source"),
                       later=later)
    if finished:
        eta = dict(eta, eta_s=None, low_s=None, high_s=None,
                   reason="stage not running")
    return {"stage": progress.get("stage"), "phase": progress.get("phase"),
            "plan_id": current, "total": total, "done": done, "failed": failed,
            "skipped": skipped, "running": running,
            "pending": int(progress.get("pending") or 0),
            "reused": int(progress.get("reused") or 0),
            "ignored": int(progress.get("ignored") or 0),
            "reuse_text": progress.get("reuse_text"),
            "signature": progress.get("signature"),
            "workers": int(progress.get("workers") or 1),
            "mesh": progress.get("mesh"), "state": progress.get("state"),
            "token": progress.get("token"),
            "heartbeat_age_s": round(heartbeat_age, 1),
            "progress_age_s": round(event_age, 1),
            "eta_s": eta["eta_s"], "eta_low_s": eta["low_s"],
            "eta_high_s": eta["high_s"], "eta_basis": eta["basis"],
            "eta_reason": eta["reason"], "median_s": eta["median_s"],
            "eta_samples": eta["samples"], "eta_source": eta.get("source"),
            "path": progress.get("path"), "store": progress.get("store")}


def overall_fraction(phases):
    """Time-weighted completion over the phases of a stage (optimize: DOE,
    infill, verify). phases: [{total, done, workers, scale}] -> 0..1."""
    weights, parts = 0.0, 0.0
    for phase in phases or ():
        total = int(phase.get("total") or 0)
        if total <= 0:
            continue
        lane = max(1, min(int(phase.get("workers") or 1), total))
        weight = total * float(phase.get("scale") or 1.0) / lane
        finished = min(total, int(phase.get("done") or 0))
        weights += weight
        parts += weight * finished / total
    return (parts / weights) if weights > 0 else 0.0


def planned_volumes(study, base_document, space, variants, store, cache_dir,
                    calib_roots=(), evaluator=None):
    """design_volumes() of one batch: its valid variants (P002 coupling
    violations never run) plus rows of the store still pending or running."""
    planned, seen = [], set()
    for values in variants:
        if any(problem.startswith("P002")
               for problem in parameters.validate_values(space, values)):
            continue
        digest = study_db.canonical_hash(values)
        if digest not in seen:
            seen.add(digest)
            planned.append(values)
    try:
        for row in store.rows():
            if row["status"] in ("pending", "running") and row["param_hash"] not in seen:
                seen.add(row["param_hash"])
                planned.append(json.loads(row["parameters"]))
    except Exception:
        pass
    calib = stage_calibration(calib_roots, study) if calib_roots else None
    base = (calib or {}).get("volume_mm3") or mesh_advisor.study_volume(study)
    try:
        return design_volumes(study, base_document, planned, cache_dir=cache_dir,
                              evaluator=evaluator, base_volume=base)
    except Exception as exc:
        print("optifem: memory volume: planned designs not evaluated (%s)" % exc,
              file=sys.stderr, flush=True)
        return mesh_advisor.volume_basis(base, [], source="planned samples")


def run_batch(study_path, samples=10, workers=None, seed=0, resume=False,
              store_path=None, workdir=None, command=None, timeout=None,
              dry_run_command=None, stub=False, keep_bulk=None,
              disk_mode="refuse", per_run_bytes=None, retries=0,
              retry_backoff=0.5, allow_memory_overcommit=False,
              memory_check=None, meminfo_path=None, guard=None,
              timeout_s_source=None, clear_stop=False, progress_token=None,
              stage="campaign", progress_clock=None, threads_per_worker=1):
    """Run one batch; returns a summary dict and writes summary.json.

    T-226: <workdir>/campaign/progress.json carries the live counts of THIS
    batch (planned samples; rows already finished count as done, 'reused'),
    the workers in use and the measured per-sample times.

    T-223: memory_check (default: on unless stub) reduces workers to what
    fits MemAvailable - reserve, or raises RunnerMemoryError; the campaign
    guard honours <workdir>/campaign/stop.flag and the memory watchdog.

    T-227: every job runs ccx with threads_per_worker threads. An explicit
    workers x threads above the cores raises ValueError; a formula worker
    count is capped to floor(cores / threads). The memory guard may lower
    workers but never changes the threads.
    """
    # T-239: 'auto' threads = floor((cores - 2) / workers) once the memory
    # guard has set the workers.
    auto_threads = hardware.is_auto(threads_per_worker)
    threads_per_worker = 1 if auto_threads else int(threads_per_worker or 1)
    if threads_per_worker < 1:
        raise ValueError("threads per worker must be at least 1")
    study_path = Path(study_path).resolve()
    study = study_mod.load(study_path)
    base_document = Path(study["base_document"])
    if not base_document.is_absolute():
        base_document = (study_path.parent / base_document).resolve()
    workdir = Path(workdir or (study_path.parent / "s4-run")).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    measured = measured_per_run_bytes(workdir)
    per_run = per_run_bytes if per_run_bytes is not None else measured
    disk = disk_check(workdir, samples, per_run_bytes=per_run, mode=disk_mode)
    disk["per_run_source"] = ("override" if per_run_bytes is not None
                              else ("measured" if measured is not None else "default"))
    store_path = Path(store_path or (workdir / "study.db"))
    store = study_db.RunStore(store_path)

    hw = hardware.probe()
    cores = hardware.total_cores()
    if workers is not None:
        check = hardware.thread_check(threads_per_worker, workers, cores)
        if check["level"] == "error":
            raise ValueError("threads: %s" % check["message"])
    workers, plan = hardware.worker_plan(workers, hw)
    if plan.get("source") == "formula":
        workers = min(int(workers), hardware.max_workers_for(threads_per_worker,
                                                            cores))
        plan = dict(plan, workers=workers)
    if memory_check is None:
        memory_check = not stub
    memory = None
    volumes = None
    space, variants = prepare_variants(study, samples, seed)
    if memory_check:
        info = mesh_advisor.meminfo(meminfo_path) if meminfo_path else None
        # T-232 (G-113): the guard sizes one run for the LARGEST planned
        # design (this batch's samples plus rows still pending in the store),
        # not the base model.
        volumes = planned_volumes(study, base_document, space, variants, store,
                                  workdir, (workdir, workdir.parent))
        workers, memory = memory_guard(
            study, workers, workdir=workdir,
            allow_overcommit=allow_memory_overcommit, info=info,
            volume_fn=lambda: model_volume(study, base_document), volumes=volumes)
        plan = dict(plan, workers=workers, memory=memory)
        if memory.get("reduced") and not memory.get("overcommit"):
            plan["source"] = "memory"
    if auto_threads:
        threads_per_worker = hardware.auto_threads(
            max(1, min(int(workers), len(variants) or 1)), cores)
    threads = hardware.thread_plan(threads_per_worker, workers, cores)
    plan = dict(plan, threads=threads)
    resources_line = hardware.resources_text(
        max(1, min(int(workers), len(variants) or 1)), threads_per_worker,
        (memory or {}).get("per_run_bytes"), (memory or {}).get("budget_bytes"),
        cores, note=None if auto_threads else "threads as set")
    print("optifem: %s" % resources_line, file=sys.stderr, flush=True)
    print("optifem: threads: %d per worker \u00d7 %d worker(s) = %d of %d cores"
          % (threads["threads_per_worker"], threads["workers"],
             threads["total_threads"], cores), file=sys.stderr, flush=True)
    started_epoch = time.time()
    if guard is None:
        guard = CampaignGuard(workdir, started=started_epoch,
                              meminfo_path=meminfo_path, enabled=memory_check)
    guard.start()
    # T-231 (G-112): without a measured memory basis for this (order,
    # contact) the first sample runs alone; its peak then sets the workers.
    gate = stage_gate(
        study, workers, (workdir, workdir.parent),
        info_fn=lambda: mesh_advisor.meminfo(meminfo_path) if meminfo_path else None,
        enabled=bool(memory_check) and not allow_memory_overcommit,
        volumes=volumes)
    probe_state = {"hash": ((volumes or {}).get("largest") or {}).get("hash"),
                   "claimed": False}
    command = command or dry_run_command or cli_command()
    timeout_s, timeout_source = effective_timeout(study, timeout)
    if timeout_s_source is not None:
        timeout_source = timeout_s_source
    if clear_stop:
        # T-225: a launch (or --resume) clears the previous Stop only once it
        # actually starts: after the memory guard, never on a refusal.
        clear_stop_flags(workdir)

    source_before = hashlib.sha256(base_document.read_bytes()).hexdigest() if base_document.is_file() else ""

    # T-233 (G-115): one result signature (mesh, contact model, model file,
    # study inputs) for this batch; a row counts as done only with it.
    current = result_signature.for_study(study, base_document)
    signature = current["signature"]
    enqueued = 0
    skipped_coupling = []
    run_ids = {}
    reuse = {"reused": 0, "derived": 0, "ignored": [], "to_run": 0,
             "incomplete": 0, "kept_aside": 0, "incomplete_reasons": []}
    # T-235 (G-116): rows of dead owners are pending again before the plan,
    # on a fresh Start as on Resume (a live owner is left alone).
    reconcile_running(store)
    for values in variants:
        problems = parameters.validate_values(space, values)
        coupling = [problem for problem in problems if problem.startswith("P002")]
        row, row_plan = result_signature.resolve(store, values, current, workdir,
                                                 study, base_document)
        if coupling:
            skipped_coupling.append({"values": values, "reason": "; ".join(coupling)})
            store.finish(row["run_id"], "skipped", failure_code="P002",
                         wall_time=0.0)
            continue
        if row_plan["new"]:
            enqueued += 1
        reuse["ignored"].extend(reason for _row, reason in row_plan["ignored"])
        # T-235 (G-116): fresh Start = re-solve. A finished row of this
        # signature is reset to pending and its result moved aside BEFORE
        # any worker starts, so a Stop/crash/kill never leaves it 'done'
        # with old or partial files. Resume reuses a 'done' row only when
        # its result is complete and belongs to its latest solve.
        if not resume and row["status"] in ("done", "failed"):
            retired = retire_run(study_db.variant_dir(workdir, row), signature)
            if retired == "kept":
                reuse["kept_aside"] += 1
            store.reset_row(row["run_id"])
            row = store.get_row(row["run_id"])
        elif resume and row["status"] == "done":
            check = result_signature.check_result(
                study_db.variant_dir(workdir, row), signature)
            if not check["ok"]:
                reuse["incomplete"] += 1
                reuse["incomplete_reasons"].append(
                    result_signature.incomplete_text(check["reason"],
                                                     row["param_hash"]))
                store.reset_row(row["run_id"])
                row = store.get_row(row["run_id"])
        if row["status"] == "done":
            reuse["reused"] += 1
            if row_plan["derived"]:
                reuse["derived"] += 1
        elif row["status"] != "failed":
            reuse["to_run"] += 1
        run_ids[study_db.canonical_hash(values)] = row["run_id"]
    for row in store.rows():
        # An unfinished legacy row of an older batch has no result: this
        # batch takes it over (it gets this batch's signature).
        if row.get("signature") is None and row["status"] in ("pending", "running"):
            store.set_signature(row["run_id"], signature)

    reuse_line = result_signature.reuse_text(
        reuse["reused"], reuse["ignored"], reuse["to_run"],
        mesh_text=current.get("mesh_text"), resume=bool(resume),
        incomplete=reuse["incomplete"], kept_aside=reuse["kept_aside"],
        label=True)
    print("optifem: %s" % reuse_line, file=sys.stderr, flush=True)
    for text in reuse["incomplete_reasons"]:
        print("optifem: %s" % text, file=sys.stderr, flush=True)
    print("optifem: result signature %s (%s)"
          % (result_signature.short(signature), current.get("mesh_text")),
          file=sys.stderr, flush=True)

    planned = [study_db.canonical_hash(values) for values in variants]
    planned_set = set(planned)
    initial = {}
    variant_names = {}
    for row in store.rows():
        if row.get("signature") != signature:
            # Rows of other meshes/inputs are kept, never this batch's work.
            continue
        digest = row["param_hash"]
        variant_names[digest] = study_db.variant_name(row)
        if digest not in planned_set:
            if row["status"] not in ("pending", "running"):
                continue
            # An older pending row in this store is claimed by this batch too:
            # it is this stage's work.
            planned.append(digest)
            planned_set.add(digest)
        initial[digest] = row["status"]
    try:
        mesh_text = mesh_settings.text(mesh_settings.effective_mesh(study))
    except Exception:
        mesh_text = None
    prior = None
    if not stub:
        try:
            prior = mesh_advisor.run_time_estimate(study, workdir)
        except Exception:
            prior = None
    tracker = ProgressTracker(workdir, stage, planned, phase="campaign",
                              root=workdir, token=progress_token, mesh=mesh_text,
                              workers=workers, initial=initial, prior=prior,
                              clock=progress_clock,
                              extra={"threads_per_worker": threads_per_worker,
                                     "cores": cores,
                                     "total_threads": threads["total_threads"],
                                     "signature": signature,
                                     "variants": variant_names,
                                     "ignored": len(reuse["ignored"]),
                                     "incomplete": reuse["incomplete"],
                                     "kept_aside": reuse["kept_aside"],
                                     "reuse_text": reuse_line,
                                     "resources": resources_line}
                              ).begin()

    per_variant = {}
    lock = threading.Lock()
    variant_dirs = {}
    for row in store.rows():
        if row["status"] in ("done", "skipped") or row.get("signature") != signature:
            continue
        values = json.loads(row["parameters"])
        variant_dir = study_db.variant_dir(workdir, row)
        variant_dir.mkdir(parents=True, exist_ok=True)
        job = result_signature.stamp(
            study_to_job(study, values, base_document, variant_dir,
                         threads_per_worker=threads_per_worker), current)
        job_path = variant_dir / "job.json"
        write_job(job_path, job)
        variant_dirs[row["run_id"]] = (variant_dir, job_path)

    def work(worker_id):
        while True:
            if not gate.acquire():
                return
            state = {"ran": False}
            try:
                if not sample(worker_id, state):
                    return
            finally:
                gate.release(state["ran"])

    def sample(worker_id, state):
        # One sample; a bare return (None) ends this worker.
        while True:
            # T-223: the stop flag and the memory watchdog are checked before
            # every new sample, so --stop is final and a full machine stops
            # the campaign from adding load.
            if guard.may_launch() != "ok":
                return
            prefer = None
            if gate.probing and gate.probes == 0 and not probe_state["claimed"]:
                # T-232: the probe is the largest planned design, so its
                # measured peak covers the worst case before more workers start.
                prefer = probe_state["hash"]
            row = claim_row(store, "worker-%d@%d" % (worker_id, os.getpid()), prefer,
                            signature)
            if row is None:
                return
            if prefer:
                probe_state["claimed"] = True
                if row["param_hash"] == prefer:
                    gate.probe_sample = row["param_hash"]
                    gate.note(probe_text(volumes))
            tracker.start(row["param_hash"])
            variant_dir, job_path = variant_dirs.get(row["run_id"], (None, None))
            if variant_dir is None:
                variant_dir = study_db.variant_dir(workdir, row)
                variant_dir.mkdir(parents=True, exist_ok=True)
                values = json.loads(row["parameters"])
                job_path = variant_dir / "job.json"
                write_job(job_path, result_signature.stamp(
                    study_to_job(study, values, base_document, variant_dir,
                                 threads_per_worker=threads_per_worker),
                    current))
            result_path = variant_dir / "run" / "result.json"
            attempts = 1 + max(0, int(retries or 0))
            outcome = None
            code = None
            status = "done"
            detail = None
            used = 0
            for attempt_index in range(attempts):
                used = attempt_index + 1
                # T-235: every solve starts from an empty run/ (a complete
                # earlier result goes to run.previous, partial files go).
                retire_run(variant_dir, signature)
                try:
                    outcome = _run_one(command, job_path, variant_dir,
                                       timeout_s,
                                       stub=stub, guard=guard, registry=workdir)
                except Exception as exc:  # spawn failure / uncaught worker error
                    outcome = None
                    code, status = classify_exception(exc)
                    detail = "%s: %s" % (type(exc).__name__, exc)
                    # Persist the classification so the UI never shows UNKNOWN
                    # and the failure can be diagnosed from result.json.
                    try:
                        result_path.parent.mkdir(parents=True, exist_ok=True)
                        result_path.write_text(json.dumps(
                            {"status": "failed", "failure_code": "S009",
                             "wall_s": 0.0,
                             "error": {"type": type(exc).__name__,
                                       "message": str(exc)}},
                            indent=2) + chr(10), encoding="utf-8")
                    except OSError:
                        pass
                else:
                    status = "done"
                    code = None
                    if outcome.get("oom"):
                        code, status = OOM_CODE, "failed"
                        detail = OOM_TEXT
                    elif outcome["timed_out"]:
                        code, status = "S002", "failed"
                    elif outcome["returncode"] != 0:
                        code = classify_failure(outcome["log"], outcome["returncode"])
                        status = "failed"
                        if code == "UNKNOWN":
                            code = "S009"
                            detail = ("unclassified solver failure (exit %s)"
                                      % outcome.get("returncode"))
                    elif not result_path.is_file():
                        code = classify_failure(outcome["log"], outcome["returncode"])
                        status = "failed"
                    if not outcome.get("oom"):
                        detail = (outcome.get("log") or "")[-1000:]
                if status == "done":
                    break
                if outcome is not None and outcome.get("oom"):
                    break
                if guard.stopped():
                    break
                if attempt_index + 1 < attempts and is_retryable(code):
                    with lock:
                        store.bump_attempt(row["run_id"])
                    time.sleep(retry_backoff * (2 ** attempt_index))
                    continue
                break
            failure_exc = None
            if guard.stopped() and status == "failed" and code != OOM_CODE:
                # Killed by --stop: the row goes back to pending (resumable),
                # never counted as a solver failure.
                with lock:
                    store.reconcile(row["run_id"])
                tracker.release(row["param_hash"])
                return
            if status == "failed" and code:
                _stamp_result(result_path, code, detail)
                if code == OOM_CODE:
                    _stamp_oom(result_path)
            if status == "failed":
                failure_exc = _result_exception(result_path)
            with lock:
                store.finish(row["run_id"], status, failure_code=code,
                             result_path=str(result_path) if result_path.is_file() else None,
                             wall_time=outcome["wall_time"] if outcome else 0.0)
                if outcome and outcome.get("peak_rss"):
                    record_peak(store, row["run_id"], outcome["peak_rss"])
                tracker.finish(row["param_hash"], status,
                               outcome["wall_time"] if outcome else None)
                entry = {
                    "status": status, "failure_code": code, "attempts": used,
                    "wall_time": round(outcome["wall_time"], 3) if outcome else 0.0,
                    "peak_rss_bytes": outcome["peak_rss"] if outcome else 0,
                    "result_path": str(result_path) if result_path.is_file() else None,
                    "exception": failure_exc,
                    "parameters": json.loads(row["parameters"]),
                }
                if status != "done":
                    entry["message"] = failure_message(
                        code, command=" ".join(str(item) for item in (command or [])),
                        path=str(result_path),
                        exit_code=(outcome or {}).get("returncode"), detail=detail,
                        exception=failure_exc,
                        result_path=str(result_path) if result_path.is_file() else None)
                per_variant[row["run_id"]] = entry
            state["ran"] = True
            return True

    started = time.time()
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(work, range(workers)))
    finally:
        guard.stop()
        tracker.close("stopped" if guard.stopped() else "finished")
    wall = time.time() - started

    source_after = hashlib.sha256(base_document.read_bytes()).hexdigest() if base_document.is_file() else ""
    counts = store.counts(signature=signature)
    pruned = prune_bulk(store, workdir, keep_bulk)
    rows = store.rows()
    rss_by_worker = {}
    for row in rows:
        peak = (per_variant.get(row["run_id"]) or {}).get("peak_rss_bytes") or 0
        worker = row.get("worker") or "unknown"
        entry = rss_by_worker.setdefault(worker, {"peak_bytes": 0, "variants": 0})
        entry["peak_bytes"] = max(entry["peak_bytes"], peak)
        entry["variants"] += 1
    versions = {}
    for row in rows:
        if row.get("status") != "done" or not row.get("result_path"):
            continue
        try:
            payload = json.loads(Path(row["result_path"]).read_text(encoding="utf-8"))
            versions = payload.get("versions") or {}
        except Exception:
            versions = {}
        if versions:
            break
    warnings = version_warnings(versions) if versions else []
    for line in warnings:
        print("optifem: version warning: %s" % line, file=sys.stderr)
    summary = {
        "disk": disk,
        "versions": versions,
        "version_warnings": warnings,
        "pruned": pruned,
        "keep_bulk": keep_bulk,
        "rss_by_worker": rss_by_worker,
        "study": str(study_path),
        "store": str(store_path),
        "workers": workers,
        "worker_plan": plan,
        "threads": threads,
        "threads_per_worker": threads_per_worker,
        "resources": resources_line,
        "samples": samples,
        "seed": seed,
        "enqueued": enqueued,
        "wall_time": round(wall, 3),
        "counts": counts,
        "completed": counts.get("done", 0),
        "failed": counts.get("failed", 0),
        "skipped": counts.get("skipped", 0),
        "pending": counts.get("pending", 0) + counts.get("running", 0),
        "source_hash_before": source_before,
        "source_hash_after": source_after,
        "source_unchanged": bool(source_before) and source_before == source_after,
        "peak_rss_bytes": max((item.get("peak_rss_bytes") or 0)
                              for item in per_variant.values()) if per_variant else 0,
        "variants": [dict(item, run_id=run_id)
                     for run_id, item in sorted(per_variant.items())],
        "coupling_skips": skipped_coupling,
        "memory": memory,
        "memory_probe": gate.summary(),
        "memory_volume": ({key: value for key, value in volumes.items()
                           if key != "per_sample"} if volumes else None),
        "watchdog": guard.summary(),
        "stopped": guard.stopped(),
        "timeout_s": timeout_s,
        "timeout_source": timeout_source,
        # T-233: the batch's result signature and what was reused.
        "result_signature": {key: current.get(key) for key in
                             ("signature", "version", "components", "mesh",
                              "strategy")},
        "reuse": {"reused": reuse["reused"], "derived": reuse["derived"],
                  "ignored": len(reuse["ignored"]), "to_run": reuse["to_run"],
                  "incomplete": reuse["incomplete"],
                  "kept_aside": reuse["kept_aside"], "resume": bool(resume),
                  "text": reuse_line},
    }
    summary_path = workdir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + chr(10),
                            encoding="utf-8")
    summary["summary_path"] = str(summary_path)
    store.close()
    return summary


__all__ = ["classify_failure", "classify_exception", "residual_line",
           "CampaignGuard", "memory_guard", "RunnerMemoryError", "kill_tree",
           "ProbeGate", "stage_gate", "stage_calibration", "model_volume",
           "evaluate_volumes", "cached_volumes", "design_volumes", "planned_volumes",
           "claim_row", "probe_text", "job_parameters",
           "descendants", "tree_rss", "register_worker", "read_workers",
           "write_stop_flag", "clear_stop_flags", "stop_requested", "stop_flag_path", "workers_path",
           "record_peak", "record_measurement", "measurement_host", "OOM_CODE", "ProgressTracker", "progress_path",
           "read_progress", "eta_estimate", "progress_view", "overall_fraction",
           "write_json_atomic", "phase_of", "boot_id", "OOM_TEXT", "effective_timeout",
           "DEFAULT_TIMEOUT_S",
           "study_to_job",
           "prepare_variants", "run_batch",
           "cli_command", "worker_payload", "new_run_token", "write_job",
           "retire_run"]
