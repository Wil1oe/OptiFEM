"""Offload to a Slurm cluster (F-04 part 4, T-254).

``run_study.py --offload slurm --slurm-out <dir or zip>`` (and the Run tab's
Offload to > Slurm package...) writes ``optifem-slurm-<study>-<token>.zip``:
the unchanged job package (core/offload.py: job.json, study/, addon/,
README.txt) plus ``slurm/`` with the scripts rendered from
``resources/slurm/`` (README.md, env.sh, common.sh, check_cluster.sh,
build_sif.sh, setup_toolchain.sh, submit.sh, stage.sbatch or pilot.sbatch +
doe_array.sbatch + gather.sbatch). The runner image tar (built into a SIF on
the cluster) and the toolchain tar are NOT in the zip.

On the cluster every job runs the image's existing ``optifem-job`` entry
point through Apptainer with ``OPTIFEM_JOB_PY`` pointing at the PACKAGED
addon's ``cli/optifem_job.py`` (the unzipped package is bound read-only at
/job), so the new subcommands (array-prepare, array-task, gather) come with
the package and the runner image is not rebuilt.

Array mode: the pilot job prepares the job folder; array task i solves DOE
row i (the same Latin hypercube as a local optimize: same seed, same rows)
into ``<job>/tasks/<i>.partial`` and renames it to ``<job>/tasks/<i>`` when
the row is complete; ``gather`` checks every task (T-235 completeness),
reports the missing indices, or merges the rows (index order, so run ids
match a local run) into work/doe and runs the rest of optimize (infill,
verify) and converge, then writes the usual result zip.

Pure Python (no FreeCAD, no Qt) apart from the optional design volumes.
"""

import io
import json
import math
import os
import re
import shutil
import sqlite3
import zipfile
from pathlib import Path

from OptiFEM.core import offload

ADDON_DIR = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ADDON_DIR / "resources" / "slurm"
SLURM_DIR = "slurm"
MODES = ("single", "array")
PREFIX = "optifem-slurm-"
# Every file of slurm/ (mode-specific ones last); executable bits as listed.
COMMON_FILES = ("README.md", "env.sh", "common.sh", "check_cluster.sh",
                "build_sif.sh", "setup_toolchain.sh", "submit.sh")
MODE_FILES = {"single": ("stage.sbatch",),
              "array": ("pilot.sbatch", "doe_array.sbatch", "gather.sbatch")}
EXECUTABLE = (".sh", ".sbatch")
SOURCED = ("env.sh", "common.sh")
# Requests (hub decision 3): memory = per-run peak x concurrent runs + the
# guard's reserve (max(2 GiB, 15 % of the limit), core.mesh_advisor) + the
# stage process itself (FreeCADCmd running run_study); time = estimate x 1.5,
# at least 30 min.
STAGE_OVERHEAD_BYTES = 768 * 1024 ** 2
MEM_STEP_MB = 256
TIME_FACTOR = 1.5
TIME_MIN_S = 30 * 60
# Per job: FreeCAD start, model recompute and the design-volume evaluation.
JOB_OVERHEAD_S = 180
# Per-run peak assumed when this process cannot estimate one (no model volume:
# no FreeCAD here and no declared part volumes); the guard inside still
# decides with its own numbers.
UNKNOWN_PER_RUN_BYTES = 4 * 1024 ** 3
DEFAULT_WORKERS = 4
DEFAULT_THREADS = 1
DEFAULT_MAX_ARRAY = 8
# A planning budget for the request maths only (no run ever reads it): the
# per-run peak does not depend on the budget.
_PLANNING_INFO = {"total": 1 << 50, "available": 1 << 50}
TASKS_DIR = "tasks"
PARTIAL = ".partial"
TASK_FILE = "task.json"
TASK_SCHEMA = "optifem/slurm-task/v1"
GATHER_FILE = "gather.json"
_TOKEN = re.compile(r"@([A-Z0-9_]+)@")


class SlurmError(offload.OffloadError):
    """A refusal of the Slurm package or of a cluster step."""


# ------------------------------------------------------------- formatting
def parse_time(text):
    """Seconds of a Slurm time ('MM', 'MM:SS', 'HH:MM:SS', 'D-HH', 'D-HH:MM',
    'D-HH:MM:SS'); SlurmError when malformed."""
    value = str(text or "").strip()
    match = re.fullmatch(r"(?:(\d+)-)?(\d+)(?::(\d+))?(?::(\d+))?", value)
    if not match:
        raise SlurmError("time %r is not a Slurm time (HH:MM:SS)" % text)
    days, first, second, third = match.groups()
    numbers = [int(item) for item in (first, second, third) if item is not None]
    if days is not None:
        hours, minutes, seconds = (numbers + [0, 0, 0])[:3]
        total = int(days) * 86400 + hours * 3600 + minutes * 60 + seconds
    elif len(numbers) == 1:
        total = numbers[0] * 60
    elif len(numbers) == 2:
        total = numbers[0] * 60 + numbers[1]
    else:
        total = numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    if total <= 0:
        raise SlurmError("time %r must be positive" % text)
    return total


