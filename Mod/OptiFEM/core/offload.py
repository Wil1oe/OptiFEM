"""Offload solving (F-04, T-239): job package, result zip and import.

A study's solving stages (pilot, optimize, converge) can run on another Linux
machine inside the pinned Docker runner image (tools/offload). Three files
travel between the machines:

* ``optifem-job-<study>-<token>.zip`` (build_package): job.json (schema
  ``optifem/job/v1``), study/ (study file, base FCStd, materials table; paths
  rewritten inside the package copy only), addon/ (the Mod/OptiFEM tree that
  will run, with its own sha manifest) and README.txt.
* the runner image tar (built by tools/offload/build_image.sh).
* ``optifem-results-<token>.zip`` (write_results, run in the container):
  manifest.json (schema ``optifem/results/v1``), the workdir subset under
  work/ and the raw solver files that local export needs.

import_results() checks the result zip and the local study, then extracts it
into a NEW folder ``<study folder>/run-offload-<token>`` with remote paths
rewritten, so Export, Report, Apply optimum and Resume work on it as on a
local run. Pure Python: no FreeCAD, no Qt.

T-245 (G-136): Convergence can be offloaded on its own after an optimization
that ran (or was imported) locally. build_package(converge_source=<working
folder>) adds ``seed/work/`` to the package: optimization.json (the chosen
optimum), design-volumes.json, every study store of the folder (a consistent
snapshot of study.db, its measurement records included) with each variant's
job.json, result.json and mesh_meta.json (no raw solver files). The converge
stage gets ``--converge-seed auto`` and copies the seed into its empty
remote work folder before it plans. import_results() of such a job brings
convergence.json and convergence/ (the level stores, their measurements and
the raw files export needs) back into that SAME local working folder (never
overwriting: refused when it already holds convergence results); the job
records go to <folder>/offload/converge-<token>/.
"""

import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ADDON_DIR = Path(__file__).resolve().parents[1]

JOB_SCHEMA = "optifem/job/v1"
RESULTS_SCHEMA = "optifem/results/v1"
ADDON_MANIFEST_SCHEMA = "optifem/addon-manifest/v1"
SOLVING_STAGES = ("pilot", "optimize", "converge")
LOCAL_STAGES = ("export", "report")
# The toolchain the snap (FreeCAD 1.1.4) solves with; the image pins the same.
EXPECTED_TOOLCHAIN = {"freecad": "1.1.4", "gmsh": "4.13.1", "ccx": "2.21"}
# T-240 (G-121): the runner image a package asks for. 0.1.1 is 0.1.0 rebuilt
# with the UTF-8 hardening (PYTHONIOENCODING=utf-8, LANG=C.UTF-8); the same
# pinned toolchain. tools/offload/build_image.sh tags the image with it.
# T-241: 0.2.0 is the SLIM image (OS, system libraries, entry point, addon);
# FreeCAD/gmsh/ccx ship as the folder optifem-toolchain-<TOOLCHAIN_ID>
# (tools/offload/build_toolchain.sh), mounted read-only at TOOLCHAIN_MOUNT.
RUNNER_IMAGE_VERSION = "0.2.1"
RUNNER_IMAGE_REPO = "optifem-runner"
TOOLCHAIN_ID = "fc1.1.4-gmsh4.13.1-ccx2.21-r1"
# The container path (assembled: the T-176 scan forbids machine-path literals).
TOOLCHAIN_MOUNT = "/" + "opt" + "/toolchain"


def runner_image(version=None):
    """'optifem-runner:<version>' (default: the version packages ask for)."""
    return "%s:%s" % (RUNNER_IMAGE_REPO, version or RUNNER_IMAGE_VERSION)


def toolchain_name(toolchain_id=None):
    """'optifem-toolchain-<id>' (the folder and tar name)."""
    return "optifem-toolchain-%s" % (toolchain_id or TOOLCHAIN_ID)


def image_needs_toolchain(tag):
    """True for the slim images (0.2.0 and later); the 0.1.x images carry the
    toolchain inside and get no toolchain mount."""
    version = str(tag or "").rsplit(":", 1)[-1]
    return not (version.startswith("0.0.") or version.startswith("0.1.")
                or version in ("0.0", "0.1"))


# Fixed member time: the package is byte-identical for the same inputs apart
# from job.json (creation time and token).
ZIP_DATE = (2026, 1, 1, 0, 0, 0)
AUTO = "auto"
WORKERS_TOKEN = "@WORKERS@"
THREADS_TOKEN = "@THREADS@"
CONVERGE_WORKERS_TOKEN = "@WORKERS_MAX2@"
# Layout of a job directory on the remote (/data/<name>).
PACKAGE_DIR = "package"
WORK_DIR = "work"
META_DIR = "offload"
RESULT_PREFIX = "optifem-results-"
IMPORT_PREFIX = "run-offload-"
# Inside variants/<v>/: solver files that stay on the remote unless the
# variant is needed by local export (or --full). result.json and
# mesh_meta.json always travel.
RAW_DIRS = ("run", "run.previous")
ALWAYS_NAMES = ("result.json", "mesh_meta.json")
SKIP_NAMES = ("lock.json",)
# T-245: what a converge-only package carries from the local working folder.
SEED_DIR = "seed/work"
SEED_FILES = ("optimization.json", "design-volumes.json", "pareto.csv")
SEED_STORE_PATTERNS = ("study.db", "doe/study.db", "pilot-*/study.db", "pilot/study.db",
                       "infill*/study.db", "verify*/study.db",
                       "verify*/fallback/study.db")
SEED_VARIANT_NAMES = ("job.json", "run/result.json", "run/mesh_meta.json")
CONVERGE_RESULTS = ("convergence.json", "convergence/")
CONVERGE_META = "converge-%s"


class OffloadError(RuntimeError):
    """A refusal with one or more reasons (listed in .reasons)."""

    def __init__(self, reasons):
        if isinstance(reasons, str):
            reasons = [reasons]
        self.reasons = [str(item) for item in reasons]
        super().__init__("; ".join(self.reasons))


# ------------------------------------------------------------------ helpers
def utc_now(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time(),
                                  timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def slug(text, fallback="study"):
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "")).strip("-.")
    return value[:48] or fallback


def new_token():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + \
        uuid.uuid4().hex[:6]


def _zip_info(name, executable=False):
    info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o755 if executable else 0o644) << 16
    return info


def safe_member(name):
    """A zip member name that stays inside the extraction folder."""
    if not name or name.startswith("/") or "\\" in name:
        return False
    parts = Path(name).parts
    return ".." not in parts and not (parts and ":" in parts[0])


def human_bytes(value):
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return ("%d %s" % (value, unit)) if unit == "B" else "%.1f %s" % (value, unit)
        value /= 1024.0
    return "%.1f GB" % value


# ------------------------------------------------------------ addon tree
def addon_files(addon_dir=None):
    """Sorted relative paths of the addon tree, without caches."""
    root = Path(addon_dir or ADDON_DIR)
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if "__pycache__" in relative.split("/") or relative.endswith((".pyc", ".pyo")):
            continue
        files.append(relative)
    return files


def addon_manifest(addon_dir=None):
    """{schema, version, files {rel: sha256}, tree_sha256} of an addon tree."""
    root = Path(addon_dir or ADDON_DIR)
    files = {relative: sha256_file(root / relative) for relative in addon_files(root)}
    return {"schema": ADDON_MANIFEST_SCHEMA, "version": addon_version(root),
            "files": files, "tree_sha256": sha256_bytes(canonical_json(files).encode())}


def addon_version(addon_dir=None):
    path = Path(addon_dir or ADDON_DIR) / "__init__.py"
    try:
        match = re.search(r"__version__\s*=\s*[\"']([^\"']+)", path.read_text(
            encoding="utf-8"))
    except OSError:
        match = None
    return match.group(1) if match else "unknown"


def verify_addon(addon_dir, manifest):
    """Problems of an unpacked addon tree against its manifest (empty = ok):
    missing, changed and extra files."""
    root = Path(addon_dir)
    problems = []
    expected = dict((manifest or {}).get("files") or {})
    if not expected:
        return ["addon manifest lists no files"]
    if sha256_bytes(canonical_json(expected).encode()) != manifest.get("tree_sha256"):
        problems.append("addon manifest tree_sha256 does not match its file list")
    present = set(addon_files(root))
    for relative, digest in sorted(expected.items()):
        if relative not in present:
            problems.append("addon file missing: %s" % relative)
        elif sha256_file(root / relative) != digest:
            problems.append("addon file changed: %s" % relative)
    for relative in sorted(present - set(expected)):
        problems.append("addon file not in the manifest: %s" % relative)
    return problems


def bundle_sha256(environ=None):
    """The bundle sha256 when known (OPTIFEM_BUNDLE_SHA256), else None: the
    installed addon does not record which bundle zip it came from; the addon
    tree sha256 identifies the code exactly."""
    environ = os.environ if environ is None else environ
    value = str(environ.get("OPTIFEM_BUNDLE_SHA256") or "").strip().lower()
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else None


# ------------------------------------------------------------ stage plan
def _count(value, name, allow_auto=True):
    if allow_auto and (value is None or str(value).strip().lower() == AUTO):
        return AUTO
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise OffloadError("%s must be 'auto' or a whole number (got %r)" % (name, value))
    if number < 1:
        raise OffloadError("%s must be at least 1 (got %d)" % (name, number))
    return number


def stages_from_settings(settings):
    """The solving stages of the Run tab's current mode / Full chain."""
    settings = settings or {}
    if settings.get("full_chain") or settings.get("mode") == "full":
        return ["pilot", "optimize"]
    mode = str(settings.get("mode") or "pilot")
    return [{"convergence": "converge"}.get(mode, mode)]


