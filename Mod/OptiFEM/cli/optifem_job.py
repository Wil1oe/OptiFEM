#!/usr/bin/env python3
"""optifem-job: the offload runner's entry point (F-04, T-239).

Runs a job package (core/offload.py) inside the runner image:

    optifem-job run <package.zip> --workdir /data/<name> [--full]
    optifem-job resume --workdir /data/<name> [--full]
    optifem-job status --workdir /data/<name> [--json]
    optifem-job stop --workdir /data/<name>
    optifem-job pack --workdir /data/<name> [--full]     (re-write the result zip)
    optifem-job plan [<package.zip>] [--workdir /data/<name>] [--json]  (no solve)

T-254 (Slurm package, core/offload_slurm.py): <package> may also be the
unzipped package folder (bound read-only at /job), and three subcommands run
the DOE as a job array:

    optifem-job array-prepare <package> --workdir /data/<name>   (pilot job)
    optifem-job array-task --index I --workdir /data/<name>     (array task I)
    optifem-job gather --workdir /data/<name>                    (gather job)

They come with the PACKAGE: the image's /usr/local/bin/optifem-job runs
$OPTIFEM_JOB_PY, which the Slurm scripts point at the package's own
cli/optifem_job.py, so the runner image is not rebuilt for them.

run verifies the package (zip integrity, addon sha manifest, study copies),
checks free disk under the workdir, unpacks it to <workdir>/package and runs
the stage plan through the package's own run_study.py (cli/optifem-run, i.e.
FreeCADCmd) in <workdir>/work, one stage at a time, with the memory guard on:
MemAvailable minus the reserve, capped by the container's cgroup memory
limit; --allow-memory-overcommit is never passed. SIGTERM (docker stop) and
'stop' (a request file, so it works from another container) end the running
stage like the Run tab's Stop: solver processes ended, rows left resumable, a
stop record written. The result zip optifem-results-<token>.zip is written for
completed, stopped and failed jobs alike, and states the outcome.

The hidden '_stage' subcommand runs inside FreeCADCmd: it caps the guard's
meminfo by the cgroup limit, then runs run_study.py with the given argv.
"""

import argparse
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADDON = HERE.parent
MOD = ADDON.parent
for _path in (str(MOD),):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from OptiFEM.core import hardware, offload, offload_slurm  # noqa: E402

STATE_FILE = "state.json"
STOP_REQUEST = "stop.request"
LOG_FILE = "run.log"
HEARTBEAT_S = 5.0
HEARTBEAT_STALE_S = 60.0
STOP_WAIT_S = 30.0
# Disk projection: unpacked package + this much per planned solve + margin.
PER_SOLVE_BYTES = 64 * 1024 ** 2
DISK_MARGIN_BYTES = 2 * 1024 ** 3
GUI_STAGE = {"pilot": "pilot", "optimize": "optimize", "converge": "convergence"}
CHAIN_STAGES = ["pilot", "optimize", "export", "report"]
EXIT_CODES = {"completed": 0, "failed": 1, "refused": 2, "stopped": 3, "incomplete": 4}
# T-254: files of a job folder that a Slurm package's scripts write before the
# first job runs (submit.sh: slurm/ with submit.log and the job output).
WORKDIR_ALLOWED = ("slurm",)
COMPLETED_MARK = "completed"
ARRAY_READY = "array-ready"


# ----------------------------------------------------------------- paths
def paths(workdir):
    root = Path(workdir).resolve()
    return {"root": root, "package": root / offload.PACKAGE_DIR,
            "work": root / offload.WORK_DIR, "meta": root / offload.META_DIR}