def format_time(seconds):
    """'HH:MM:SS' ('D-HH:MM:SS' from one day)."""
    seconds = int(math.ceil(float(seconds)))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    text = "%02d:%02d:%02d" % (hours, minutes, secs)
    return ("%d-%s" % (days, text)) if days else text


def request_time_s(estimate_s):
    """--time: the plan's estimate x 1.5, at least 30 min, whole minutes."""
    value = max(TIME_MIN_S, float(estimate_s or 0) * TIME_FACTOR)
    return int(math.ceil(value / 60.0) * 60)


def request_mem_mb(need_bytes):
    """--mem (MB) for `need_bytes` of concurrent runs: the guard keeps
    max(2 GiB, 15 %) of the limit in reserve and the stage process uses some
    too, so limit >= max(need + overhead + 2 GiB, (need + overhead) / 0.85);
    rounded up to 256 MB."""
    from OptiFEM.core import mesh_advisor
    used = float(need_bytes or 0) + STAGE_OVERHEAD_BYTES
    limit = max(used + mesh_advisor.RESERVE_MIN_BYTES,
                used / (1.0 - mesh_advisor.RESERVE_FRACTION))
    megabytes = limit / 1024.0 ** 2
    return int(math.ceil(megabytes / MEM_STEP_MB) * MEM_STEP_MB)


def guard_budget_bytes(mem_mb, usage_bytes=STAGE_OVERHEAD_BYTES):
    """The memory guard's budget inside a job of --mem mem_mb (the cgroup
    limit), with usage_bytes already used: limit - usage - reserve."""
    from OptiFEM.core import mesh_advisor
    limit = int(mem_mb) * 1024 ** 2
    return max(0, limit - int(usage_bytes) - mesh_advisor.reserve_bytes(limit))


# ------------------------------------------------------------- array indices
def array_spec(indices, max_parallel=None):
    """'0-11%3' / '3,7%2' of sorted unique indices (ranges compressed)."""
    values = sorted(set(int(item) for item in indices))
    if not values:
        raise SlurmError("no array index")
    if values[0] < 0:
        raise SlurmError("array indices must be >= 0")
    parts = []
    start = previous = values[0]
    for value in values[1:] + [None]:
        if value is not None and value == previous + 1:
            previous = value
            continue
        parts.append(str(start) if start == previous else "%d-%d" % (start, previous))
        if value is not None:
            start = previous = value
    text = ",".join(parts)
    if max_parallel:
        text += "%%%d" % max(1, int(max_parallel))
    return text


def parse_array_spec(spec):
    """(indices, max_parallel or None) of '0-11%3', '1,3,5-7', '0-10:2'."""
    text = str(spec or "").strip()
    limit = None
    if "%" in text:
        text, limit_text = text.split("%", 1)
        limit = int(limit_text)
    indices = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if ":" in part:
            part, step_text = part.split(":", 1)
            step = int(step_text)
        if "-" in part:
            low, high = (int(item) for item in part.split("-", 1))
            indices.extend(range(low, high + 1, step))
        else:
            indices.append(int(part))
    if not indices:
        raise SlurmError("array spec %r has no index" % spec)
    return sorted(set(indices)), limit


# ------------------------------------------------------------- the plan
def _arg(args, flag, cast=float):
    return offload._arg(args, flag, cast)


def _stage(job, name):
    return next((item for item in job.get("stages") or [] if item["stage"] == name), None)


def optimize_counts(job, study):
    """{samples, seed, selection, infill_rounds, infill_batch, verify_total}
    of the job's optimize stage (the rules of cli/run_study.optimize_study)."""
    item = _stage(job, "optimize")
    if item is None:
        return None
    args = item["args"]
    from OptiFEM.cli import run_study
    samples = int(_arg(args, "--optimize-samples", int) or run_study.OPT_SAMPLES)
    seed = int(_arg(args, "--optimize-seed", int) or 0)
    selection = _arg(args, "--selection", str) or \
        ((study.get("optimization") or {}).get("selection")) or "surrogate"
    import contextlib
    with contextlib.redirect_stderr(io.StringIO()):
        min_pareto = run_study._resolve_min_pareto(study)
        rounds = 0
        if selection != "direct":
            rounds = run_study._effective_infill_rounds(
                min_pareto, run_study._resolve_infill_rounds(study))[0]
    verify = 1 if (selection == "direct" or min_pareto <= 1) else 12
    return {"samples": samples, "seed": seed, "selection": selection,
            "infill_rounds": rounds, "infill_batch": run_study.INFILL_BATCH,
            "verify_total": verify}