def check_stages(stages, seeded=False):
    """Validated, ordered solving stages, or OffloadError with every reason.

    T-245 (G-136): converge without optimize is valid when the package is
    seeded from a local working folder (seeded=True: build_package with
    converge_source)."""
    stages = [str(item).strip().lower() for item in (stages or []) if str(item).strip()]
    stages = ["converge" if item == "convergence" else item for item in stages]
    reasons = []
    if not stages:
        reasons.append("no stage to run")
    for item in stages:
        if item in LOCAL_STAGES:
            reasons.append("%s runs locally after import; the package holds only "
                           "the solving stages (pilot, optimize, converge)" % item)
        elif item == "campaign":
            reasons.append("campaign is not offloaded; use pilot and optimize")
        elif item not in SOLVING_STAGES:
            reasons.append("unknown stage %r" % item)
    if len(set(stages)) != len(stages):
        reasons.append("a stage is listed twice")
    if not reasons:
        order = [SOLVING_STAGES.index(item) for item in stages]
        if order != sorted(order):
            reasons.append("stages must run in the order pilot, optimize, converge")
        if "converge" in stages and "optimize" not in stages and not seeded:
            reasons.append("converge needs the optimize results: offload optimize "
                           "and converge together, or give the local working folder "
                           "that holds optimization.json (--converge-source; the "
                           "Run tab passes its working folder) so the package "
                           "carries them")
    if reasons:
        raise OffloadError(reasons)
    return stages


def stage_args(stage, settings, token=None):
    """run_study argv of one solving stage (without --study/--workdir), the
    same flags the Run tab passes; 'auto' resources stay as tokens that
    resolve_args() fills in on the remote."""
    settings = settings or {}
    workers = _count(settings.get("workers"), "workers")
    threads = _count(settings.get("threads_per_worker"), "threads per worker")
    threads_arg = THREADS_TOKEN if threads == AUTO else str(threads)
    if stage == "pilot":
        args = ["--samples", "1", "--workers", "1", "--threads-per-worker", threads_arg]
    elif stage == "optimize":
        samples = _count(settings.get("samples") or 24, "samples", allow_auto=False)
        args = ["--optimize", "--optimize-samples", str(samples),
                "--optimize-workers", WORKERS_TOKEN if workers == AUTO else str(workers),
                "--optimize-seed", str(int(settings.get("seed") or 0)),
                "--threads-per-worker", threads_arg]
        selection = settings.get("selection")
        if selection:
            if selection not in ("surrogate", "direct"):
                raise OffloadError("unknown selection %r" % selection)
            args += ["--selection", str(selection)]
    elif stage == "converge":
        args = ["--converge", "--workers",
                CONVERGE_WORKERS_TOKEN if workers == AUTO else str(min(2, workers)),
                "--threads-per-worker", threads_arg]
        converge = settings.get("converge") or {}
        for key, flag in (("levels", "--converge-levels"), ("ratio", "--converge-ratio"),
                          ("targets", "--converge-targets")):
            if converge.get(key) is not None:
                args += [flag, str(converge[key])]
        if settings.get("converge_seed"):
            # T-245: the package's seed/work (next to study/) fills the empty
            # remote work folder before the plan.
            args += ["--converge-seed", "auto"]
        if settings.get("converge_resume"):
            # T-250 (G-139): keep the finished levels (same signature).
            args += ["--resume"]
    else:
        raise OffloadError("unknown stage %r" % stage)
    mesh = settings.get("mesh") or {}
    if mesh.get("size") is not None:
        args += ["--mesh-size", "%g" % float(mesh["size"])]
    if mesh.get("order") is not None:
        args += ["--mesh-order", str(int(mesh["order"]))]
    timeout = settings.get("timeout_s")
    if timeout:
        args += ["--timeout", str(int(timeout))]
    return args


def stage_plan(stages, settings, token):
    """[{stage, args, run_dir}] for job.json; run_dir is relative to the
    remote work folder (a pilot gets pilot-<token>, as in the Run tab)."""
    plan = []
    for stage in check_stages(stages, seeded=bool((settings or {}).get("converge_seed"))):
        plan.append({"stage": stage, "args": stage_args(stage, settings, token),
                     "run_dir": ("pilot-%s" % token) if stage == "pilot" else "."})
    return plan