def log(meta, text):
    line = "optifem-job: %s %s" % (offload.utc_now(), text)
    print(line, flush=True)
    try:
        meta.mkdir(parents=True, exist_ok=True)
        with open(str(meta / LOG_FILE), "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def read_state(meta):
    try:
        return json.loads((Path(meta) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_state(meta, state):
    state["heartbeat_epoch"] = time.time()
    state["heartbeat_utc"] = offload.utc_now()
    path = Path(meta) / STATE_FILE
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(temp), str(path))
    return state


# ----------------------------------------------------------------- remote info
def remote_info(root):
    from OptiFEM.core import mesh_advisor
    info = hardware.cap_meminfo(mesh_advisor.meminfo())
    cgroup = hardware.cgroup_memory()
    try:
        affinity = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        affinity = os.cpu_count()
    usage = shutil.disk_usage(str(root))
    return {"cores": hardware.usable_cores(), "cpu_affinity": affinity,
            "cpu_quota": hardware.cgroup_cpu_limit(),
            "ram_total_bytes": (info or {}).get("total"),
            "mem_available_bytes": (info or {}).get("available"),
            "cgroup_limit_bytes": (cgroup or {}).get("limit"),
            "container": hardware.in_container(),
            "disk_free_bytes": usage.free, "uid": os.getuid()}


def cgroup_peak():
    for path in ("/sys/fs/cgroup/memory.peak",
                 "/sys/fs/cgroup/memory/memory.max_usage_in_bytes"):
        try:
            return int(Path(path).read_text().strip())
        except (OSError, ValueError):
            continue
    return None


def image_info():
    info = {"tag": os.environ.get("OPTIFEM_RUNNER_IMAGE") or None,
            "addon_tree_sha256": os.environ.get("OPTIFEM_IMAGE_ADDON_SHA") or None}
    versions = os.environ.get("OPTIFEM_VERSIONS_FILE")
    if versions:
        try:
            info["versions"] = json.loads(Path(versions).read_text())
        except (OSError, ValueError):
            pass
    return info


def planned_solves(job):
    total = 0
    for item in job.get("stages") or []:
        args = item.get("args") or []
        if item["stage"] == "pilot":
            total += 1
        elif item["stage"] == "optimize":
            samples = int(args[args.index("--optimize-samples") + 1]) \
                if "--optimize-samples" in args else 24
            total += int(samples * 1.5) + 8
        else:
            total += 8
    return total


def disk_check(root, job, package_bytes, environ=None):
    """(ok, text): free space under the job folder against the projection."""
    environ = os.environ if environ is None else environ
    per_solve = int(float(environ.get("OPTIFEM_OFFLOAD_PER_SOLVE_MB") or 64) * 1024 ** 2)
    solves = planned_solves(job)
    required = int(package_bytes) * 4 + solves * per_solve + DISK_MARGIN_BYTES
    probe = Path(root)
    while not probe.exists():
        probe = probe.parent
    free = shutil.disk_usage(str(probe)).free
    text = ("free disk %s under %s; needs ~%s (%d planned solves x %s + package + "
            "%s margin)" % (offload.human_bytes(free), probe,
                            offload.human_bytes(required), solves,
                            offload.human_bytes(per_solve),
                            offload.human_bytes(DISK_MARGIN_BYTES)))
    return free >= required, text


# ----------------------------------------------------------------- stage child
def stage_main(argv):
    """Inside FreeCADCmd: cap the memory guard by the cgroup, run run_study."""
    from OptiFEM.core import mesh_advisor
    hardware.install_cgroup_guard(mesh_advisor)
    if "--allow-memory-overcommit" in argv:
        sys.stderr.write("optifem-job: --allow-memory-overcommit is never used in "
                         "an offload job\n")
        return 2
    script = ADDON / "cli" / "run_study.py"
    sys.argv = [str(script)] + list(argv)
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            return int(exc.code or 0)
        sys.stderr.write("%s\n" % exc.code)
        return 1
    return 0


def plan_inside(job, study_path):
    """resource_plan with the cgroup-capped meminfo and, when FreeCAD is
    importable, the largest design in the parameter ranges (CAD volumes of
    the corners; the model is recomputed, nothing is meshed or solved)."""
    import tempfile
    from OptiFEM.core import mesh_advisor, runner as core_runner
    from OptiFEM.core import study as study_mod
    hardware.install_cgroup_guard(mesh_advisor)
    volumes = None
    study = study_mod.load(study_path)
    try:
        import FreeCAD  # noqa: F401
        base = Path(study_path).parent / study["base_document"]
        holder = tempfile.mkdtemp(prefix="optifem-plan-volumes-")
        try:
            volumes = core_runner.design_volumes(
                study, base, [], bounds=True, cache_dir=holder,
                base_volume=mesh_advisor.study_volume(study), write=False)
        finally:
            shutil.rmtree(holder, ignore_errors=True)
    except Exception:
        volumes = None
    return offload.resource_plan(job, study_path, cores=hardware.usable_cores(),
                                 info=mesh_advisor.meminfo(), volumes=volumes)


def plan_payload(job, study_path):
    """plan_inside() run in FreeCADCmd (the image's launcher) for the design
    volumes; falls back to this process (no volumes) when that fails."""
    import tempfile
    launcher = ADDON / "cli" / "optifem-run"
    holder = Path(tempfile.mkdtemp(prefix="optifem-plan-"))
    try:
        job_file = holder / "job.json"
        out_file = holder / "plan.json"
        job_file.write_text(json.dumps(job), encoding="utf-8")
        if launcher.is_file() and os.environ.get("OPTIFEM_FREECAD"):
            subprocess.run(["/bin/bash", str(launcher), "optifem_job.py", "_plan",
                            str(job_file), str(study_path), str(out_file)],
                           cwd=str(ADDON), capture_output=True, text=True, timeout=600)
            if out_file.is_file():
                return json.loads(out_file.read_text(encoding="utf-8"))
        return plan_inside(job, study_path)
    finally:
        shutil.rmtree(str(holder), ignore_errors=True)


# ----------------------------------------------------------------- runner
class Runner:
    def __init__(self, workdir, full=False, launcher=None, stopper=None,
                 clock=time.time, poll_s=1.0):
        self.p = paths(workdir)
        self.full = bool(full)
        self.launcher = launcher or self._launch
        self.stopper = stopper or self._stop_stage
        self.clock = clock
        self.poll_s = float(poll_s)
        self.signalled = False

    # -- signals and stop requests
    def on_signal(self, signum, _frame):
        self.signalled = True

    def stop_requested(self):
        return self.signalled or (self.p["meta"] / STOP_REQUEST).is_file()

    # -- launching
    def study_path(self, job):
        return self.p["package"] / job["study_file"]

    def command(self, job, item, resume):
        """argv of one stage child (package addon's cli/optifem-run)."""
        workers, threads = offload.resolve_resources(job.get("resources"),
                                                     hardware.usable_cores())
        args = offload.resolve_args(item["args"], workers, threads)
        run_dir = (self.p["work"] / item["run_dir"]).resolve()
        launcher = self.p["package"] / "addon" / "Mod" / "OptiFEM" / "cli" / "optifem-run"
        argv = (["--study", str(self.study_path(job)), "--workdir", str(run_dir)]
                + args + (["--resume"] if resume else ["--force"]))
        return ["/bin/bash", str(launcher), "optifem_job.py", "_stage"] + argv, \
            run_dir, args

    def _launch(self, command, run_dir):
        run_dir.mkdir(parents=True, exist_ok=True)
        handle = open(str(run_dir / LOG_FILE), "ab")
        try:
            env = dict(os.environ, QT_QPA_PLATFORM=os.environ.get(
                "QT_QPA_PLATFORM", "offscreen"))
            return subprocess.Popen(command, cwd=str(self.p["package"] / "addon" /
                                                      "Mod" / "OptiFEM"),
                                    stdout=handle, stderr=subprocess.STDOUT,
                                    start_new_session=True, env=env)
        finally:
            handle.close()

    def _stop_stage(self, process):
        """The Run tab's Stop on the work folder (run_study._stop: stop flag,
        SIGTERM then SIGKILL to the campaign, its workers and solvers), then
        the stage child's own group."""
        outcome = None
        try:
            from OptiFEM.cli import run_study
            outcome = run_study._stop(self.p["work"])
        except Exception as exc:  # fall back to the child's group
            outcome = {"error": "%s: %s" % (type(exc).__name__, exc)}
        deadline = time.time() + STOP_WAIT_S
        while process.poll() is None and time.time() < deadline:
            time.sleep(0.2)
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            process.wait()
        return outcome

    # -- state
    def new_state(self, job, package_sha, package_bytes):
        study = self.study_path(job)
        entries = {item["role"]: item for item in job.get("study_files") or []}
        remote = remote_info(self.p["root"])
        remote["paths"] = {
            "job_dir": str(self.p["root"]), "work": str(self.p["work"]),
            "study_dir": str(study.parent), "study": str(study),
            "base_document": str(self.p["package"] / entries["base_document"]
                                 ["package_path"]) if "base_document" in entries else None,
            "materials": str(self.p["package"] / entries["materials"]["package_path"])
            if "materials" in entries else None}
        return {"schema": "optifem/offload-state/v1", "job": job,
                "package_sha256": package_sha, "package_bytes": package_bytes,
                "state": "running", "reason": None, "pid": os.getpid(),
                "started_utc": offload.utc_now(), "started_epoch": time.time(),
                "image": image_info(), "remote": remote, "attempts": 0,
                "stages": [{"stage": item["stage"], "run_dir": item["run_dir"],
                            "args": item["args"], "state": "pending"}
                           for item in job["stages"]]}

    def stop_record(self, state, index, args, command):
        """GUI-compatible stop record (work/campaign/stopped.json) so the Run
        tab's Resume continues the stopped stage after import."""
        job = state["job"]
        item = state["stages"][index]
        settings = dict(job.get("settings") or {})
        chain = bool(job.get("full_chain")) and item["stage"] in ("pilot", "optimize")
        gui = {"mode": "full" if chain else GUI_STAGE[item["stage"]],
               "samples": settings.get("samples"), "seed": settings.get("seed"),
               "selection": settings.get("selection"),
               "strategy": settings.get("strategy") or "detailed",
               "full_chain": chain,
               "timeout_min": int((settings.get("timeout_s") or 1800) // 60)}
        flag = "--optimize-workers" if "--optimize-workers" in args else "--workers"
        def value(name):
            text = args[args.index(name) + 1]
            return int(text) if str(text).isdigit() else text
        if flag in args:
            gui["workers"] = value(flag)
        if "--threads-per-worker" in args:
            gui["threads_per_worker"] = value("--threads-per-worker")
        stage = GUI_STAGE[item["stage"]]
        run_dir = (self.p["work"] / item["run_dir"]).resolve()
        record = {"stage": stage, "run_dir": str(run_dir), "workdir": str(self.p["work"]),
                  "args": [arg for arg in args if arg not in ("--force", "--resume")],
                  "command": command, "study": str(self.study_path(job)),
                  "chain_active": chain,
                  "chain_index": CHAIN_STAGES.index(stage) if chain else None,
                  "chain_stages": list(CHAIN_STAGES),
                  "chain_results": [[GUI_STAGE[prev["stage"]], "completed", 0, "ok"]
                                    for prev in state["stages"][:index]
                                    if prev.get("state") == "done"] if chain else [],
                  "settings": gui, "run_token": job["token"],
                  "started_epoch": state.get("started_epoch"),
                  "stage_started": item.get("started_epoch"), "pid": None,
                  "stopped_epoch": time.time(),
                  "source": "offload container (optifem-job, job %s)" % job["id"]}
        path = self.p["work"] / "campaign" / "stopped.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(record, indent=2, sort_keys=True) + "\n"
        path.write_text(text, encoding="utf-8")
        (self.p["meta"] / "stopped.json").write_text(text, encoding="utf-8")
        return record

    def stage_verdict(self, item, code, run_dir):
        """(state, reason) of a finished stage child."""
        exit_record = None
        try:
            exit_record = json.loads((run_dir / "campaign" / "exit.json").read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            exit_record = None
        if code == 0 and item["stage"] == "pilot":
            try:
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                summary = {}
            if int(summary.get("completed") or 0) < 1:
                return "failed", "pilot sample did not pass (%s failed)" % \
                    summary.get("failed", "?")
            return "done", None
        if code == 0:
            return "done", None
        if exit_record:
            state = exit_record.get("state") or "failed"
            if state not in ("refused", "stopped"):
                state = "failed"
            return state, exit_record.get("reason") or exit_record.get("error")
        return "failed", "%s exited with code %s" % (item["stage"], code)

    # -- the plan
    def run_plan(self, state, resume=False, stop_before=None):
        """stop_before (T-254 array-prepare): end before that stage (the DOE
        array runs it), state 'array', no result zip."""
        meta = self.p["meta"]
        job = state["job"]
        study = None
        try:
            study = json.loads(self.study_path(job).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            study = None
        state["state"] = "running"
        state["reason"] = None
        state["pid"] = os.getpid()
        state["attempts"] = int(state.get("attempts") or 0) + 1
        save_state(meta, state)
        started = time.time()
        final = "completed"
        for index, item in enumerate(state["stages"]):
            if item.get("state") == "done":
                continue
            if stop_before and item["stage"] == stop_before:
                final = "array"
                break
            if self.stop_requested():
                final, state["reason"] = "stopped", "stopped before %s" % item["stage"]
                break
            again = resume and item.get("state") not in (None, "pending")
            command, run_dir, args = self.command(job, item, again)
            item.update(state="running", started_utc=offload.utc_now(),
                        started_epoch=time.time(), resumed=again,
                        resolved_args=args, exit_code=None, reason=None)
            save_state(meta, state)
            log(meta, "stage %d/%d %s%s: %s" % (index + 1, len(state["stages"]),
                                               item["stage"], " (resume)" if again else "",
                                               " ".join(args)))
            process = self.launcher(command, run_dir)
            item["pid"] = getattr(process, "pid", None)
            last = time.time()
            stopped = False
            while process.poll() is None:
                if self.stop_requested() and not stopped:
                    log(meta, "stop requested: ending stage %s" % item["stage"])
                    state["state"] = "stopping"
                    save_state(meta, state)
                    outcome = self.stopper(process)
                    log(meta, "stop: %s" % json.dumps(outcome, sort_keys=True))
                    stopped = True
                    break
                time.sleep(self.poll_s)
                if time.time() - last >= HEARTBEAT_S:
                    save_state(meta, state)
                    last = time.time()
            code = process.wait() if hasattr(process, "wait") else process.poll()
            item["finished_utc"] = offload.utc_now()
            item["wall_s"] = round(time.time() - item["started_epoch"], 1)
            item["exit_code"] = code
            if stopped or self.stop_requested():
                item["state"], item["reason"] = "stopped", "stopped by user (offload)"
                self.stop_record(state, index, args, command)
                final, state["reason"] = "stopped", "stopped during %s" % item["stage"]
                log(meta, "stage %s stopped; rows stay resumable" % item["stage"])
                break
            verdict, reason = self.stage_verdict(item, code, run_dir)
            item["state"], item["reason"] = verdict, reason
            log(meta, "stage %s %s%s (exit %s, %.0f s)"
                % (item["stage"], verdict, (": %s" % reason) if reason else "", code,
                   item["wall_s"]))
            save_state(meta, state)
            if verdict != "done":
                final = "refused" if verdict == "refused" else (
                    "stopped" if verdict == "stopped" else "failed")
                state["reason"] = "%s %s: %s" % (item["stage"], verdict, reason)
                break
        state["state"] = final
        state["finished_utc"] = offload.utc_now()
        state["wall_s"] = round(time.time() - started, 1)
        state["remote"]["cgroup_peak_bytes"] = cgroup_peak()
        save_state(meta, state)
        try:
            (meta / STOP_REQUEST).unlink()
        except OSError:
            pass
        if final == "array":
            (meta / ARRAY_READY).write_text(offload.utc_now() + "\n", encoding="utf-8")
            log(meta, "ready for the DOE array (%s)" % ", ".join(
                "%s %s" % (item["stage"], item.get("state")) for item in state["stages"]))
            return 0
        return self.pack(state, study)

    def pack(self, state, study=None):
        meta = self.p["meta"]
        if study is None:
            try:
                study = json.loads(self.study_path(state["job"]).read_text(
                    encoding="utf-8"))
            except (OSError, ValueError):
                study = None
        previous = self.p["root"] / ("%s%s.zip" % (offload.RESULT_PREFIX,
                                                   state["job"]["token"]))
        if previous.is_file():
            older = self.p["root"] / "previous"
            older.mkdir(exist_ok=True)
            os.replace(str(previous), str(older / ("%s.attempt%d.zip" % (
                previous.stem, int(state.get("attempts") or 1) - 1 or 0))))
        result = offload.write_results(self.p["root"], state, full=self.full,
                                       study=study)
        state["result_zip"] = {"path": result["path"], "bytes": result["bytes"],
                               "sha256": result["sha256"]}
        save_state(meta, state)
        if state["state"] == "completed":
            (meta / COMPLETED_MARK).write_text(result["sha256"] + "\n", encoding="utf-8")
        log(meta, "result zip %s (%s, sha256 %s, status %s)"
            % (result["path"], offload.human_bytes(result["bytes"]),
               result["sha256"], state["state"]))
        return EXIT_CODES.get(state["state"], 1)


# ----------------------------------------------------------------- commands
def _heartbeat_age(state):
    return time.time() - float((state or {}).get("heartbeat_epoch") or 0)


def slurm_record(role=None):
    """This job's Slurm facts (T-254) with the time, or None outside Slurm."""
    found = offload_slurm.slurm_env()
    if not found:
        return None
    if role:
        found["role"] = role
    found["utc"] = offload.utc_now()
    return found


def note_slurm(state, role=None):
    """Record the runner ('slurm (<mode>)') and this job in state['slurm']."""
    record = slurm_record(role)
    if record is None:
        return state
    mode = os.environ.get("OPTIFEM_SLURM_MODE") or \
        ((state.get("job") or {}).get("slurm") or {}).get("mode") or "single"
    state["runner"] = "slurm (%s)" % mode
    slurm = state.setdefault("slurm", {"mode": mode, "jobs": []})
    slurm.setdefault("jobs", []).append(record)
    nodes = sorted(set(item.get("node") for item in slurm["jobs"] if item.get("node"))
                   | set((task.get("slurm") or {}).get("node")
                         for task in slurm.get("tasks") or []
                         if (task.get("slurm") or {}).get("node")))
    slurm["nodes"] = nodes
    return state


def _start(args, stop_before=None):
    """run / array-prepare: check, unpack (zip or unzipped folder) and start."""
    p = paths(args.workdir)
    package = Path(args.package)
    if (p["meta"] / STATE_FILE).is_file():
        state = read_state(p["meta"])
        print("optifem-job: %s already holds job %s (state %s); use 'resume'"
              % (p["root"], ((state or {}).get("job") or {}).get("id"),
                 (state or {}).get("state")), file=sys.stderr)
        return 2
    if p["root"].exists() and any(item.name not in WORKDIR_ALLOWED
                                  for item in p["root"].iterdir()):
        print("optifem-job: workdir %s is not empty; use a new folder" % p["root"],
              file=sys.stderr)
        return 2
    try:
        if package.is_dir():
            job, _names = offload.read_package_dir(package)
            package_sha, package_bytes = offload.package_dir_digest(package)
        else:
            job, _names = offload.read_package(package)
            package_sha, package_bytes = None, package.stat().st_size
    except offload.OffloadError as exc:
        print("optifem-job: refused: %s" % exc, file=sys.stderr)
        return 2
    ok, text = disk_check(p["root"], job, package_bytes)
    if not ok:
        print("optifem-job: refused: %s; put --workdir on a larger drive"
              % text, file=sys.stderr)
        return 2
    p["root"].mkdir(parents=True, exist_ok=True)
    log(p["meta"], "disk: %s" % text)
    try:
        if package.is_dir():
            job = offload.unpack_package_dir(package, p["package"])
        else:
            job = offload.unpack_package(package, p["package"])
    except offload.OffloadError as exc:
        log(p["meta"], "refused: package check failed: %s" % exc)
        shutil.rmtree(str(p["package"]), ignore_errors=True)
        return 2
    shutil.copyfile(str(p["package"] / "job.json"), str(p["meta"] / "job.json"))
    runner = Runner(args.workdir, full=args.full)
    state = runner.new_state(job, package_sha or offload.sha256_file(package),
                             package_bytes)
    state["package_name"] = package.name
    note_slurm(state, "stage" if stop_before is None else "pilot")
    if stop_before:
        state["array"] = array_info(job)
    log(p["meta"], "job %s: %s; addon %s (tree %s); remote %d cores, cgroup limit %s"
        % (job["id"], offload.plan_text(job), job["addon"]["version"],
           job["addon"]["tree_sha256"][:12], state["remote"]["cores"],
           offload.human_bytes(state["remote"]["cgroup_limit_bytes"])
           if state["remote"]["cgroup_limit_bytes"] else "none"))
    image_sha = state["image"].get("addon_tree_sha256")
    if os.environ.get("OPTIFEM_JOB_PY"):
        log(p["meta"], "entry point: the package's own optifem_job.py "
            "(OPTIFEM_JOB_PY=%s); the stages run the package's addon %s"
            % (os.environ["OPTIFEM_JOB_PY"], job["addon"]["tree_sha256"][:12]))
    elif image_sha and image_sha != job["addon"]["tree_sha256"]:
        log(p["meta"], "note: the image entry point is addon tree %s; the stages run "
            "the package's addon %s" % (image_sha[:12], job["addon"]["tree_sha256"][:12]))
    try:
        from OptiFEM.core import mesh_advisor
        hardware.install_cgroup_guard(mesh_advisor)
        planned = plan_payload(job, runner.study_path(job))
        state["resource_plan"] = planned
        for item in planned["stages"]:
            log(p["meta"], "plan %s: %s" % (item["phase"], item["line"]))
    except Exception as exc:  # the stages plan again; never block on this
        log(p["meta"], "plan: not evaluated (%s: %s)" % (type(exc).__name__, exc))
    signal.signal(signal.SIGTERM, runner.on_signal)
    signal.signal(signal.SIGINT, runner.on_signal)
    return runner.run_plan(state, stop_before=stop_before)


def cmd_run(args):
    return _start(args)


def cmd_resume(args):
    p = paths(args.workdir)
    state = read_state(p["meta"])
    if not state:
        print("optifem-job: no job in %s (state.json missing)" % p["root"], file=sys.stderr)
        return 2
    if state.get("state") in ("running", "stopping") and \
            _heartbeat_age(state) < HEARTBEAT_STALE_S:
        print("optifem-job: the job looks active (heartbeat %.0f s ago); stop it first"
              % _heartbeat_age(state), file=sys.stderr)
        return 2
    if state.get("state") == "completed":
        print("optifem-job: job %s is already complete; result zip %s"
              % (state["job"]["id"], (state.get("result_zip") or {}).get("path")))
        return 0
    if "array" in state:
        print("optifem-job: job %s runs as a Slurm array; use slurm/submit.sh --resume "
              "(gather finishes it)" % state["job"]["id"], file=sys.stderr)
        return 2
    ok, text = disk_check(p["root"], state["job"], state.get("package_bytes") or 0)
    if not ok:
        print("optifem-job: refused: %s" % text, file=sys.stderr)
        return 2
    runner = Runner(args.workdir, full=args.full)
    try:
        (p["meta"] / STOP_REQUEST).unlink()
    except OSError:
        pass
    state["remote"] = dict(remote_info(p["root"]), paths=state["remote"]["paths"])
    note_slurm(state, "stage")
    log(p["meta"], "resume job %s from state %s" % (state["job"]["id"], state["state"]))
    signal.signal(signal.SIGTERM, runner.on_signal)
    signal.signal(signal.SIGINT, runner.on_signal)
    return runner.run_plan(state, resume=True)


# ----------------------------------------------------------------- Slurm array (T-254)
def array_info(job):
    """{samples, seed, stage}: the DOE the array tasks split (one row each)."""
    item = next((entry for entry in job["stages"] if entry["stage"] == "optimize"), None)
    if item is None:
        raise offload.OffloadError("array mode needs the optimize stage")
    args = item["args"]
    return {"samples": int(offload._arg(args, "--optimize-samples", int) or 96),
            "seed": int(offload._arg(args, "--optimize-seed", int) or 0),
            "stage": "optimize"}


def cmd_array_prepare(args):
    """Pilot job: unpack and run the stages before optimize (pilot); a second
    run (submit.sh --resume) continues an unfinished pilot or does nothing."""
    p = paths(args.workdir)
    state = read_state(p["meta"])
    if state is None:
        return _start(args, stop_before="optimize")
    if "array" not in state:
        print("optifem-job: %s holds a single-mode job; use 'resume'" % p["root"],
              file=sys.stderr)
        return 2
    if (p["meta"] / ARRAY_READY).is_file():
        log(p["meta"], "array-prepare: already done (pilot finished)")
        return 0
    if state.get("state") in ("running", "stopping") and \
            _heartbeat_age(state) < HEARTBEAT_STALE_S:
        print("optifem-job: the job looks active; not started twice", file=sys.stderr)
        return 2
    runner = Runner(args.workdir, full=args.full)
    note_slurm(state, "pilot")
    log(p["meta"], "array-prepare: continue job %s from state %s"
        % (state["job"]["id"], state.get("state")))
    signal.signal(signal.SIGTERM, runner.on_signal)
    signal.signal(signal.SIGINT, runner.on_signal)
    return runner.run_plan(state, resume=True, stop_before="optimize")


def _task_say(meta, index, text):
    log(meta, "array task %d: %s" % (index, text))


def cmd_array_task(args):
    """Array task I: DOE row I into tasks/I.partial, renamed to tasks/I when
    the sample is complete; SIGTERM (scancel, --time) stops it like Stop."""
    p = paths(args.workdir)
    index = int(args.index)
    state = read_state(p["meta"])
    if not state or "array" not in state:
        print("optifem-job: refused: no array job in %s (the pilot job prepares it)"
              % p["root"], file=sys.stderr)
        return 2
    if not (p["meta"] / ARRAY_READY).is_file():
        print("optifem-job: refused: the pilot job has not finished in %s"
              % p["root"], file=sys.stderr)
        return 2
    samples = int(state["array"]["samples"])
    if not 0 <= index < samples:
        print("optifem-job: refused: index %d outside 0..%d" % (index, samples - 1),
              file=sys.stderr)
        return 2
    final = offload_slurm.task_final(p["root"], index)
    partial = offload_slurm.task_partial(p["root"], index)
    if final.is_dir():
        _task_say(p["meta"], index, "already complete (%s)" % final)
        return 0
    final.parent.mkdir(parents=True, exist_ok=True)
    attempt = 1 + len(list(final.parent.glob("%d.attempt-*" % index))) + \
        len(list(final.parent.glob("%d.rejected-*" % index)))
    if partial.exists():
        aside = offload_slurm.next_aside(final, "attempt")
        os.rename(str(partial), str(aside))
        _task_say(p["meta"], index, "earlier attempt kept as %s" % aside.name)
    work = partial / "work"
    work.mkdir(parents=True)
    seeded = offload_slurm.seed_calibration(p["work"], work)
    job = state["job"]
    item = next(entry for entry in job["stages"] if entry["stage"] == "optimize")
    _workers, threads = offload.resolve_resources(job.get("resources"),
                                                  hardware.usable_cores())
    stage_args = offload.resolve_args(item["args"], 1, threads)
    if "--optimize-workers" in stage_args:          # one DOE row: one run
        stage_args[stage_args.index("--optimize-workers") + 1] = "1"
    launcher = p["package"] / "addon" / "Mod" / "OptiFEM" / "cli" / "optifem-run"
    study = p["package"] / job["study_file"]
    command = (["/bin/bash", str(launcher), "optifem_job.py", "_stage", "--study",
                str(study), "--workdir", str(work)] + stage_args
               + ["--doe-index", str(index), "--force"])
    cgroup = hardware.cgroup_memory() or {}
    record = {"schema": offload_slurm.TASK_SCHEMA, "index": index, "attempt": attempt,
              "state": "running", "started_utc": offload.utc_now(),
              "started_epoch": time.time(), "slurm": slurm_record("task") or {},
              "args": stage_args + ["--doe-index", str(index)],
              "cgroup_limit_bytes": cgroup.get("limit"),
              "cores": hardware.usable_cores(), "calibration_seed": seeded}
    offload_slurm.write_json_atomic(partial / offload_slurm.TASK_FILE, record)
    _task_say(p["meta"], index, "start (attempt %d, job %s, node %s, cgroup limit %s)"
              % (attempt, record["slurm"].get("job_id"), record["slurm"].get("node"),
                 offload.human_bytes(cgroup["limit"]) if cgroup.get("limit") else "none"))
    runner = Runner(args.workdir)
    runner.p["work"] = work
    signal.signal(signal.SIGTERM, runner.on_signal)
    signal.signal(signal.SIGINT, runner.on_signal)
    process = runner._launch(command, work)
    stopped = False
    while process.poll() is None:
        if runner.signalled and not stopped:
            _task_say(p["meta"], index, "SIGTERM: stopping the sample")
            runner._stop_stage(process)
            stopped = True
            break
        time.sleep(runner.poll_s)
    code = process.wait()
    doe = offload_slurm.read_json(work / "doe-task.json") or {}
    digest = (doe.get("hashes") or [None])[0]
    record.update(finished_utc=offload.utc_now(), exit_code=code,
                  wall_s=round(time.time() - record["started_epoch"], 1),
                  param_hash=digest, values=(doe.get("values") or [None])[0])
    if stopped or runner.signalled:
        record.update(state="stopped",
                      reason="SIGTERM (scancel, or the job's --time limit); "
                             "rows stay resumable")
        offload_slurm.write_json_atomic(partial / offload_slurm.TASK_FILE, record)
        _task_say(p["meta"], index, "stopped after %.0f s; re-run with submit.sh --resume"
                  % record["wall_s"])
        return EXIT_CODES["stopped"]
    status, why = offload_slurm.sample_state(work, digest)
    if status is not None:
        record.update(state="done" if status == "done" else "failed-sample",
                      reason=None if status == "done" else "the solver failed on this "
                      "sample (kept as a failed row, as in a local run)")
        offload_slurm.write_json_atomic(partial / offload_slurm.TASK_FILE, record)
        os.rename(str(partial), str(final))
        _task_say(p["meta"], index, "sample %s %s in %.0f s -> %s"
                  % (str(digest)[:12], status, record["wall_s"], final))
        return 0
    exit_record = offload_slurm.read_json(work / "campaign" / "exit.json") or {}
    reason = exit_record.get("reason") or exit_record.get("error") or why
    if exit_record.get("state") == "refused":
        mem = record["slurm"].get("mem_mb")
        record.update(state="refused", reason=reason)
        offload_slurm.write_json_atomic(partial / offload_slurm.TASK_FILE, record)
        line = ("optifem-job: array task %d refused by the memory guard: %s "
                "(the job's --mem%s is the cgroup limit the guard reads; raise "
                "--mem in slurm/doe_array.sbatch)"
                % (index, reason, "=%sM" % mem if mem else ""))
        print(line, file=sys.stderr, flush=True)
        log(p["meta"], line[len("optifem-job: "):])
        return EXIT_CODES["refused"]
    record.update(state="failed", reason=reason or "exit %s" % code)
    offload_slurm.write_json_atomic(partial / offload_slurm.TASK_FILE, record)
    _task_say(p["meta"], index, "failed: %s" % record["reason"])
    return EXIT_CODES["failed"]


def _task_summaries(root, samples):
    rows = []
    base = offload_slurm.tasks_root(root)
    for index in range(int(samples)):
        final = offload_slurm.task_final(root, index)
        record = offload_slurm.read_json(final / offload_slurm.TASK_FILE) or \
            offload_slurm.read_json(offload_slurm.task_partial(root, index)
                                    / offload_slurm.TASK_FILE) or {}
        earlier = len(list(base.glob("%d.attempt-*" % index))) + \
            len(list(base.glob("%d.rejected-*" % index))) if base.is_dir() else 0
        rows.append({"index": index, "state": record.get("state") or "missing",
                     "complete": final.is_dir(), "wall_s": record.get("wall_s"),
                     "param_hash": record.get("param_hash"),
                     "attempts": earlier + (1 if record else 0),
                     "slurm": {key: (record.get("slurm") or {}).get(key) for key in
                               ("job_id", "array_job_id", "array_task_id", "node")}})
    return rows


def cmd_gather(args):
    """Gather job: complete results only; missing indices are reported
    (exit 4: run submit.sh --resume); else merge, run the rest of the
    chain and write the result zip."""
    p = paths(args.workdir)
    state = read_state(p["meta"])
    if not state or "array" not in state:
        print("optifem-job: refused: no array job in %s" % p["root"], file=sys.stderr)
        return 2
    if state.get("state") == "completed":
        print("optifem-job: job %s is already complete; result zip %s"
              % (state["job"]["id"], (state.get("result_zip") or {}).get("path")))
        return 0
    if state.get("state") in ("running", "stopping") and \
            _heartbeat_age(state) < HEARTBEAT_STALE_S:
        print("optifem-job: the job looks active; not gathered twice", file=sys.stderr)
        return 2
    if not (p["meta"] / ARRAY_READY).is_file():
        state["state"], state["reason"] = "incomplete", "the pilot job did not finish"
        save_state(p["meta"], state)
        log(p["meta"], "gather: the pilot job did not finish; run slurm/submit.sh --resume")
        return EXIT_CODES["incomplete"]
    note_slurm(state, "gather")
    samples = int(state["array"]["samples"])
    slurm = state.setdefault("slurm", {})
    if state["array"].get("merged") and (p["work"] / "doe").is_dir():
        log(p["meta"], "gather: DOE already merged (%s); continuing the chain"
            % state["array"]["merged"].get("rows"))
    else:
        scan = offload_slurm.scan_tasks(p["root"], samples)
        slurm["tasks"] = _task_summaries(p["root"], samples)
        slurm["nodes"] = sorted(set(slurm.get("nodes") or []) | set(
            item["slurm"]["node"] for item in slurm["tasks"] if item["slurm"].get("node")))
        report = {"utc": offload.utc_now(), "samples": samples,
                  "complete": scan["complete"], "missing": scan["missing"],
                  "reasons": {str(key): value for key, value in scan["reasons"].items()}}
        offload_slurm.write_json_atomic(p["meta"] / offload_slurm.GATHER_FILE, report)
        if scan["missing"]:
            missing = ",".join(str(item) for item in scan["missing"])
            state["state"] = "incomplete"
            state["reason"] = "DOE samples missing: %s" % missing
            state["array"]["missing"] = scan["missing"]
            save_state(p["meta"], state)
            log(p["meta"], "gather: %d of %d DOE samples complete; missing indices %s"
                % (len(scan["complete"]), samples, missing))
            for index in scan["missing"]:
                log(p["meta"], "gather: index %d: %s" % (index, scan["reasons"][index]))
            log(p["meta"], "gather: run 'bash slurm/submit.sh --resume' to re-run only "
                "indices %s (then a new gather)" % missing)
            return EXIT_CODES["incomplete"]
        merged = offload_slurm.merge_tasks(p["root"], scan["complete"], p["work"])
        state["array"]["merged"] = merged
        state["array"]["missing"] = []
        log(p["meta"], "gather: merged %d DOE samples (%d done, %d failed) into %s"
            % (merged["rows"], merged["done"], merged["failed"], merged["path"]))
    for item in state["stages"]:
        if item["stage"] == "optimize" and item.get("state") in (None, "pending"):
            item["state"] = "merged"
    save_state(p["meta"], state)
    runner = Runner(args.workdir, full=args.full)
    signal.signal(signal.SIGTERM, runner.on_signal)
    signal.signal(signal.SIGINT, runner.on_signal)
    return runner.run_plan(state, resume=True)


def status_payload(workdir):
    p = paths(workdir)
    state = read_state(p["meta"])
    if not state:
        return {"state": "none", "workdir": str(p["root"])}
    payload = {"state": state.get("state"), "job": state["job"]["id"],
               "plan": offload.plan_text(state["job"]),
               "heartbeat_age_s": round(_heartbeat_age(state), 1),
               "reason": state.get("reason"),
               "result_zip": state.get("result_zip"),
               "stages": [{key: item.get(key) for key in
                           ("stage", "state", "exit_code", "wall_s", "reason")}
                          for item in state.get("stages") or []]}
    if payload["state"] in ("running", "stopping") and \
            payload["heartbeat_age_s"] > HEARTBEAT_STALE_S:
        payload["state"] = "stalled"
    current = next((item for item in state.get("stages") or []
                    if item.get("state") == "running"), None)
    if current is not None:
        from OptiFEM.core import runner as core_runner
        root = p["work"] / current["run_dir"]
        files = sorted(list(root.glob("campaign/progress.json"))
                       + list(root.glob("*/campaign/progress.json"))
                       + list(root.glob("*/*/campaign/progress.json")),
                       key=lambda path: path.stat().st_mtime)
        if files:
            view = core_runner.progress_view(core_runner.read_progress(files[-1]))
            payload["progress"] = {key: view.get(key) for key in
                                   ("stage", "phase", "done", "total", "failed",
                                    "running", "workers", "eta_s", "mesh")}
    return payload


def cmd_status(args):
    payload = status_payload(args.workdir)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if payload["state"] == "none":
        print("no job in %s" % payload["workdir"])
        return 1
    print("%s: %s (%s); heartbeat %.0f s ago" % (payload["job"], payload["state"],
                                                payload["plan"],
                                                payload["heartbeat_age_s"]))
    for item in payload["stages"]:
        print("  %-9s %-9s %s" % (item["stage"], item["state"],
                                  item.get("reason") or ""))
    progress = payload.get("progress")
    if progress:
        print("  progress: %s %s/%s done, %s failed, %s workers, eta %s"
              % (progress.get("phase"), progress.get("done"), progress.get("total"),
                 progress.get("failed"), progress.get("workers"),
                 "%.0f s" % progress["eta_s"] if progress.get("eta_s") is not None
                 else "n/a"))
    if payload.get("result_zip"):
        print("  result zip: %s" % payload["result_zip"]["path"])
    return 0


def cmd_stop(args):
    p = paths(args.workdir)
    state = read_state(p["meta"])
    if not state:
        print("optifem-job: no job in %s" % p["root"], file=sys.stderr)
        return 2
    (p["meta"] / STOP_REQUEST).write_text(json.dumps(
        {"epoch": time.time(), "pid": os.getpid()}) + "\n", encoding="utf-8")
    # The running stage also sees the guard's stop flag (no new samples).
    from OptiFEM.core import runner as core_runner
    for item in state.get("stages") or []:
        if item.get("state") == "running":
            core_runner.write_stop_flag(p["work"] / item["run_dir"],
                                        reason="stopped by user (offload)")
    print("stop requested for job %s; the runner ends the stage and writes the "
          "result zip" % state["job"]["id"])
    return 0


def cmd_plan(args):
    """Per-stage resource choice from the memory guard's numbers before any
    measurement (no solve): workers = min(cores - 2, floor(budget /
    per-run)), threads = floor((cores - 2) / workers). The real run re-plans
    each phase with the largest planned design and after the probe sample."""
    p = paths(args.workdir)
    job = None
    study_path = None
    holder = None
    try:
        if args.package:
            import tempfile
            holder = Path(tempfile.mkdtemp(prefix="optifem-plan-"))
            job = offload.unpack_package(args.package, holder / "package")
            study_path = holder / "package" / job["study_file"]
        else:
            state = read_state(p["meta"])
            if not state:
                print("optifem-job: no job in %s; pass the package" % p["root"],
                      file=sys.stderr)
                return 2
            job = state["job"]
            study_path = p["package"] / job["study_file"]
        payload = plan_payload(job, study_path)
    except offload.OffloadError as exc:
        print("optifem-job: refused: %s" % exc, file=sys.stderr)
        return 2
    finally:
        if holder is not None:
            shutil.rmtree(str(holder), ignore_errors=True)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print("plan for %s (%s): %d cores, %s available, %s after the reserve"
              % (job["id"], offload.plan_text(job), payload["cores"],
                 offload.human_bytes(payload["available_bytes"] or 0),
                 offload.human_bytes(payload["budget_bytes"] or 0)))
        for item in payload["stages"]:
            print("  %-16s %s" % (item["phase"], item["line"]))
        print("  (estimates before any measurement; each phase re-plans with its "
              "largest design, and again after the probe sample)")
    return 0 if not any(item.get("refuse") for item in payload["stages"]) else 2


def cmd_pack(args):
    p = paths(args.workdir)
    state = read_state(p["meta"])
    if not state:
        print("optifem-job: no job in %s" % p["root"], file=sys.stderr)
        return 2
    if state.get("state") in ("running", "stopping") and \
            _heartbeat_age(state) < HEARTBEAT_STALE_S:
        print("optifem-job: the job looks active; pack after it ends", file=sys.stderr)
        return 2
    if state.get("state") in ("running", "stopping"):
        state["state"] = "stopped"
        state["reason"] = "runner ended without a final record (killed?)"
    return Runner(args.workdir, full=args.full).pack(state)


def safe_streams(streams=None):
    """T-239: a print to a non-UTF-8 stdout/stderr (e.g. an ASCII locale in a
    container) must never crash a run: unencodable characters become '?'."""
    for stream in (streams if streams is not None else (sys.stdout, sys.stderr)):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv=None):
    safe_streams()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_plan"] and len(argv) == 4:
        payload = plan_inside(json.loads(Path(argv[1]).read_text(encoding="utf-8")),
                              argv[2])
        Path(argv[3]).write_text(json.dumps(payload), encoding="utf-8")
        return 0
    if argv[:1] == ["_stage"]:
        rest = argv[1:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        return stage_main(rest)
    parser = argparse.ArgumentParser(prog="optifem-job", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run a job package")
    run.add_argument("package")
    run.add_argument("--workdir", required=True)
    run.add_argument("--full", action="store_true",
                     help="put every file in the result zip (default: results only)")
    resume = sub.add_parser("resume", help="continue a stopped job")
    resume.add_argument("--workdir", required=True)
    resume.add_argument("--full", action="store_true")
    status = sub.add_parser("status", help="show the job state")
    status.add_argument("--workdir", required=True)
    status.add_argument("--json", action="store_true")
    stop = sub.add_parser("stop", help="ask the runner to stop")
    stop.add_argument("--workdir", required=True)
    plan = sub.add_parser("plan", help="print the per-stage workers/threads (no solve)")
    plan.add_argument("package", nargs="?", default=None)
    plan.add_argument("--workdir", default="/data/plan")
    plan.add_argument("--json", action="store_true")
    pack = sub.add_parser("pack", help="write the result zip again")
    pack.add_argument("--workdir", required=True)
    pack.add_argument("--full", action="store_true")
    prepare = sub.add_parser("array-prepare", help="Slurm array mode: unpack and run "
                             "the pilot (the pilot job)")
    prepare.add_argument("package")
    prepare.add_argument("--workdir", required=True)
    prepare.add_argument("--full", action="store_true")
    task = sub.add_parser("array-task", help="Slurm array mode: solve DOE row I")
    task.add_argument("--index", type=int, required=True)
    task.add_argument("--workdir", required=True)
    gather = sub.add_parser("gather", help="Slurm array mode: merge the array tasks, "
                            "finish the chain, write the result zip")
    gather.add_argument("--workdir", required=True)
    gather.add_argument("--full", action="store_true")
    args = parser.parse_args(argv)
    return {"run": cmd_run, "resume": cmd_resume, "status": cmd_status,
            "stop": cmd_stop, "pack": cmd_pack, "plan": cmd_plan,
            "array-prepare": cmd_array_prepare, "array-task": cmd_array_task,
            "gather": cmd_gather}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