def _design_volumes(study, study_path):
    """Largest design of the parameter ranges when FreeCAD is importable,
    else the study volume (with the runner's fallback factor)."""
    from OptiFEM.core import mesh_advisor
    try:
        import FreeCAD  # noqa: F401
        from OptiFEM.core import runner as core_runner
        import tempfile
        holder = tempfile.mkdtemp(prefix="optifem-slurm-volumes-")
        try:
            base = offload._base_document(study, study_path)
            return core_runner.design_volumes(study, base, [], bounds=True,
                                              cache_dir=holder,
                                              base_volume=mesh_advisor.study_volume(study),
                                              write=False)
        finally:
            shutil.rmtree(holder, ignore_errors=True)
    except Exception:
        return None


def slurm_plan(job, study_path, mode, workers, threads, calib=None, volumes=None,
               time_override=None):
    """Per-job requests of a Slurm package: {role: {mem_mb, cpus, time,
    time_s, need_bytes, runs, line}} plus the basis lines.

    single: 'stage' (the whole chain: pilot, DOE/infill with `workers`
    concurrent runs, verify, converge); array: 'pilot', 'task' (one DOE row,
    threads per run) and 'gather' (infill/verify/converge with `workers`)."""
    from OptiFEM.core import mesh_advisor, mesh_settings
    from OptiFEM.core import study as study_mod
    if mode not in MODES:
        raise SlurmError("unknown Slurm mode %r (single or array)" % mode)
    study = study_mod.load(study_path)
    workers, threads = max(1, int(workers)), max(1, int(threads))
    cores = workers * threads + 2
    planned = offload.resource_plan(dict(job, resources={"workers": workers,
                                                         "threads_per_worker": threads}),
                                    study_path, cores=cores, info=_PLANNING_INFO,
                                    volumes=volumes, calib=calib)
    phases = {item["phase"]: item for item in planned["stages"]}
    # Nothing is measured inside the job before its pilot: the pilot (and a
    # single-mode job's first phase) is admitted on the guard's default basis.
    first = planned
    if calib is not None and _stage(job, "pilot"):
        first = offload.resource_plan(dict(job, resources={"workers": workers,
                                                           "threads_per_worker": threads}),
                                      study_path, cores=cores, info=_PLANNING_INFO,
                                      volumes=volumes, calib=None)
        phases["pilot"] = next((item for item in first["stages"]
                                if item["phase"] == "pilot"), phases.get("pilot"))

    unknown = []

    def per_run(phase):
        item = phases.get(phase)
        if item is None:
            return 0
        if not item.get("per_run_bytes"):
            unknown.append(phase)
            return UNKNOWN_PER_RUN_BYTES
        return int(item["per_run_bytes"])

    counts = optimize_counts(job, study)
    if mode == "array" and counts is None:
        raise SlurmError("array mode needs the optimize stage (one array task per "
                         "DOE sample); use --slurm-mode single for %s"
                         % offload.plan_text(job))
    mesh = dict(mesh_settings.effective_mesh(study, use_override=False))
    optimize = _stage(job, "optimize") or _stage(job, "pilot") or job["stages"][0]
    if _arg(optimize["args"], "--mesh-size") is not None:
        mesh["size"] = _arg(optimize["args"], "--mesh-size")
    if _arg(optimize["args"], "--mesh-order", int) is not None:
        mesh["order"] = _arg(optimize["args"], "--mesh-order", int)
    estimate = mesh_advisor.run_time_estimate(study, size=float(mesh["size"]),
                                              order=int(mesh.get("order") or 1),
                                              calib=calib) if calib else None
    timeout = None
    for item in job.get("stages") or []:
        timeout = _arg(item["args"], "--timeout", int) or timeout
    if estimate:
        run_s = float(estimate["time_per_run_s"])
        # (the calibration's folder is a path on this computer: not shipped)
        time_basis = "%.0f s per run (mesh estimate from the measured runs of this " \
            "study)" % run_s
    else:
        run_s = float(timeout or 1800)
        time_basis = ("%.0f s per run (no measured run of this study: the "
                      "per-sample timeout)" % run_s)
    verify = phases.get("optimize verify") or {}
    vscale = 1.0
    if verify.get("size") and mesh.get("size"):
        vscale = max(1.0, (float(mesh["size"]) / float(verify["size"])) ** 3)
    converge = next((item for name, item in phases.items()
                     if name.startswith("converge")), None)

    def waves(total, concurrent):
        return int(math.ceil(float(total) / max(1, concurrent))) if total else 0

    doe_need = per_run("optimize DOE/infill")
    verify_need = 0
    infill_runs = 0.0
    verify_runs = 0.0
    if counts:
        vparallel = min(workers, counts["verify_total"])
        verify_need = (per_run("optimize verify") if verify and not verify.get("skipped")
                       else 0) * vparallel
        infill_runs = counts["infill_rounds"] * waves(counts["infill_batch"], workers)
        verify_runs = vscale * waves(counts["verify_total"], workers) \
            if not verify.get("skipped") else 0.0
    converge_need = converge_runs = 0
    if converge:
        cworkers = max(1, min(2, workers))
        converge_need = per_run(converge["phase"]) * cworkers
        levels = _arg(_stage(job, "converge")["args"], "--converge-levels", int) or 3
        ratio = _arg(_stage(job, "converge")["args"], "--converge-ratio") or 1.5
        converge_runs = sum(float(ratio) ** (3 * level) for level in range(levels)) \
            * waves(2, cworkers)
    pilot_need = per_run("pilot")
    roles = {}

    def role(name, need, cpus, runs, what):
        estimate_s = JOB_OVERHEAD_S + run_s * runs
        time_s = parse_time(time_override) if time_override else request_time_s(estimate_s)
        roles[name] = {"mem_mb": request_mem_mb(need), "cpus": int(cpus),
                       "time_s": time_s, "time": format_time(time_s),
                       "need_bytes": int(need), "runs": round(runs, 2),
                       "estimate_s": int(estimate_s), "what": what}
        roles[name]["line"] = "%s: --mem=%dM --cpus-per-task=%d --time=%s (%s)" % (
            name, roles[name]["mem_mb"], roles[name]["cpus"], roles[name]["time"], what)

    gb = lambda value: mesh_advisor.format_bytes(value)  # noqa: E731
    if mode == "single":
        doe_runs = waves(counts["samples"], workers) if counts else 0
        need = max(pilot_need, doe_need * workers, verify_need, converge_need)
        role("stage", need, workers * threads,
             (1 if _stage(job, "pilot") else 0) + doe_runs + infill_runs + verify_runs
             + converge_runs,
             "whole chain; %d worker(s) x %d thread(s); peak %s" % (
                 workers, threads, gb(need)))
    else:
        role("pilot", pilot_need, threads, 1 if _stage(job, "pilot") else 0,
             "pilot sample; 1 run of %s" % gb(pilot_need))
        role("task", doe_need, threads, 1,
             "one DOE sample per array task; 1 run of %s" % gb(doe_need))
        need = max(doe_need * workers if counts["infill_rounds"] else 0,
                   verify_need, converge_need)
        role("gather", need, workers * threads,
             infill_runs + verify_runs + converge_runs,
             "merge + infill/verify%s; %d worker(s) x %d thread(s); peak %s" % (
                 " + converge" if converge else "", workers, threads, gb(need)))
    basis = [item.get("line") for item in planned["stages"]]
    lines = ["memory per run: %s" % ("; ".join(
        "%s %s (%s)" % (item["phase"], gb(item.get("per_run_bytes") or 0),
                        "measured" if not item.get("probe") else "default basis, probe")
        for item in phases.values() if item.get("per_run_bytes")) or "not estimated"),
        "pilot: the guard's default basis (nothing is measured inside the job before "
        "the pilot); later phases: %s" % ("the measured basis of %s" % "this study"
                                          if calib else "the default basis too"),
        "time: %s; requests = estimate x %.1f, at least %d min%s"
        % (time_basis, TIME_FACTOR, TIME_MIN_S // 60,
           " (overridden: --slurm-time %s)" % time_override if time_override else ""),
        "memory requests = runs x per-run peak + %s stage process + the guard's "
        "reserve (max(2 GB, 15 %%))" % gb(STAGE_OVERHEAD_BYTES)]
    if planned.get("volume"):
        lines.append("volume: %s" % planned["volume"])
    if unknown:
        lines.append("memory per run not estimated here for %s (no model volume: "
                     "FreeCAD not in this process and no declared part volumes); "
                     "assumed %s per run" % (", ".join(sorted(set(unknown))),
                                            gb(UNKNOWN_PER_RUN_BYTES)))
    return {"mode": mode, "workers": workers, "threads": threads, "roles": roles,
            "optimize": counts, "lines": lines, "basis": basis,
            "per_run_bytes": {name: item.get("per_run_bytes")
                              for name, item in phases.items()}}