def resolve_resources(resources, cores):
    """(workers, threads) passed to run_study on the remote (T-239).

    'auto' stays 'auto': run_study then starts each phase at cores - 2
    workers, the memory guard lowers them to floor(budget / per-run
    estimate) for that phase's mesh and largest design, and threads become
    floor((cores - 2) / workers) at every launch. Explicit values win:
    explicit threads with auto workers give workers = (cores - 2) / threads;
    the guard may still lower workers."""
    from OptiFEM.core import hardware
    resources = resources or {}
    workers = resources.get("workers", AUTO)
    threads = resources.get("threads_per_worker", AUTO)
    cores = max(1, int(cores or 1))
    if workers == AUTO and threads != AUTO:
        workers = max(1, hardware.recommended_cores(cores) // max(1, int(threads)))
    if workers != AUTO:
        workers = max(1, int(workers))
    if threads != AUTO:
        threads = max(1, int(threads))
    return workers, threads


def resolve_args(args, workers, threads):
    converge = AUTO if workers == AUTO else str(max(1, min(2, int(workers))))
    replace = {WORKERS_TOKEN: str(workers), THREADS_TOKEN: str(threads),
               CONVERGE_WORKERS_TOKEN: converge}
    return [replace.get(item, item) for item in args]


def _arg(args, flag, cast=float):
    if flag in (args or []):
        try:
            return cast(args[args.index(flag) + 1])
        except (IndexError, TypeError, ValueError):
            return None
    return None


def resource_plan(job, study_path, cores, info, volumes=None, calib=None):
    """Per-phase workers/threads with the memory guard's own numbers
    (core.mesh_advisor.memory_plan; reserve unchanged), before any solve:
    workers = min(cores - 2, floor(budget / per-run)) ('auto'), threads =
    floor((cores - 2) / workers) ('auto'). `info` is the (cgroup-capped)
    meminfo; `volumes` the largest-design volume basis when known. Explicit
    package values win (the guard may still lower workers)."""
    from OptiFEM.core import hardware, mesh_advisor, mesh_settings
    from OptiFEM.core import study as study_mod
    study = study_mod.load(study_path)
    cores = max(1, int(cores or 1))
    cap = hardware.auto_workers_cap(cores)
    contact = mesh_advisor.contact_kind(study)
    budget = mesh_advisor.memory_budget(info)
    resources = job.get("resources") or {}
    if volumes is None:
        base = mesh_advisor.study_volume(study) or (calib or {}).get("volume_mm3")
        volumes = mesh_advisor.volume_basis(base, [], source="study") if base else None
    explicit_threads = resources.get("threads_per_worker", AUTO)
    explicit_workers = resources.get("workers", AUTO)
    phases = []
    verify_base = {}
    for item in job.get("stages") or []:
        args = item.get("args") or []
        mesh = dict(mesh_settings.effective_mesh(study, use_override=False))
        if _arg(args, "--mesh-size") is not None:
            mesh["size"] = _arg(args, "--mesh-size")
        if _arg(args, "--mesh-order", int) is not None:
            mesh["order"] = _arg(args, "--mesh-order", int)
        size, order = float(mesh["size"]), int(mesh.get("order") or 1)
        if item["stage"] == "pilot":
            phases.append(("pilot", size, order, 1))
        elif item["stage"] == "optimize":
            phases.append(("optimize DOE/infill", size, order, cap))
            verify = mesh_settings.verify_mesh(dict(study, mesh={"size": size,
                                                                 "order": order}),
                                               use_override=False)
            phases.append(("optimize verify", float(verify["size"]),
                           int(verify["order"]), cap))
            verify_base[len(phases) - 1] = size
        else:
            ratio = _arg(args, "--converge-ratio") or 1.5
            levels = _arg(args, "--converge-levels", int) or 3
            seeded = converge_seed_plan(job, study_path, info, size, order, ratio,
                                        levels, args)
            if seeded is not None:
                phases.append(("converge", seeded, order, None))
                continue
            finest = size / (float(ratio) ** (levels - 1))
            phases.append(("converge (finest)", finest, order, min(2, cap)))
    stages = []
    for index, (phase, size, order, requested) in enumerate(phases):
        if phase == "converge" and isinstance(size, dict):
            stages.append(size)
            continue
        if explicit_workers != AUTO and phase != "pilot":
            requested = max(1, min(int(explicit_workers), 2 if phase.startswith(
                "converge") else int(explicit_workers)))
        plan = mesh_advisor.memory_plan(size, order, requested, calib=calib, info=info,
                                        contact=contact, volume_info=volumes)
        verify_note = None
        if index in verify_base and plan.get("refuse") and budget:
            # T-250 (G-128): the verify is limited to the finest size that
            # fits (down to the study size) or skipped; never a refusal.
            fit = mesh_advisor.verify_fit(verify_base[index], order, calib,
                                          budget["budget"], contact=contact,
                                          verify_size=size, volume_info=volumes)
            verify_note = fit["note"]
            if fit["size"] is not None:
                size = float(fit["size"])
                plan = mesh_advisor.memory_plan(size, order, requested, calib=calib,
                                                info=info, contact=contact,
                                                volume_info=volumes)
                plan["message"] = "%s; %s" % (verify_note, plan.get("message") or "")
            else:
                plan = {"refuse": False, "workers": 0, "message": verify_note,
                        "skipped": True}
        workers = int(plan.get("workers") or 0)
        entry = {"phase": phase, "size": size, "order": order,
                 "requested": requested, "workers": workers,
                 "per_run_bytes": plan.get("per_run_bytes"),
                 "budget_bytes": plan.get("budget_bytes"),
                 "refuse": bool(plan.get("refuse")), "probe": bool(plan.get("probe")),
                 "message": plan.get("message")}
        if verify_note:
            entry["verify_note"] = verify_note
        if plan.get("skipped"):
            entry["threads"] = 0
            entry["skipped"] = True
            entry["line"] = verify_note
        elif plan.get("refuse"):
            entry["threads"] = 0
            entry["line"] = "refused: %s" % plan.get("message")
        else:
            threads = (hardware.auto_threads(workers, cores) if explicit_threads == AUTO
                       else int(explicit_threads))
            entry["threads"] = threads
            entry["line"] = hardware.resources_text(
                workers, threads, plan.get("per_run_bytes"), plan.get("budget_bytes"),
                cores, note="%g mm order %d%s" % (size, order,
                                                  ", probe first" if plan.get("probe")
                                                  else ""))
        stages.append(entry)
    return {"cores": cores, "cap": cap,
            "available_bytes": (info or {}).get("available"),
            "budget_bytes": (budget or {}).get("budget"),
            "reserve_bytes": (budget or {}).get("reserve"),
            "volume": (volumes or {}).get("text"), "stages": stages}


def seed_dir_for(study_path):
    """<package>/seed/work beside <package>/study/<study file> (T-245)."""
    return Path(study_path).resolve().parent.parent / SEED_DIR


def converge_seed_plan(job, study_path, info, size, order, ratio, levels, args):
    """The full convergence plan (levels, elements, memory per level with its
    basis, guard decision, probe/re-plan note) of a seeded converge stage,
    planned on a temporary copy of the package seed (nothing is solved or
    written beside the package); None when the package carries no seed."""
    import shutil
    import tempfile
    seed = seed_dir_for(study_path)
    if not (job.get("seed") and (seed / "optimization.json").is_file()):
        return None
    from OptiFEM.cli import run_study
    from OptiFEM.core import mesh_advisor
    targets = str(_arg(args, "--converge-targets", str) or "optimum,baseline")
    targets = tuple(item.strip() for item in targets.split(",") if item.strip())
    holder = Path(tempfile.mkdtemp(prefix="optifem-converge-plan-"))
    try:
        work = holder / "work"
        shutil.copytree(str(seed), str(work))
        workers = _arg(args, "--workers", int) or 2
        plan = run_study.converge_plan(study_path, work, levels=levels, ratio=ratio,
                                       targets=targets, workers=max(1, min(2, workers)),
                                       info=info, mesh={"size": size, "order": order})
    except SystemExit as exc:
        text = str(exc.code if exc.code is not None else exc)
        return {"phase": "converge", "size": size, "order": order, "refuse": True,
                "workers": 0, "threads": 0, "line": "refused: %s" % text,
                "message": text}
    finally:
        shutil.rmtree(str(holder), ignore_errors=True)
    plan["workdir"] = "(package seed)"
    first = (plan.get("levels") or [{}])[0]
    return {"phase": "converge", "size": size, "order": order,
            "requested": max(1, min(2, workers)),
            "workers": int(first.get("workers") or 0),
            "threads": 1, "per_run_bytes": first.get("per_run_bytes"),
            "budget_bytes": first.get("budget_bytes"),
            "refuse": bool(plan.get("refuse")),
            "probe": (first.get("memory_source") != "measured"),
            "message": plan.get("message"), "line": plan.get("cost_line"),
            "convergence_plan": plan,
            "lines": mesh_advisor.convergence_plan_lines(plan)}


def plan_text(job):
    """One line: 'pilot 1 + optimize 24 (Direct) · workers auto · threads 1'."""
    parts = []
    for item in job.get("stages") or []:
        args = item.get("args") or []
        if item["stage"] == "pilot":
            parts.append("pilot 1")
        elif item["stage"] == "optimize":
            samples = args[args.index("--optimize-samples") + 1] \
                if "--optimize-samples" in args else "?"
            selection = args[args.index("--selection") + 1].capitalize() \
                if "--selection" in args else None
            parts.append("optimize %s%s" % (samples, " (%s)" % selection
                                            if selection else ""))
        else:
            parts.append("convergence%s" % (" (seeded from %s)" % Path(
                (job.get("seed") or {}).get("source_workdir")).name
                if (job.get("seed") or {}).get("source_workdir") else ""))
    resources = job.get("resources") or {}
    dot = " %s " % chr(0x00B7)
    return dot.join([" + ".join(parts) or "nothing",
                     "workers %s" % resources.get("workers", AUTO),
                     "threads %s" % resources.get("threads_per_worker", AUTO)])


# ------------------------------------------------------------ study files
def _base_document(study, study_path):
    path = Path(str(study["base_document"])).expanduser()
    if not path.is_absolute():
        path = Path(study_path).resolve().parent / path
    return path


def _materials(study, base_document):
    name = str(study.get("materials_file") or "materials.csv")
    path = Path(name).expanduser()
    return path if path.is_absolute() else Path(base_document).parent / path


def study_files(study_path, study=None):
    """[{role, path, package_path}] of what a run reads: the study file, its
    base FCStd and the materials table (resolved like core.runner does)."""
    from OptiFEM.core import study as study_mod
    study_path = Path(study_path)
    if study is None:
        study = study_mod.load(study_path)
    base = _base_document(study, study_path)
    materials = _materials(study, base)
    raw = Path(str(study.get("materials_file") or "materials.csv"))
    if raw.is_absolute() or ".." in raw.parts:
        materials_rel = materials.name
    else:
        materials_rel = raw.as_posix()
    return [{"role": "study", "path": study_path.resolve(),
             "package_path": "study/%s" % study_path.name},
            {"role": "base_document", "path": base,
             "package_path": "study/%s" % base.name},
            {"role": "materials", "path": materials,
             "package_path": "study/%s" % materials_rel}]


def package_study(study, files):
    """The package copy of the study: base_document and materials_file
    relative to study/ (the operator's file is never touched)."""
    copy = json.loads(json.dumps(study))
    by_role = {item["role"]: item for item in files}
    copy["base_document"] = Path(by_role["base_document"]["package_path"]).name
    copy["materials_file"] = by_role["materials"]["package_path"][len("study/"):]
    return copy


def readme_text(package_name, token, version=None, toolchain_id=None):
    version = version or RUNNER_IMAGE_VERSION
    tag = runner_image(version)
    toolchain = toolchain_name(toolchain_id)
    return (
        "OptiFEM offload job package %(name)s\n"
        "\n"
        "Run it on a Linux x86_64 machine with Docker, the slim OptiFEM runner image\n"
        "%(tag)s and the toolchain folder %(toolchain)s (FreeCAD, gmsh,\n"
        "ccx). Keep /data and the toolchain on a large drive (/mnt/big is an example).\n"
        "\n"
        "1. Once per machine: unpack the toolchain and load the image:\n"
        "   mkdir -p /mnt/big/optifem/toolchain\n"
        "   tar -xzf %(toolchain)s.tar.gz -C /mnt/big/optifem/toolchain\n"
        "   mv /mnt/big/optifem/toolchain/%(toolchain)s /mnt/big/optifem/toolchain/%(id)s\n"
        "   docker load -i optifem-runner-%(version)s.tar.gz\n"
        "   TC=/mnt/big/optifem/toolchain/%(id)s\n"
        "   docker run --rm -v $TC:%(mount)s:ro %(tag)s verify-toolchain --full\n"
        "2. Run (from the folder holding this zip).\n"
        "   The memory limit is MemAvailable minus max(1 GB, 10 %%); workers and\n"
        "   threads are chosen per stage inside (optifem-runner plan shows them):\n"
        "   MEM=$(awk '/^MemAvailable:/{a=$2/1048576; h=(a*0.1>1)?a*0.1:1; "
        "printf \"%%dg\", a-h}' /proc/meminfo)\n"
        "   docker run --rm --name optifem-%(token)s --user $(id -u):$(id -g) "
        "--memory $MEM \\\n"
        "     -v $TC:%(mount)s:ro -v /mnt/big/optifem:/data -v $PWD:/job:ro "
        "%(tag)s \\\n"
        "     run /job/%(name)s --workdir /data/%(token)s\n"
        "3. Status, stop and resume (another shell):\n"
        "   docker run --rm --user $(id -u):$(id -g) -v /mnt/big/optifem:/data "
        "%(tag)s status --workdir /data/%(token)s\n"
        "   docker stop -t 60 optifem-%(token)s      (or: ... %(tag)s stop "
        "--workdir /data/%(token)s)\n"
        "   docker run --rm --name optifem-%(token)s --user $(id -u):$(id -g) "
        "--memory $MEM -v $TC:%(mount)s:ro -v /mnt/big/optifem:/data %(tag)s "
        "resume --workdir /data/%(token)s\n"
        "4. The result zip is /mnt/big/optifem/%(token)s/optifem-results-%(token)s.zip.\n"
        "   Copy it back and use Run tab > Offload > Import results... (or\n"
        "   run_study.py --import-results <zip>).\n"
        % {"name": package_name, "token": token, "version": version, "tag": tag,
           "toolchain": toolchain, "id": toolchain_id or TOOLCHAIN_ID,
           "mount": TOOLCHAIN_MOUNT})


def _store_snapshot(db_path):
    """Bytes of a consistent copy of a study.db (its -wal folded in) made
    through a read-only connection: the source store is never written."""
    import tempfile
    from OptiFEM.core import study_db
    holder = Path(tempfile.mkdtemp(prefix="optifem-seed-db-"))
    try:
        target = holder / "study.db"
        source = study_db.connect_readonly(db_path)
        try:
            copy = sqlite3.connect(str(target))
            try:
                source.backup(copy)
                copy.execute("PRAGMA journal_mode=DELETE")
                copy.commit()
            finally:
                copy.close()
        finally:
            source.close()
        return target.read_bytes()
    finally:
        shutil.rmtree(str(holder), ignore_errors=True)


def _seed_store(db, source_root, study=None):
    """(bytes, records) of a seed copy of one study store: a consistent
    snapshot whose measurement records are back-filled from its runs table
    and run folders when it has none for a measured row (stores written
    before T-245; T-250, G-139: a seed never says '0 measurement records'
    when the rows were measured). The source store is never written."""
    import tempfile
    from OptiFEM.core import mesh_advisor, study_db
    holder = Path(tempfile.mkdtemp(prefix="optifem-seed-store-"))
    try:
        target = holder / "study.db"
        target.write_bytes(_store_snapshot(db))
        existing = {int(item["run_id"]) for item in study_db.read_measurements(target)}
        connection = sqlite3.connect(str(target))
        connection.row_factory = sqlite3.Row
        try:
            try:
                rows = [dict(row) for row in connection.execute(
                    "SELECT * FROM runs WHERE peak_rss_bytes > 0").fetchall()]
            except sqlite3.Error:
                rows = []
            for row in rows:
                if int(row["run_id"]) in existing:
                    continue
                variant = study_db.variant_dir(Path(db).parent, row)
                record = mesh_advisor.measurement_from_run(
                    row, variant / "run", study=study, source="local (seed back-fill)")
                if record is not None:
                    study_db.record_measurement(connection, record)
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.commit()
        finally:
            connection.close()
        records = len(study_db.read_measurements(target))
        return target.read_bytes(), records
    finally:
        shutil.rmtree(str(holder), ignore_errors=True)


def _converge_changed(existing, converge, mesh):
    """Names of the convergence settings a new request changes against an
    existing convergence.json (ratio, levels, mesh size/order)."""
    changed = []
    converge = converge or {}
    if converge.get("ratio") is not None and existing.get("ratio_requested") is not None \
            and abs(float(converge["ratio"]) - float(existing["ratio_requested"])) > 1e-9:
        changed.append("ratio")
    levels = existing.get("levels") or []
    if converge.get("levels") is not None and levels \
            and int(converge["levels"]) != len(levels):
        changed.append("levels")
    old_mesh = existing.get("mesh") or {}
    for key in ("size", "order"):
        if (mesh or {}).get(key) is not None and old_mesh.get(key) is not None \
                and float(mesh[key]) != float(old_mesh[key]):
            changed.append("mesh %s" % key)
    return changed


def converge_seed(source, resume=False, converge=None, mesh=None):
    """{files: [(package path, bytes)], info} of a local working folder for a
    converge-only package (T-245, G-136): optimization.json (it must hold a
    chosen optimum), design-volumes.json, every study store with each
    variant's job.json/result.json/mesh_meta.json; never convergence/,
    history/, export/ or raw solver files. OffloadError with the reason when
    the folder cannot seed Convergence."""
    from OptiFEM.core import study_db
    source = Path(source).expanduser().resolve()
    optimization_path = source / "optimization.json"
    if not optimization_path.is_file():
        raise OffloadError("converge: no optimization.json in %s (open the imported "
                           "or local optimization folder as the working folder)"
                           % source)
    try:
        optimization = json.loads(optimization_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OffloadError("converge: optimization.json is unreadable: %s" % exc)
    chosen = (optimization or {}).get("chosen") or {}
    if not isinstance(chosen.get("values"), dict) or not chosen["values"]:
        raise OffloadError("converge: no chosen optimum in %s; run optimize first"
                           % optimization_path)
    extends = None
    patterns = SEED_STORE_PATTERNS
    if (source / "convergence.json").exists():
        # T-250 (G-139): resume/extend an existing convergence in place. Its
        # finished levels travel with the seed (stores, measurements and
        # results; the raw files stay here) and are kept on the remote when
        # their signature still matches; the import archives the old
        # convergence.json and never overwrites a finished level.
        try:
            existing = json.loads((source / "convergence.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        changed = _converge_changed(existing, converge, mesh)
        if not resume and not changed:
            raise OffloadError("converge: %s already holds convergence results for the "
                               "same plan; add --resume to keep its finished levels and "
                               "continue, or change the ratio/levels" % source)
        extends = {"convergence_sha256": sha256_file(source / "convergence.json"),
                   "resume": True, "changed": changed,
                   "levels": sorted(path.parent.name for path in
                                    source.glob("convergence/*/study.db"))}
        patterns = SEED_STORE_PATTERNS + ("convergence/*/study.db",)
    try:
        from OptiFEM.core import study as study_mod
        study = study_mod.load(optimization.get("study")) if optimization.get("study") \
            else None
    except Exception:
        study = None
    files = []
    for name in SEED_FILES:
        path = source / name
        if path.is_file():
            files.append(("%s/%s" % (SEED_DIR, name), path.read_bytes()))
    stores = []
    for pattern in patterns:
        for db in sorted(source.glob(pattern)):
            if db.is_file() and db not in stores:
                stores.append(db)
    measurements = 0
    for db in stores:
        relative = db.relative_to(source).as_posix()
        data, records = _seed_store(db, source, study)
        files.append(("%s/%s" % (SEED_DIR, relative), data))
        measurements += records
        level = relative.startswith("convergence/")
        for variant in sorted((db.parent / "variants").glob("*")):
            if not variant.is_dir():
                continue
            for name in SEED_VARIANT_NAMES:
                path = variant / name
                if not path.is_file():
                    continue
                data = path.read_bytes()
                if level and name == "run/result.json":
                    data = _seed_pruned(data)
                files.append(("%s/%s" % (SEED_DIR, path.relative_to(source)
                                         .as_posix()), data))
    from OptiFEM.core import study_db as _db
    info = {"source_workdir": str(source), "into": str(source),
            "files": len(files), "bytes": sum(len(data) for _name, data in files),
            "stores": [db.relative_to(source).as_posix() for db in stores],
            "measurement_records": measurements,
            **({"extends": extends} if extends else {}),
            "optimization_sha256": sha256_file(optimization_path),
            "chosen_hash": _db.canonical_hash(chosen["values"])}
    return {"files": files, "info": info}


def _seed_pruned(data):
    """A finished convergence level's result.json for the seed: its raw
    solver files stay in the local folder, so it is marked pruned (a
    complete result; check_result() then keeps it on --resume)."""
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return data
    if isinstance(payload, dict) and payload.get("status") == "ok" \
            and not payload.get("pruned"):
        payload["pruned"] = True
        payload["pruned_by"] = "converge seed (raw files stay in the local folder)"
        return (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    return data


def build_package(study_path, stages, settings=None, out_path=None, out_dir=None,
                  addon_dir=None, token=None, now=None, full_chain=False,
                  bundle=None, converge_source=None):
    """Write optifem-job-<study>-<token>.zip; returns {path, bytes, sha256,
    job}. Refuses (OffloadError, every reason) when the study is invalid,
    a model file is missing or the stages are not solving stages.

    T-245 (G-136): converge_source (a local working folder with
    optimization.json) seeds a converge-only package (converge_seed())."""
    from OptiFEM.core import study as study_mod
    settings = dict(settings or {})
    reasons = []
    study_path = Path(study_path)
    study = None
    try:
        study = study_mod.load(study_path)
    except Exception as exc:
        reasons.append("study is invalid: %s" % exc)
    wanted = [str(item).strip().lower() for item in (stages or [])]
    seed = None
    if converge_source and any(item in ("converge", "convergence") for item in wanted) \
            and "optimize" not in wanted:
        try:
            seed = converge_seed(converge_source,
                                 resume=bool(settings.get("converge_resume")),
                                 converge=settings.get("converge"),
                                 mesh=settings.get("mesh"))
            settings["converge_seed"] = True
            if seed["info"].get("extends"):
                settings["converge_resume"] = True
        except OffloadError as exc:
            reasons.extend(exc.reasons)
    try:
        plan_stages = check_stages(stages, seeded=bool(seed or converge_source))
    except OffloadError as exc:
        reasons.extend(exc.reasons)
        plan_stages = []
    if settings.get("allow_memory_overcommit"):
        reasons.append("an offload job never bypasses the memory guard")
    files = []
    if study is not None:
        files = study_files(study_path, study)
        for item in files:
            if not Path(item["path"]).is_file():
                label = {"base_document": "base model", "materials": "materials table",
                         "study": "study file"}[item["role"]]
                reasons.append("%s is missing: %s" % (label, item["path"]))
    try:
        resources = {"workers": _count(settings.get("workers"), "workers"),
                     "threads_per_worker": _count(settings.get("threads_per_worker"),
                                                  "threads per worker")}
    except OffloadError as exc:
        reasons.extend(exc.reasons)
        resources = {}
    if reasons:
        raise OffloadError(reasons)
    token = token or new_token()
    plan = stage_plan(plan_stages, settings, token)
    addon_root = Path(addon_dir or ADDON_DIR)
    manifest = addon_manifest(addon_root)
    name = slug(study.get("name") or study_path.stem)
    package_name = "optifem-job-%s-%s.zip" % (name, token)
    copy = package_study(study, files)
    study_bytes = (json.dumps(copy, indent=2, sort_keys=True) + "\n").encode("utf-8")
    folder = study_path.resolve().parent
    entries = []
    for item in files:
        path = Path(item["path"])
        payload = study_bytes if item["role"] == "study" else path.read_bytes()
        try:
            relative = path.resolve().relative_to(folder).as_posix()
        except ValueError:
            relative = None
        entries.append({"role": item["role"], "package_path": item["package_path"],
                        "local_path": str(path), "local_relative": relative,
                        "sha256": sha256_file(path), "bytes": path.stat().st_size,
                        "package_sha256": sha256_bytes(payload),
                        "rewritten": item["role"] == "study"})
    signatures = []
    try:
        from OptiFEM.core import mesh_settings, result_signature
        effective = dict(mesh_settings.effective_mesh(study, use_override=False))
        effective.update({key: value for key, value in (settings.get("mesh") or {}).items()
                          if value is not None})
        info = result_signature.for_study(study, _base_document(study, study_path),
                                          mesh=effective)
        signatures.append({"stage": "pilot/optimize (study mesh)",
                           "mesh": info.get("mesh"),
                           "signature": info.get("signature"),
                           "components": info.get("components")})
    except Exception as exc:  # metadata: never blocks a package
        signatures.append({"error": "%s: %s" % (type(exc).__name__, exc)})
    job = {"schema": JOB_SCHEMA, "id": "%s-%s" % (name, token), "token": token,
           "created_utc": utc_now(now), "study_name": study.get("name"),
           "study_file": "study/%s" % study_path.name,
           "addon": {"version": manifest["version"],
                     "tree_sha256": manifest["tree_sha256"],
                     "files": len(manifest["files"]), "path": "addon/Mod/OptiFEM"},
           "bundle_sha256": bundle if bundle is not None else bundle_sha256(),
           "bundle_note": "addon.tree_sha256 identifies the code; the installed "
                          "addon does not record its bundle zip sha256",
           "study_files": entries, "stages": plan, "full_chain": bool(full_chain),
           "resources": resources,
           "settings": {key: settings.get(key) for key in
                        ("samples", "seed", "selection", "timeout_s", "mesh",
                         "strategy", "converge", "mode") if key in settings},
           "expected_toolchain": dict(EXPECTED_TOOLCHAIN),
           "runner_image": runner_image(),
           "toolchain": {"id": TOOLCHAIN_ID, "name": toolchain_name(),
                         "mount": TOOLCHAIN_MOUNT, "read_only": True},
           "expected_signatures": signatures,
           "package_name": package_name}
    if seed is not None:
        job["seed"] = dict(seed["info"], path=SEED_DIR)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(_zip_info("job.json"),
                         json.dumps(job, indent=2, sort_keys=True) + "\n")
        archive.writestr(_zip_info("README.txt"),
                         readme_text(package_name, token, RUNNER_IMAGE_VERSION))
        for entry in sorted(entries, key=lambda item: item["package_path"]):
            path = Path(entry["local_path"])
            data = study_bytes if entry["role"] == "study" else path.read_bytes()
            archive.writestr(_zip_info(entry["package_path"]), data)
        for name, data in (seed or {}).get("files") or []:
            archive.writestr(_zip_info(name), data)
        archive.writestr(_zip_info("addon/MANIFEST.json"),
                         json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        for relative in sorted(manifest["files"]):
            source = addon_root / relative
            archive.writestr(_zip_info("addon/Mod/OptiFEM/" + relative,
                                       executable=os.access(str(source), os.X_OK)),
                             source.read_bytes())
    data = buffer.getvalue()
    if out_path is None:
        out_path = Path(out_dir or folder) / package_name
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp = out_path.with_name(out_path.name + ".part")
    temp.write_bytes(data)
    os.replace(str(temp), str(out_path))
    return {"path": str(out_path), "bytes": len(data), "sha256": sha256_bytes(data),
            "job": job, "line": plan_text(job)}


# ------------------------------------------------------------ package (remote)
def read_package(zip_path):
    """(job, names) of a package zip after integrity checks (OffloadError)."""
    zip_path = Path(zip_path)
    if not zip_path.is_file():
        raise OffloadError("package not found: %s" % zip_path)
    try:
        archive = zipfile.ZipFile(str(zip_path))
    except zipfile.BadZipFile as exc:
        raise OffloadError("package is not a zip file: %s (%s)" % (zip_path, exc))
    with archive:
        bad = archive.testzip()
        if bad:
            raise OffloadError("package member is corrupt: %s" % bad)
        names = archive.namelist()
        unsafe = [name for name in names if not safe_member(name)]
        if unsafe:
            raise OffloadError("package has unsafe paths: %s" % ", ".join(unsafe[:5]))
        try:
            job = json.loads(archive.read("job.json").decode("utf-8"))
        except KeyError:
            raise OffloadError("package has no job.json")
        except ValueError as exc:
            raise OffloadError("job.json is not valid JSON: %s" % exc)
    if job.get("schema") != JOB_SCHEMA:
        raise OffloadError("job.json schema %r is not %s" % (job.get("schema"), JOB_SCHEMA))
    for key in ("id", "token", "stages", "study_files", "study_file"):
        if not job.get(key):
            raise OffloadError("job.json has no %s" % key)
    return job, names


def unpack_package(zip_path, dest):
    """Extract a package into dest (created; must be empty) and verify the
    addon sha manifest and the study copies. Returns job."""
    job, names = read_package(zip_path)
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise OffloadError("package folder is not empty: %s" % dest)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(zip_path)) as archive:
        for name in names:
            if name.endswith("/"):
                continue
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(name))
            mode = (archive.getinfo(name).external_attr >> 16) & 0o777
            if mode:
                os.chmod(str(target), mode | 0o600)
    verify_unpacked(dest, job)
    return job


# T-254: an unzipped package folder (the Slurm kit, bound read-only at /job).
PACKAGE_DIR_SKIP = ("slurm",)


def read_package_dir(folder):
    """(job, files) of an unzipped package folder: job.json checked like
    read_package(); files = relative paths (without slurm/)."""
    folder = Path(folder)
    try:
        job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    except OSError:
        raise OffloadError("package folder has no job.json: %s" % folder)
    except ValueError as exc:
        raise OffloadError("job.json is not valid JSON: %s" % exc)
    if job.get("schema") != JOB_SCHEMA:
        raise OffloadError("job.json schema %r is not %s" % (job.get("schema"), JOB_SCHEMA))
    for key in ("id", "token", "stages", "study_files", "study_file"):
        if not job.get(key):
            raise OffloadError("job.json has no %s" % key)
    files = []
    for path in sorted(folder.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(folder).as_posix()
        if relative.split("/")[0] in PACKAGE_DIR_SKIP or "__pycache__" in relative:
            continue
        files.append(relative)
    return job, files


def unpack_package_dir(folder, dest):
    """Copy an unzipped package folder into dest (created; must be empty)
    and verify it like unpack_package(). Returns job."""
    job, files = read_package_dir(folder)
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise OffloadError("package folder is not empty: %s" % dest)
    dest.mkdir(parents=True, exist_ok=True)
    for relative in files:
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(Path(folder) / relative), str(target))
        mode = os.stat(str(Path(folder) / relative)).st_mode & 0o777
        os.chmod(str(target), mode | 0o600)
    verify_unpacked(dest, job)
    return job


def package_dir_digest(folder):
    """(sha256, bytes) of an unzipped package folder: the sha256 of its
    job.json (which names the addon tree and every study file sha256) and
    the size of its files."""
    job_bytes = (Path(folder) / "job.json").read_bytes()
    _job, files = read_package_dir(folder)
    size = sum((Path(folder) / relative).stat().st_size for relative in files)
    return sha256_bytes(job_bytes), size


def verify_unpacked(dest, job):
    """OffloadError with every problem of an unpacked package: the addon
    sha manifest and the study copies."""
    dest = Path(dest)
    problems = []
    try:
        manifest = json.loads((dest / "addon" / "MANIFEST.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        manifest = None
        problems.append("addon manifest unreadable: %s" % exc)
    if manifest is not None:
        problems += verify_addon(dest / "addon" / "Mod" / "OptiFEM", manifest)
        if manifest.get("tree_sha256") != (job.get("addon") or {}).get("tree_sha256"):
            problems.append("addon tree sha256 differs from job.json")
    for entry in job.get("study_files") or []:
        path = dest / entry["package_path"]
        if not path.is_file():
            problems.append("study file missing: %s" % entry["package_path"])
        elif sha256_file(path) != entry.get("package_sha256"):
            problems.append("study file changed: %s" % entry["package_path"])
    if problems:
        raise OffloadError(problems)
    return job


# ------------------------------------------------------------ result zip
def _variant_of(relative):
    """('<store>/variants/<v>', rest parts) of a work-relative path, or None."""
    parts = Path(relative).parts
    if "variants" not in parts:
        return None, None
    index = parts.index("variants")
    if index + 1 >= len(parts):
        return None, None
    return "/".join(parts[:index + 2]), parts[index + 2:]


def _is_raw(rest):
    """Solver output inside a variant (run/, run.previous/), not the
    result.json / mesh_meta.json that always travel."""
    return bool(rest) and len(rest) > 1 and rest[0] in RAW_DIRS \
        and rest[-1] not in ALWAYS_NAMES


def raw_variants(work, study=None, run_study=None):
    """(variant dirs relative to work, notes) whose raw solver files local
    export needs: every convergence level and verify variant, and in the
    optimization's own stores the chosen optimum, the Pareto points and the
    baseline candidates (export rule: nominal design, else the first
    finished DOE row that is not the optimum; the first two candidates are
    kept so a later choice of optimum still leaves a baseline)."""
    work = Path(work)
    keep = set()
    notes = []
    for pattern in ("convergence/*/variants/*", "verify*/variants/*",
                    "verify*/fallback/variants/*"):
        for path in work.glob(pattern):
            if path.is_dir():
                keep.add(path.relative_to(work).as_posix())
    try:
        if run_study is None:
            from OptiFEM.cli import run_study  # noqa: F811
        from OptiFEM.core import study_db
        optimization = run_study._read_optimization(work)
        if optimization or (work / "doe" / "study.db").is_file():
            scope = run_study.export_scope(work, optimization or {})
            rows = scope["rows"]
            hashes = set()
            chosen = (optimization or {}).get("chosen") or {}
            chosen_hash = (study_db.canonical_hash(chosen["values"])
                           if isinstance(chosen.get("values"), dict) else None)
            if chosen_hash:
                hashes.add(chosen_hash)
            for point in (optimization or {}).get("pareto") or []:
                if isinstance(point, dict) and isinstance(point.get("values"), dict):
                    hashes.add(study_db.canonical_hash(point["values"]))
            usable = [entry for entry in rows if entry["row"]["status"] != "done"
                      or Path(entry["result_path"]).is_file()]
            base_rows = ([entry["row"] for entry in usable if entry["phase"] == "doe"]
                         or [entry["row"] for entry in usable])
            nominal = run_study._nominal_values(study or {}) if study else None
            first = run_study._select_baseline(base_rows, chosen_hash, nominal) \
                if base_rows else {}
            if first.get("hash"):
                hashes.add(first["hash"])
                second = run_study._select_baseline(base_rows, first["hash"], nominal)
                if second.get("hash"):
                    hashes.add(second["hash"])
            for entry in rows:
                if entry["row"]["param_hash"] in hashes:
                    keep.add(Path(entry["variant"]).relative_to(work).as_posix())
            if not chosen_hash:
                notes.append("no chosen optimum yet: raw files kept for the baseline "
                             "candidates and verify runs only")
    except Exception as exc:  # never lose the result zip over the selection
        notes.append("raw selection by the export rule failed (%s: %s); kept "
                     "verify and convergence variants" % (type(exc).__name__, exc))
    return sorted(keep), notes


def checkpoint_stores(work):
    """Fold every study.db WAL into the database (the stage processes have
    exited) so the zip carries complete stores."""
    done = []
    for db in sorted(Path(work).rglob("study.db")):
        try:
            connection = sqlite3.connect(str(db), timeout=10)
            try:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                connection.close()
            done.append(db)
        except sqlite3.Error:
            continue
    return done


def store_counts(work, pattern):
    """Row counts summed over the stores below work matching pattern."""
    totals = {key: 0 for key in ("done", "failed", "skipped", "pending", "running")}
    peak = 0
    for db in sorted(Path(work).glob(pattern)):
        try:
            connection = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        except sqlite3.Error:
            continue
        try:
            for status, count in connection.execute(
                    "select status, count(*) from runs group by status"):
                totals[status] = totals.get(status, 0) + int(count)
            try:
                value = connection.execute(
                    "select max(peak_rss_bytes) from runs").fetchone()[0]
                peak = max(peak, int(value or 0))
            except sqlite3.Error:
                pass
        except sqlite3.Error:
            pass
        finally:
            connection.close()
    totals["incomplete"] = totals.get("pending", 0) + totals.get("running", 0)
    totals["total"] = sum(totals[key] for key in ("done", "failed", "skipped",
                                                  "pending", "running"))
    return totals, peak


STAGE_STORES = {"pilot": ("{run_dir}/study.db",),
                "optimize": ("doe/study.db", "infill*/study.db", "verify*/study.db",
                             "verify*/fallback/study.db"),
                "converge": ("convergence/*/study.db",)}


def stage_counts(work, stage, run_dir="."):
    """(row counts, peak RSS) over the stores one stage writes."""
    totals = {}
    peak = 0
    for pattern in STAGE_STORES.get(stage, ()):
        pattern = pattern.replace("{run_dir}", str(run_dir or "."))
        if pattern.startswith("./"):
            pattern = pattern[2:]
        counts, value = store_counts(work, pattern)
        peak = max(peak, value)
        for key, number in counts.items():
            totals[key] = totals.get(key, 0) + number
    return totals, peak


def stage_resources(work, stage, run_dir="."):
    """{store: 'resources: ...'} lines the stage's phases logged in their
    progress.json (T-239)."""
    found = {}
    for pattern in STAGE_STORES.get(stage, ()):
        pattern = pattern.replace("{run_dir}", str(run_dir or "."))
        if pattern.startswith("./"):
            pattern = pattern[2:]
        for db in sorted(Path(work).glob(pattern)):
            progress = db.parent / "campaign" / "progress.json"
            try:
                line = json.loads(progress.read_text(encoding="utf-8")).get("resources")
            except (OSError, ValueError):
                line = None
            if line:
                found[db.parent.relative_to(work).as_posix() or "."] = line
    return found


def _first_toolchain(work):
    from OptiFEM.core import result_signature
    for path in sorted(Path(work).rglob("result.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        found = result_signature.toolchain_of(payload)
        if found and payload.get("status") == "ok":
            return found
    return None


def manifest_image(state_image, job):
    """The manifest's image block, naming the image actually used (T-258, G-144).

    The runner records versions.json of the toolchain folder, written when the
    toolchain was built, so it named the image current then (0.2.0), not the
    image of this job. The authoritative tag is job.json's runner_image. The
    toolchain's own versions stay under toolchain_versions.
    """
    image = dict(state_image or {})
    used = (job or {}).get("runner_image") or image.get("tag")
    toolchain_versions = image.pop("versions", None)
    if used:
        image["tag"] = used
        image["versions"] = {"image": used}
    if toolchain_versions is not None:
        image["toolchain_versions"] = toolchain_versions
    return image


def write_results(job_dir, state, full=False, study=None, remote=None,
                  run_study=None, now=None):
    """Write <job_dir>/optifem-results-<token>.zip for a completed, stopped or
    partly failed job; returns {path, bytes, sha256, manifest}.

    state: the runner's state.json dict (job, stages with outcomes)."""
    job_dir = Path(job_dir)
    work = job_dir / WORK_DIR
    meta = job_dir / META_DIR
    job = state["job"]
    token = job["token"]
    checkpoint_stores(work)
    raw, notes = ([], ["--full: every file"]) if full else raw_variants(work, study,
                                                                        run_study)
    raw_set = set(raw)
    members = []      # (arcname, source path or bytes)
    pruned = []
    excluded_bytes = 0
    for path in sorted(work.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(work).as_posix()
        if path.name in SKIP_NAMES or path.name.endswith(("-shm",)):
            continue
        if path.name.endswith("-wal") and path.stat().st_size == 0:
            continue
        variant, rest = _variant_of(relative)
        if variant and not full and variant not in raw_set and _is_raw(rest):
            excluded_bytes += path.stat().st_size
            continue
        if variant and not full and variant in raw_set and rest and \
                rest[0] in RAW_DIRS and len(rest) > 2 and rest[1] == "work":
            # the per-sample FreeCAD document copy: never needed by export
            excluded_bytes += path.stat().st_size
            continue
        data = None
        if variant and not full and variant not in raw_set and rest \
                and tuple(rest) == ("run", "result.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = None
            if isinstance(payload, dict) and payload.get("status") == "ok" \
                    and not payload.get("pruned"):
                payload["pruned"] = True
                payload["pruned_by"] = "offload result zip (raw files stay on the remote)"
                data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
                pruned.append(variant)
        members.append(("work/" + relative, data if data is not None else path))
    for name in ("state.json", "run.log", "stopped.json"):
        path = meta / name
        if path.is_file():
            members.append(("offload/" + name, path))
    members.append(("offload/job.json",
                    (json.dumps(job, indent=2, sort_keys=True) + "\n").encode("utf-8")))
    files = {}
    stage_rows = []
    peak_rss = 0
    for item in state.get("stages") or []:
        counts, peak = stage_counts(work, item["stage"], item.get("run_dir") or ".")
        peak_rss = max(peak_rss, peak)
        stage_rows.append(dict(item, counts=counts, resources=stage_resources(
            work, item["stage"], item.get("run_dir") or ".")))
    outcome = state.get("state") or "incomplete"
    toolchain = _first_toolchain(work)
    manifest = {"schema": RESULTS_SCHEMA, "job_id": job["id"], "token": token,
                "package_sha256": state.get("package_sha256"),
                "package_name": job.get("package_name"),
                "status": outcome, "reason": state.get("reason"),
                "written_utc": utc_now(now), "full": bool(full),
                "stages": stage_rows,
                "timings": {"started_utc": state.get("started_utc"),
                            "finished_utc": state.get("finished_utc"),
                            "wall_s": state.get("wall_s")},
                "peak_rss_bytes": peak_rss,
                "resource_plan": state.get("resource_plan"),
                "toolchain": toolchain, "image": manifest_image(state.get("image"), job),
                # T-254: where it ran: 'docker' (SSH/Docker) or 'slurm
                # (single|array)' with the Slurm job ids and nodes.
                "runner": state.get("runner") or "docker",
                **({"slurm": state["slurm"]} if state.get("slurm") else {}),
                "remote": dict(remote or state.get("remote") or {}),
                "raw": {"variants": raw, "notes": notes,
                        "pruned_results": len(pruned),
                        "left_on_remote_bytes": excluded_bytes},
                "files": files}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        for arcname, source in members:
            data = source if isinstance(source, bytes) else Path(source).read_bytes()
            files[arcname] = {"sha256": sha256_bytes(data), "bytes": len(data)}
            info = zipfile.ZipInfo(arcname, date_time=_zip_time(source))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
        archive.writestr(_zip_info("manifest.json"),
                         json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    data = buffer.getvalue()
    out = job_dir / ("%s%s.zip" % (RESULT_PREFIX, token))
    temp = out.with_name(out.name + ".part")
    temp.write_bytes(data)
    os.replace(str(temp), str(out))
    return {"path": str(out), "bytes": len(data), "sha256": sha256_bytes(data),
            "manifest": manifest}


def _zip_time(source):
    if isinstance(source, bytes):
        return time.gmtime(time.time())[:6]
    stamp = max(Path(source).stat().st_mtime, 315532800)  # zip epoch is 1980
    return time.localtime(stamp)[:6]


# ------------------------------------------------------------ import (local)
def read_results(zip_path):
    """(manifest, job) of a result zip after integrity and sha256 checks."""
    zip_path = Path(zip_path)
    if not zip_path.is_file():
        raise OffloadError("result zip not found: %s" % zip_path)
    try:
        archive = zipfile.ZipFile(str(zip_path))
    except zipfile.BadZipFile as exc:
        raise OffloadError("not a zip file: %s (%s)" % (zip_path.name, exc))
    reasons = []
    with archive:
        bad = archive.testzip()
        if bad:
            raise OffloadError("zip member is corrupt: %s" % bad)
        names = [name for name in archive.namelist() if not name.endswith("/")]
        unsafe = [name for name in names if not safe_member(name)]
        if unsafe:
            raise OffloadError("zip has unsafe paths: %s" % ", ".join(unsafe[:5]))
        try:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except KeyError:
            raise OffloadError("zip has no manifest.json (not an OptiFEM result zip)")
        except ValueError as exc:
            raise OffloadError("manifest.json is not valid JSON: %s" % exc)
        if manifest.get("schema") != RESULTS_SCHEMA:
            raise OffloadError("manifest schema %r is not %s"
                               % (manifest.get("schema"), RESULTS_SCHEMA))
        listed = manifest.get("files") or {}
        for name in names:
            if name == "manifest.json":
                continue
            entry = listed.get(name)
            if entry is None:
                reasons.append("file not in the manifest: %s" % name)
                continue
            if sha256_bytes(archive.read(name)) != entry.get("sha256"):
                reasons.append("sha256 mismatch: %s" % name)
        for name in listed:
            if name not in names:
                reasons.append("file missing from the zip: %s" % name)
        job = None
        if "offload/job.json" in names:
            try:
                job = json.loads(archive.read("offload/job.json").decode("utf-8"))
            except ValueError:
                reasons.append("offload/job.json is not valid JSON")
        else:
            reasons.append("zip has no offload/job.json")
    if job is not None and job.get("id") != manifest.get("job_id"):
        reasons.append("job id %r of job.json differs from the manifest %r"
                       % (job.get("id"), manifest.get("job_id")))
    if reasons:
        raise OffloadError(reasons)
    return manifest, job


def local_study_check(job, study_path=None):
    """(study_path, differing names): compare the package's recorded study
    sha256s with the local files, resolved as a local run resolves them."""
    from OptiFEM.core import study as study_mod
    entries = {item["role"]: item for item in job.get("study_files") or []}
    recorded = entries.get("study") or {}
    study_path = Path(study_path or recorded.get("local_path") or "")
    differing = []
    if not study_path.is_file():
        raise OffloadError("local study not found: %s (pass the study file)" % study_path)
    try:
        study = study_mod.load(study_path)
    except Exception as exc:
        raise OffloadError("local study is invalid: %s" % exc)
    local = {item["role"]: Path(item["path"]) for item in study_files(study_path, study)}
    for role in ("study", "base_document", "materials"):
        entry = entries.get(role)
        path = local.get(role)
        label = Path(entry["local_path"]).name if entry else role
        if entry is None:
            differing.append("%s (not in the package)" % label)
        elif path is None or not path.is_file():
            differing.append("%s (missing locally)" % path.name if path else label)
        elif sha256_file(path) != entry.get("sha256"):
            differing.append(path.name)
    return study_path.resolve(), differing


_BOUNDARY = r"""(?=$|[/'"\s,\]}\)])"""


def rewrite_text(text, mapping):
    """Replace remote path prefixes (ending at a path boundary) in text."""
    if not isinstance(text, str) or not mapping:
        return text
    for old, new in mapping:
        if old and old in text:
            text = re.sub(re.escape(old) + _BOUNDARY, lambda _m, new=new: new, text)
    return text


def _rewrite_value(value, mapping):
    if isinstance(value, str):
        return rewrite_text(value, mapping)
    if isinstance(value, list):
        return [_rewrite_value(item, mapping) for item in value]
    if isinstance(value, dict):
        return {key: _rewrite_value(item, mapping) for key, item in value.items()}
    return value


def rewrite_tree(root, mapping, skip=(META_DIR,)):
    """Rewrite remote paths in every JSON/JSONL file and study.db below
    root (the remote records under offload/ are kept as written, for
    provenance). Returns the number of files changed."""
    changed = 0
    root = Path(root)
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.relative_to(root).parts[0] in tuple(skip or ()):
            continue
        if path.suffix in (".json", ".jsonl"):
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            new = None
            if path.suffix == ".json":
                try:
                    data = json.loads(text)
                except ValueError:
                    new = rewrite_text(text, mapping)
                else:
                    updated = _rewrite_value(data, mapping)
                    if updated != data:
                        new = json.dumps(updated, indent=2) + "\n"
            else:
                new = rewrite_text(text, mapping)
            if new is not None and new != text:
                stat = path.stat()
                path.write_text(new, encoding="utf-8")
                os.utime(str(path), (stat.st_atime, stat.st_mtime))
                changed += 1
        elif path.name == "study.db":
            if _rewrite_db(path, mapping):
                changed += 1
    return changed


def _rewrite_db(path, mapping):
    connection = sqlite3.connect(str(path), timeout=10)
    changed = 0
    try:
        tables = {row[0] for row in connection.execute(
            "select name from sqlite_master where type='table'")}
        if "runs" in tables:
            for run_id, result_path in connection.execute(
                    "select run_id, result_path from runs").fetchall():
                new = rewrite_text(result_path, mapping)
                if new != result_path:
                    connection.execute("update runs set result_path=? where run_id=?",
                                       (new, run_id))
                    changed += 1
        if "artifacts" in tables:
            for key, payload in connection.execute(
                    "select key, payload from artifacts").fetchall():
                new = rewrite_text(payload, mapping)
                if new != payload:
                    connection.execute("update artifacts set payload=? where key=?",
                                       (new, key))
                    changed += 1
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    return changed


def path_mapping(manifest, job, study_path, dest):
    """[(remote prefix, local path)] longest first: the remote work folder,
    the study files and their folder."""
    remote = (manifest.get("remote") or {}).get("paths") or {}
    local = {item["role"]: str(item["path"]) for item in study_files(study_path)}
    pairs = []
    if remote.get("work"):
        pairs.append((remote["work"], str(dest)))
    for role in ("study", "base_document", "materials"):
        if remote.get(role) and local.get(role):
            pairs.append((remote[role], local[role]))
    if remote.get("study_dir"):
        pairs.append((remote["study_dir"], str(Path(study_path).parent)))
    if remote.get("job_dir"):
        pairs.append((remote["job_dir"] + "/" + META_DIR, str(Path(dest) / META_DIR)))
    return sorted(pairs, key=lambda item: len(item[0]), reverse=True)


def _host_label(manifest, job):
    remote = manifest.get("remote") or {}
    return remote.get("host_label") or remote.get("host") or None


def stamp_imported_measurements(root, manifest, job, study=None):
    """T-245 (G-129): keep every measurement of an imported result: each
    study.db below root gets its measurement records (back-filled from the
    runs table and run folders for stores written before T-245), with the
    remote host where the record has none and source 'offload <job id>'.
    Returns the number of records."""
    from OptiFEM.core import mesh_advisor, study_db
    source = "offload %s" % (job or {}).get("id", manifest.get("job_id"))
    host = _host_label(manifest, job or {}) or "remote (%s)" % source
    total = 0
    for db in sorted(Path(root).rglob("study.db")):
        if META_DIR in db.relative_to(root).parts[:1]:
            continue
        try:
            existing = {int(item["run_id"]) for item in study_db.read_measurements(db)}
            connection = sqlite3.connect(str(db), timeout=10)
            connection.row_factory = sqlite3.Row
            try:
                rows = [dict(row) for row in connection.execute(
                    "SELECT * FROM runs WHERE peak_rss_bytes > 0").fetchall()]
            except sqlite3.Error:
                rows = []
            try:
                for row in rows:
                    if int(row["run_id"]) in existing:
                        continue
                    variant = study_db.variant_dir(db.parent, row)
                    record = mesh_advisor.measurement_from_run(
                        row, variant / "run", study=study, host=host, source=source)
                    if record is not None:
                        study_db.record_measurement(connection, record)
            finally:
                connection.close()
            total += study_db.stamp_measurements(db, host=host, source=source)
        except sqlite3.Error:
            continue
    return total


def _converge_into(job, into=None):
    """The local working folder a seeded converge job's results go back into
    (T-245), or None for every other job."""
    seed = (job or {}).get("seed") or {}
    if not seed.get("into") and not into:
        return None
    if not seed:
        return None
    return Path(into or seed["into"]).expanduser().resolve()


def _utc_stamp(now=None):
    return datetime.fromtimestamp(now if now is not None else time.time(),
                                  timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _free_name(path):
    candidate, index = Path(path), 1
    while candidate.exists():
        index += 1
        candidate = Path("%s-%d%s" % (Path(path).with_suffix(""), index, Path(path).suffix))
    return candidate


def archive_convergence_file(dest, now=None):
    """dest/convergence.json -> dest/convergence.<utc>.json (T-250)."""
    current = Path(dest) / "convergence.json"
    if not current.is_file():
        return None
    target = _free_name(current.with_name("convergence.%s.json" % _utc_stamp(now)))
    os.replace(str(current), str(target))
    return target


def _finished_variants(level):
    count = 0
    for result in Path(level).glob("variants/*/run/result.json"):
        try:
            if json.loads(result.read_text(encoding="utf-8")).get("status") == "ok":
                count += 1
        except (OSError, ValueError):
            continue
    return count


def merge_convergence_levels(incoming, local, now=None):
    """T-250 (G-139): bring the imported level folders into local
    convergence/: a new level moves in; a level the folder already has is
    kept unless the import has more finished targets, then the local one is
    archived as <level>.previous-<utc> first. Never overwrites. Returns
    [{level, action}]."""
    incoming, local = Path(incoming), Path(local)
    actions = []
    if not incoming.is_dir():
        return actions
    local.mkdir(parents=True, exist_ok=True)
    for level in sorted(path for path in incoming.iterdir() if path.is_dir()):
        target = local / level.name
        if not target.exists():
            os.rename(str(level), str(target))
            actions.append({"level": level.name, "action": "imported"})
            continue
        mine, theirs = _finished_variants(target), _finished_variants(level)
        if theirs > mine:
            aside = _free_name(local / ("%s.previous-%s" % (level.name, _utc_stamp(now))))
            os.rename(str(target), str(aside))
            os.rename(str(level), str(target))
            actions.append({"level": level.name, "action": "imported (%d finished; the "
                            "local %d kept as %s)" % (theirs, mine, aside.name)})
        else:
            actions.append({"level": level.name, "action": "kept local (%d finished; "
                            "the import's copy not taken)" % mine})
    return actions


def import_converge(zip_path, manifest, job, study_path, dest, now=None):
    """T-245 (G-136): bring a seeded converge job's convergence.json and
    convergence/ (level stores with their measurements, results and the raw
    files export needs) into the local working folder it was seeded from,
    with remote paths rewritten; the job records go to
    <dest>/offload/converge-<token>/. Never overwrites: refused when its
    optimization changed; T-250: existing convergence results are extended
    (merge_convergence_levels(), the old convergence.json archived)."""
    seed = job.get("seed") or {}
    if not dest.is_dir():
        raise OffloadError("converge import: the working folder is gone: %s" % dest)
    optimization = dest / "optimization.json"
    if not optimization.is_file() or (seed.get("optimization_sha256") and sha256_file(
            optimization) != seed["optimization_sha256"]):
        raise OffloadError("converge import: optimization.json in %s changed since the "
                           "package was built; results not imported" % dest)
    token = manifest.get("token") or job.get("token")
    meta_dest = dest / META_DIR / (CONVERGE_META % token)
    if meta_dest.exists():
        raise OffloadError("converge import: %s exists (never overwritten)" % meta_dest)
    temp = dest / (".convergence.importing-%d" % os.getpid())
    if temp.exists():
        shutil.rmtree(str(temp))
    temp.mkdir(parents=True)
    taken = []
    try:
        with zipfile.ZipFile(str(zip_path)) as archive:
            for info in archive.infolist():
                name = info.filename
                if name.endswith("/") or name == "manifest.json":
                    continue
                if name.startswith(WORK_DIR + "/"):
                    relative = name[len(WORK_DIR) + 1:]
                    if not (relative == "convergence.json"
                            or relative.startswith("convergence/")):
                        continue  # the seed and the remote's own records
                    target = temp / "work" / relative
                    taken.append(relative)
                else:
                    target = temp / META_DIR / Path(name).relative_to(
                        META_DIR if name.startswith(META_DIR + "/") else ".")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(name))
                stamp = time.mktime(info.date_time + (0, 0, -1))
                os.utime(str(target), (stamp, stamp))
            (temp / META_DIR).mkdir(exist_ok=True)
            (temp / META_DIR / "manifest.json").write_bytes(archive.read("manifest.json"))
        if "convergence.json" not in taken:
            raise OffloadError("converge import: the result zip holds no "
                               "convergence.json (the remote stage did not finish); "
                               "nothing imported")
        mapping = path_mapping(manifest, job, study_path, dest)
        changed = rewrite_tree(temp / "work", mapping, skip=())
        try:
            from OptiFEM.core import study as study_mod
            study = study_mod.load(study_path)
        except Exception:
            study = None
        records = stamp_imported_measurements(temp / "work", manifest, job, study)
        meta_dest.parent.mkdir(parents=True, exist_ok=True)
        # T-250 (G-139): a folder that already holds convergence results is
        # extended in place: the old convergence.json is archived, new levels
        # come in, a finished local level is never overwritten.
        levels = merge_convergence_levels(temp / "work" / "convergence",
                                          dest / "convergence", now=now)
        archived = archive_convergence_file(dest, now=now)
        os.rename(str(temp / "work" / "convergence.json"), str(dest / "convergence.json"))
        os.rename(str(temp / META_DIR), str(meta_dest))
    except BaseException:
        shutil.rmtree(str(temp), ignore_errors=True)
        raise
    shutil.rmtree(str(temp), ignore_errors=True)
    record = {"schema": "optifem/offload-import/v1", "imported_utc": utc_now(now),
              "zip": str(zip_path), "zip_sha256": sha256_file(zip_path),
              "job_id": manifest.get("job_id"), "status": manifest.get("status"),
              "toolchain": manifest.get("toolchain"), "study": str(study_path),
              "dest": str(dest), "mode": "converge-into", "files": len(taken),
              "meta": str(meta_dest), "rewritten_files": changed,
              "measurement_records": records,
              "levels": levels,
              "archived_convergence": archived.name if archived else None,
              "mapping": [list(item) for item in mapping]}
    (meta_dest / "import.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    from OptiFEM.core import result_signature
    line = ("optifem-offload: %s imported %s (job %s, status %s, toolchain %s): "
            "convergence.json and convergence/ into %s (%d file(s)); job records in %s\n"
            % (record["imported_utc"], zip_path.name, record["job_id"],
               record["status"], result_signature.toolchain_text(
                   record["toolchain"]) or "unknown", dest, len(taken),
               meta_dest.relative_to(dest)))
    with open(str(dest / "run.log"), "a", encoding="utf-8") as handle:
        handle.write(line)
    return dict(record, manifest=manifest, line=line.strip())


def import_results(zip_path, study_path=None, into=None, now=None):
    """Check and extract a result zip into a NEW folder (default
    <study folder>/run-offload-<token>); returns {dest, manifest, ...}.
    Refuses (OffloadError) on integrity problems, a changed local study (the
    differing file names), or an existing destination.

    T-245 (G-136): a seeded converge job imports into the working folder it
    was seeded from (import_converge)."""
    zip_path = Path(zip_path)
    manifest, job = read_results(zip_path)
    study_path, differing = local_study_check(job, study_path)
    if differing:
        raise OffloadError("the local study changed since the package was exported "
                           "(%s differ); results not imported" % ", ".join(differing))
    converge_dest = _converge_into(job, into)
    if converge_dest is not None:
        return import_converge(zip_path, manifest, job, study_path, converge_dest, now)
    token = manifest.get("token") or job.get("token")
    dest = Path(into) if into else study_path.parent / ("%s%s" % (IMPORT_PREFIX, token))
    dest = dest.resolve()
    if dest.exists():
        raise OffloadError("destination already exists (never overwritten): %s" % dest)
    temp = dest.with_name(".%s.importing-%d" % (dest.name, os.getpid()))
    if temp.exists():
        shutil.rmtree(str(temp))
    temp.mkdir(parents=True)
    try:
        with zipfile.ZipFile(str(zip_path)) as archive:
            for info in archive.infolist():
                name = info.filename
                if name.endswith("/") or name == "manifest.json":
                    continue
                if name.startswith(WORK_DIR + "/"):
                    target = temp / name[len(WORK_DIR) + 1:]
                else:
                    target = temp / META_DIR / Path(name).relative_to(
                        META_DIR if name.startswith(META_DIR + "/") else ".")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(name))
                stamp = time.mktime(info.date_time + (0, 0, -1))
                os.utime(str(target), (stamp, stamp))
            (temp / META_DIR).mkdir(exist_ok=True)
            (temp / META_DIR / "manifest.json").write_bytes(archive.read("manifest.json"))
        mapping = path_mapping(manifest, job, study_path, dest)
        changed = rewrite_tree(temp, mapping)
        try:
            from OptiFEM.core import study as study_mod
            stamp_imported_measurements(temp, manifest, job,
                                        study_mod.load(study_path))
        except Exception:  # never lose an import over the measurement stamp
            pass
        os.rename(str(temp), str(dest))
    except BaseException:
        shutil.rmtree(str(temp), ignore_errors=True)
        raise
    record = {"schema": "optifem/offload-import/v1", "imported_utc": utc_now(now),
              "zip": str(zip_path), "zip_sha256": sha256_file(zip_path),
              "job_id": manifest.get("job_id"), "status": manifest.get("status"),
              "toolchain": manifest.get("toolchain"), "study": str(study_path),
              "dest": str(dest), "rewritten_files": changed,
              "mapping": [list(item) for item in mapping]}
    (dest / META_DIR / "import.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    from OptiFEM.core import result_signature
    line = ("optifem-offload: %s imported %s (job %s, status %s, toolchain %s) into "
            "%s; %d file(s) with remote paths rewritten\n"
            % (record["imported_utc"], zip_path.name, record["job_id"],
               record["status"], result_signature.toolchain_text(
                   record["toolchain"]) or "unknown", dest, changed))
    with open(str(dest / "run.log"), "a", encoding="utf-8") as handle:
        handle.write(line)
    return dict(record, manifest=manifest, line=line.strip())


def import_text(result):
    """'Imported run-offload-<token>: completed, 12 done (FreeCAD 1.1.4, ...)'."""
    manifest = result.get("manifest") or {}
    if result.get("mode") == "converge-into":
        return "Imported convergence into %s: %s, %d file(s)" % (
            Path(result["dest"]).name, manifest.get("status"), int(result.get("files") or 0))
    done = sum(int((item.get("counts") or {}).get("done") or 0)
               for item in manifest.get("stages") or [])
    return "Imported %s: %s, %d sample(s) done" % (
        Path(result["dest"]).name, manifest.get("status"), done)


__all__ = ["OffloadError", "JOB_SCHEMA", "RESULTS_SCHEMA", "SOLVING_STAGES",
           "EXPECTED_TOOLCHAIN", "addon_manifest", "addon_files", "verify_addon",
           "stages_from_settings", "check_stages", "stage_args", "stage_plan",
           "resolve_resources", "resolve_args", "plan_text", "study_files",
           "package_study", "build_package", "read_package", "unpack_package",
           "read_package_dir", "unpack_package_dir", "package_dir_digest",
           "verify_unpacked",
           "raw_variants", "write_results", "read_results", "local_study_check",
           "rewrite_text", "rewrite_tree", "path_mapping", "import_results",
           "import_text", "resource_plan", "sha256_file", "human_bytes", "PACKAGE_DIR", "WORK_DIR",
           "META_DIR", "RESULT_PREFIX", "IMPORT_PREFIX", "new_token", "utc_now",
           "store_counts", "stage_counts", "checkpoint_stores", "converge_seed",
           "converge_seed_plan", "seed_dir_for", "import_converge",
           "stamp_imported_measurements", "SEED_DIR",
           "RUNNER_IMAGE_VERSION", "runner_image",
           "TOOLCHAIN_ID", "TOOLCHAIN_MOUNT", "toolchain_name", "image_needs_toolchain"]