# ------------------------------------------------------------- templates
def render(text, values):
    """Replace @NAME@ placeholders; SlurmError naming any left over."""
    missing = sorted(set(name for name in _TOKEN.findall(text) if name not in values))
    if missing:
        raise SlurmError("template placeholders without a value: %s" % ", ".join(missing))
    return _TOKEN.sub(lambda match: str(values[match.group(1)]), text)


def sbatch_header(role, request, job_name, partition=None, account=None, array=None):
    """The #SBATCH block of one script (stdout/stderr go where submit.sh
    says: <job folder>/slurm/%x-%j.out)."""
    lines = ["#SBATCH --job-name=%s" % job_name,
             "#SBATCH --nodes=1",
             "#SBATCH --ntasks=1",
             "#SBATCH --cpus-per-task=%d" % request["cpus"],
             "#SBATCH --mem=%dM" % request["mem_mb"],
             "#SBATCH --time=%s" % request["time"]]
    if array:
        lines.append("#SBATCH --array=%s" % array)
    if partition:
        lines.append("#SBATCH --partition=%s" % partition)
    if account:
        lines.append("#SBATCH --account=%s" % account)
    return "\n".join(lines)


def template_names(mode):
    return list(COMMON_FILES) + list(MODE_FILES[mode])


def slurm_files(job, plan, mode, partition=None, account=None, max_array=None,
                template_dir=None):
    """[(slurm/<name>, text)] of the rendered scripts."""
    template_dir = Path(template_dir or TEMPLATE_DIR)
    token = job["token"]
    short = "optifem-%s" % token[-6:]
    counts = plan.get("optimize") or {}
    samples = int(counts.get("samples") or 0)
    max_array = int(max_array or DEFAULT_MAX_ARRAY)
    roles = plan["roles"]
    values = {"TOKEN": token, "JOB_ID": job["id"], "MODE": mode,
              "STUDY": job.get("study_name") or job["id"],
              "PACKAGE": job["package_name"], "SAMPLES": samples,
              "LAST_INDEX": max(0, samples - 1), "MAX_ARRAY": max_array,
              "SEED": counts.get("seed", 0),
              "IMAGE_VERSION": offload.RUNNER_IMAGE_VERSION,
              "IMAGE_TAG": offload.runner_image(),
              "TOOLCHAIN_ID": offload.TOOLCHAIN_ID,
              "TOOLCHAIN_NAME": offload.toolchain_name(),
              "TOOLCHAIN_MOUNT": offload.TOOLCHAIN_MOUNT,
              "PLAN": offload.plan_text(job),
              "RESOURCES": "\n".join("#   %s" % roles[name]["line"] for name in roles),
              "BASIS": "\n".join("#   %s" % line for line in plan["lines"]),
              "README_RESOURCES": "\n".join("- %s" % roles[name]["line"]
                                            for name in roles),
              "README_BASIS": "\n".join("- %s" % line for line in plan["lines"]),
              "PARTITION": partition or "", "ACCOUNT": account or ""}
    if mode == "single":
        values["SBATCH_STAGE"] = sbatch_header("stage", roles["stage"], short + "-run",
                                               partition, account)
    else:
        values["SBATCH_PILOT"] = sbatch_header("pilot", roles["pilot"], short + "-pilot",
                                               partition, account)
        values["SBATCH_TASK"] = sbatch_header("task", roles["task"], short + "-doe",
                                              partition, account,
                                              array=array_spec(range(samples), max_array))
        values["SBATCH_GATHER"] = sbatch_header("gather", roles["gather"],
                                                short + "-gather", partition, account)
    import shlex
    values["README_RESOURCES_SH"] = "\n".join(
        "  printf '      %%s\\n' %s" % shlex.quote(roles[name]["line"]) for name in roles)
    for part in ("head", "tail"):
        values["README_%s" % part.upper()] = render(
            (template_dir / ("README-%s.md" % part)).read_text(encoding="utf-8"),
            values).rstrip("\n")
    files = []
    for name in template_names(mode):
        source = template_dir / name
        if name == "README.md":
            source = template_dir / ("README-%s.md" % mode)
        text = render(source.read_text(encoding="utf-8"), values)
        files.append(("%s/%s" % (SLURM_DIR, name), text))
    return files


# ------------------------------------------------------------- package
def default_resources(settings):
    """(workers, threads) a Slurm package asks for: the explicit values,
    else 4 workers (at most the DOE samples) x 1 thread."""
    workers = settings.get("workers")
    threads = settings.get("threads_per_worker")
    samples = int(settings.get("samples") or DEFAULT_WORKERS)
    if workers in (None, "", offload.AUTO):
        workers = max(1, min(DEFAULT_WORKERS, samples))
    if threads in (None, "", offload.AUTO):
        threads = DEFAULT_THREADS
    return (offload._count(workers, "workers", allow_auto=False),
            offload._count(threads, "threads per worker", allow_auto=False))


def calibration_for(study_path, calib_dir=None):
    """The measured basis (T-245) of the given local working folder, else of
    the study's working folder / study folder; None without one."""
    from OptiFEM.core import mesh_advisor
    from OptiFEM.core import study as study_mod
    study = study_mod.load(study_path)
    candidates = []
    if calib_dir:
        candidates.append(Path(calib_dir))
    working = ((study.get("ui") or {}).get("working_dir"))
    if working:
        candidates.append(Path(working))
    candidates.append(Path(study_path).resolve().parent)
    for candidate in candidates:
        try:
            calib = mesh_advisor.calibration(candidate, study)
        except Exception:
            calib = None
        if calib:
            return calib, str(candidate)
    return None, None


def build_slurm_package(study_path, stages, settings=None, out=None, mode="single",
                        partition=None, account=None, time=None, max_array=None,
                        calib_dir=None, token=None, now=None, full_chain=False,
                        addon_dir=None, volumes=None, converge_source=None,
                        template_dir=None):
    """Write optifem-slurm-<study>-<token>.zip (+ <zip stem>.README.md beside
    it); returns {path, readme, bytes, sha256, job, plan, line}. `out` is a
    folder or a .zip path."""
    import tempfile
    settings = dict(settings or {})
    if mode not in MODES:
        raise SlurmError("--slurm-mode must be single or array (got %r)" % mode)
    if time:
        parse_time(time)
    if max_array is not None and int(max_array) < 1:
        raise SlurmError("--slurm-max-array must be at least 1")
    for label, value in (("partition", partition), ("account", account)):
        if value and not re.fullmatch(r"[A-Za-z0-9_.,-]+", str(value)):
            raise SlurmError("--slurm-%s %r has characters Slurm does not accept"
                             % (label, value))
    workers, threads = default_resources(settings)
    settings["workers"], settings["threads_per_worker"] = workers, threads
    if mode == "array" and "optimize" not in [str(item).lower() for item in stages]:
        raise SlurmError("array mode needs the optimize stage (one array task per "
                         "DOE sample); use --slurm-mode single")
    holder = Path(tempfile.mkdtemp(prefix="optifem-slurm-"))
    try:
        built = offload.build_package(study_path, stages, settings, out_dir=holder,
                                      token=token, now=now, full_chain=full_chain,
                                      addon_dir=addon_dir, converge_source=converge_source)
        job = built["job"]
        calib, calib_source = calibration_for(study_path, calib_dir)
        if volumes is None:
            from OptiFEM.core import study as study_mod
            volumes = _design_volumes(study_mod.load(study_path), study_path)
        plan = slurm_plan(job, study_path, mode,
                          workers, threads, calib=calib, volumes=volumes,
                          time_override=time)
        plan["calibration_source"] = calib_source
        name = "%s%s-%s.zip" % (PREFIX, offload.slug(job.get("study_name") or
                                                     Path(study_path).stem),
                                job["token"])
        job = dict(job, package_name=name, runner="slurm (%s)" % mode,
                   slurm={"mode": mode, "workers": workers, "threads": threads,
                          "partition": partition, "account": account,
                          "max_array": int(max_array or DEFAULT_MAX_ARRAY),
                          "time_override": time, "requests": plan["roles"],
                          "optimize": plan["optimize"], "basis": plan["lines"],
                          "calibration_source": calib_source})
        files = slurm_files(job, plan, mode, partition, account, max_array,
                            template_dir)
        buffer = io.BytesIO()
        with zipfile.ZipFile(built["path"]) as source, \
                zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for info in source.infolist():
                data = source.read(info.filename)
                if info.filename == "job.json":
                    data = (json.dumps(job, indent=2, sort_keys=True) + "\n").encode()
                archive.writestr(info, data)
            for member, text in files:
                archive.writestr(offload._zip_info(member, executable=member.endswith(
                    EXECUTABLE) and Path(member).name not in SOURCED), text)
        data = buffer.getvalue()
    finally:
        shutil.rmtree(str(holder), ignore_errors=True)
    out = Path(out or Path(study_path).resolve().parent)
    target = out if str(out).endswith(".zip") else out / name
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".part")
    temp.write_bytes(data)
    os.replace(str(temp), str(target))
    readme = target.with_name(target.stem + ".README.md")
    readme.write_text(dict(files)["%s/README.md" % SLURM_DIR], encoding="utf-8")
    line = "%s %s %s mode %s %s" % (
        offload.plan_text(job), chr(0xB7), job["runner"], chr(0xB7),
        "; ".join(plan["roles"][name]["line"] for name in plan["roles"]))
    return {"path": str(target), "readme": str(readme), "bytes": len(data),
            "sha256": offload.sha256_bytes(data), "job": job, "plan": plan,
            "line": line}


# ------------------------------------------------------------- the job folder
def tasks_root(job_dir):
    return Path(job_dir) / TASKS_DIR


def task_final(job_dir, index):
    return tasks_root(job_dir) / str(int(index))


def task_partial(job_dir, index):
    return tasks_root(job_dir) / ("%d%s" % (int(index), PARTIAL))


def read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json_atomic(path, payload):
    path = Path(path)
    temp = path.with_name(path.name + ".tmp")
    with open(str(temp), "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(str(temp), str(path))
    return path


def slurm_env(environ=None):
    """The Slurm job facts of this process (job id, array job/task, node,
    cpus, memory); {} outside Slurm."""
    environ = os.environ if environ is None else environ
    keys = {"job_id": "SLURM_JOB_ID", "array_job_id": "SLURM_ARRAY_JOB_ID",
            "array_task_id": "SLURM_ARRAY_TASK_ID", "job_name": "SLURM_JOB_NAME",
            "node": "SLURMD_NODENAME", "nodelist": "SLURM_JOB_NODELIST",
            "cpus": "SLURM_CPUS_PER_TASK", "mem_mb": "SLURM_MEM_PER_NODE",
            "partition": "SLURM_JOB_PARTITION", "account": "SLURM_JOB_ACCOUNT",
            "restart_count": "SLURM_RESTART_COUNT", "role": "OPTIFEM_SLURM_ROLE"}
    found = {key: environ.get(name) for key, name in keys.items() if environ.get(name)}
    if not found.get("job_id"):
        return {}
    if not found.get("node") and found.get("nodelist"):
        found["node"] = found["nodelist"]
    return found


def next_aside(path, label):
    """<path>.<label>-<n> that does not exist yet."""
    index = 1
    while True:
        candidate = Path("%s.%s-%d" % (path, label, index))
        if not candidate.exists():
            return candidate
        index += 1


def task_check(final, expect_hash=None):
    """(ok, reason, info) of a finished task folder: task.json says it
    finished, its DOE store has the row of its sample, and a 'done' row has
    a complete result (T-235: ok result.json of the latest solve, job.frd of
    the recorded size); a 'failed' row with its result.json counts as a
    complete (failed) sample, as in a local run."""
    final = Path(final)
    record = read_json(final / TASK_FILE)
    if not record:
        return False, "no task.json", {}
    if record.get("state") not in ("done", "failed-sample"):
        return False, "task state %s" % record.get("state"), record
    digest = expect_hash or record.get("param_hash")
    status, reason = sample_state(final / "work", digest)
    if status is None:
        return False, reason, record
    return True, None, dict(record, row_status=status)


def sample_state(work, digest):
    """(status, reason) of one DOE sample in a task's work folder: 'done'
    (a complete result, T-235), 'failed-sample' (a failed row with its
    result.json: a complete, failed sample) or None with the reason."""
    from OptiFEM.core import result_signature, study_db
    db = Path(work) / "doe" / "study.db"
    try:
        rows = [row for row in study_db.read_rows(db)
                if row.get("param_hash") == digest] if db.is_file() else []
    except sqlite3.Error as exc:
        return None, "task store unreadable (%s)" % exc
    if not digest:
        return None, "no sample hash recorded"
    if not rows:
        return None, "no DOE row %s in the task store" % str(digest)[:12]
    row = rows[-1]
    variant = study_db.variant_dir(db.parent, row)
    if row.get("status") == "done":
        check = result_signature.check_result(variant, row.get("signature"))
        if not check["ok"]:
            return None, "incomplete result (%s)" % check["reason"]
        return "done", None
    if row.get("status") == "failed" and (variant / "run" / "result.json").is_file():
        return "failed-sample", None
    return None, "row %s" % row.get("status")


def task_reason(job_dir, index):
    """Why task <index> has no complete folder: its last record (partial or
    the newest attempt), or 'never started'."""
    root = tasks_root(job_dir)
    candidates = [task_partial(job_dir, index)] + sorted(
        root.glob("%d.attempt-*" % int(index)) if root.is_dir() else [],
        key=lambda path: path.stat().st_mtime, reverse=True) + sorted(
        root.glob("%d.rejected-*" % int(index)) if root.is_dir() else [],
        key=lambda path: path.stat().st_mtime, reverse=True)
    for folder in candidates:
        record = read_json(Path(folder) / TASK_FILE)
        if record:
            text = record.get("state") or "unknown"
            if record.get("reason"):
                text += " (%s)" % record["reason"]
            facts = []
            if record.get("wall_s") is not None:
                facts.append("after %.0f s" % float(record["wall_s"]))
            slurm = record.get("slurm") or {}
            if slurm.get("job_id"):
                facts.append("job %s" % slurm["job_id"])
            if slurm.get("node"):
                facts.append("node %s" % slurm["node"])
            if record.get("state") == "running":
                text = ("no final record (killed: SIGKILL after the --time limit, "
                        "node failure or out of memory)")
            return text + ((" " + ", ".join(facts)) if facts else ""), record
    return "never started (no task folder)", None


def scan_tasks(job_dir, samples, hashes=None):
    """{complete: [i], missing: [i], reasons: {i: text}, records: {i: task}}
    after the deep check of every finished folder; a finished folder that
    fails the check is moved aside (<i>.rejected-<n>) so it is re-run."""
    complete, missing, reasons, records = [], [], {}, {}
    for index in range(int(samples)):
        final = task_final(job_dir, index)
        expect = (hashes or {}).get(index)
        if final.is_dir():
            ok, reason, record = task_check(final, expect)
            records[index] = record
            if ok:
                complete.append(index)
                continue
            aside = next_aside(final, "rejected")
            os.rename(str(final), str(aside))
            reasons[index] = "finished folder rejected: %s (kept as %s)" % (
                reason, aside.name)
            missing.append(index)
            continue
        reasons[index], record = task_reason(job_dir, index)
        if record:
            records[index] = record
        missing.append(index)
    return {"complete": complete, "missing": missing, "reasons": reasons,
            "records": records}


def _columns(connection, table):
    try:
        return [row[1] for row in connection.execute("PRAGMA table_info(%s)" % table)]
    except sqlite3.Error:
        return []


def merge_tasks(job_dir, indices, work):
    """Merge the complete task stores (index order) into <work>/doe: one
    row per sample with the next run id (a local optimize enqueues the DOE
    rows in the same order), the variant folders copied with their remote
    paths rewritten, measurement records kept. Builds <work>/.doe.merging and
    renames it to <work>/doe (refused when work/doe exists). Returns
    {rows, done, failed, path}."""
    from OptiFEM.core import study_db
    work = Path(work)
    target = work / "doe"
    if target.exists():
        raise SlurmError("gather: %s exists (never overwritten)" % target)
    temp = work / ".doe.merging"
    if temp.exists():
        shutil.rmtree(str(temp))
    temp.mkdir(parents=True)
    store = study_db.RunStore(temp / "study.db")
    store.close()
    connection = sqlite3.connect(str(temp / "study.db"))
    study_db.ensure_measurements(connection)
    done = failed = 0
    try:
        for index in sorted(indices):
            final = task_final(job_dir, index)
            source_work = final / "work"
            db = source_work / "doe" / "study.db"
            src = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            src.row_factory = sqlite3.Row
            try:
                rows = [dict(row) for row in src.execute("SELECT * FROM runs ORDER BY run_id")]
                try:
                    measures = {int(row["run_id"]): dict(row) for row in
                                src.execute("SELECT * FROM measurements")}
                except sqlite3.Error:
                    measures = {}
            finally:
                src.close()
            mapping = [(str(source_work / "doe"), str(target)),
                       (str(source_work), str(work))]
            for row in rows:
                if row.get("status") not in ("done", "failed"):
                    continue
                present = _columns(connection, "runs")
                for column in row:
                    if column not in present:
                        connection.execute("ALTER TABLE runs ADD COLUMN %s" % column)
                old_id = int(row.pop("run_id"))
                row["result_path"] = offload.rewrite_text(row.get("result_path"), mapping)
                names = list(row)
                cursor = connection.execute(
                    "INSERT INTO runs (%s) VALUES (%s)" % (
                        ", ".join(names), ", ".join("?" for _name in names)),
                    tuple(row[name] for name in names))
                new_id = cursor.lastrowid
                if old_id in measures:
                    record = dict(measures[old_id], run_id=new_id)
                    study_db.record_measurement(connection, record)
                if row["status"] == "done":
                    done += 1
                else:
                    failed += 1
                variant = study_db.variant_name(row)
                src_dir = source_work / "doe" / "variants" / variant
                dst_dir = temp / "variants" / variant
                if src_dir.is_dir():
                    shutil.copytree(str(src_dir), str(dst_dir), copy_function=shutil.copy2)
                    offload.rewrite_tree(dst_dir, mapping, skip=())
            connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    finally:
        connection.close()
    os.rename(str(temp), str(target))
    return {"rows": done + failed, "done": done, "failed": failed, "path": str(target)}


def doe_store_complete(work, hashes):
    """True when <work>/doe holds a done/failed row of every hash (a gather
    that merged before and stopped later)."""
    from OptiFEM.core import study_db
    db = Path(work) / "doe" / "study.db"
    if not db.is_file():
        return False
    rows = {row["param_hash"]: row for row in study_db.read_rows(db)
            if row.get("status") in ("done", "failed")}
    return all(digest in rows for digest in hashes)


def seed_calibration(source_work, dest_work):
    """Copy the pilot store(s) of the job's work folder (consistent
    snapshots) with each variant's job.json/result.json/mesh_meta.json into a
    task's work folder, so the task's memory guard has the same measured
    basis as the single-mode optimize (no raw solver files)."""
    copied = []
    for db in sorted(Path(source_work).glob("pilot-*/study.db")):
        relative = db.parent.relative_to(source_work)
        target = Path(dest_work) / relative
        target.mkdir(parents=True, exist_ok=True)
        (target / "study.db").write_bytes(offload._store_snapshot(db))
        for variant in sorted((db.parent / "variants").glob("*")):
            for name in offload.SEED_VARIANT_NAMES:
                path = variant / name
                if path.is_file():
                    out = target / "variants" / variant.name / name
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(path), str(out))
        copied.append(relative.as_posix())
    return copied


__all__ = ["SlurmError", "MODES", "parse_time", "format_time", "request_time_s",
           "request_mem_mb", "guard_budget_bytes", "array_spec", "parse_array_spec",
           "slurm_plan", "render", "sbatch_header", "slurm_files",
           "build_slurm_package", "default_resources", "calibration_for",
           "task_final", "task_partial", "task_check", "sample_state", "scan_tasks", "merge_tasks",
           "doe_store_complete", "seed_calibration", "slurm_env", "write_json_atomic",
           "TEMPLATE_DIR", "SLURM_DIR", "PREFIX"]
