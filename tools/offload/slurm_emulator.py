#!/usr/bin/env python3
"""Minimal Slurm emulator for testing the OptiFEM Slurm package (T-254).

TEST ONLY: not shipped in the runner image, never a scheduler for real work.
It runs on ONE machine (the offload Docker host) and emulates what the
package's scripts use:

  sbatch   [--parsable] [-J/--job-name] [-c/--cpus-per-task] [--mem]
           [-t/--time] [-a/--array=SPEC%MAX] [-d/--dependency=afterok:ID
           |afterany:ID[:ID]] [--kill-on-invalid-dep=yes] [-o/--output]
           [--export=ALL,K=V] [-p] [-A] [-N] [-n] script
           (#SBATCH lines are parsed; command-line options win)
  scancel  ID | ID_TASK                SIGTERM, then SIGKILL after --kill-wait
  scontrol update JobId=ID[_TASK] TimeLimit=T
  squeue / sacct                       job and array-task states
  srun     [--mem] [--time] [-c] cmd   synchronous, in a --rm container of the
                                       runner image with --memory (a job's cgroup)

The scheduler (`serve`) starts a job when its dependency is met, the array's
%max allows it and the emulated node has CPUs and memory left; it sets
SLURM_JOB_ID, SLURM_ARRAY_JOB_ID, SLURM_ARRAY_TASK_ID, SLURM_CPUS_PER_TASK,
SLURM_MEM_PER_NODE, SLURM_JOB_NAME, SLURMD_NODENAME, ...; enforces --time
(SIGTERM, KillWait, SIGKILL + `docker kill <prefix><job id>`), and --mem is
enforced by the package's runtime shim with OPTIFEM_RUNTIME=docker (each job
runs in its own `docker run --memory <mem>`).

    slurm_emulator.py install-bin --state DIR --bin BINDIR
    slurm_emulator.py serve --state DIR --cpus 10 --mem-mb 24000 --kill-wait 30 \
        --docker-prefix optifem-t254- [--node NAME] [--image TAG]
"""

import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

TERMINAL = ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT")
SHORT = {"-J": "--job-name", "-c": "--cpus-per-task", "-t": "--time", "-a": "--array",
         "-d": "--dependency", "-o": "--output", "-p": "--partition", "-A": "--account",
         "-N": "--nodes", "-n": "--ntasks", "-e": "--error"}
FLAGS = ("--parsable",)


def now():
    return time.time()


def stamp(value=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value or now()))


# ------------------------------------------------------------------ parsing
def parse_time(text):
    value = str(text).strip()
    match = re.fullmatch(r"(?:(\d+)-)?(\d+)(?::(\d+))?(?::(\d+))?", value)
    if not match:
        raise SystemExit("sbatch: error: invalid time %r" % text)
    days, a, b, c = match.groups()
    nums = [int(x) for x in (a, b, c) if x is not None]
    if days is not None:
        h, m, s = (nums + [0, 0, 0])[:3]
        return int(days) * 86400 + h * 3600 + m * 60 + s
    if len(nums) == 1:
        return nums[0] * 60
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def parse_mem(text):
    match = re.fullmatch(r"(\d+)([KMGT]?)B?", str(text).strip().upper())
    if not match:
        raise SystemExit("sbatch: error: invalid --mem %r" % text)
    value, unit = int(match.group(1)), match.group(2) or "M"
    return {"K": max(1, value // 1024), "M": value, "G": value * 1024,
            "T": value * 1024 * 1024}[unit]


def parse_array(spec):
    text = str(spec)
    limit = None
    if "%" in text:
        text, limit = text.split("%", 1)
        limit = int(limit)
    out = []
    for part in text.split(","):
        step = 1
        if ":" in part:
            part, step = part.split(":", 1)
            step = int(step)
        if "-" in part:
            low, high = (int(x) for x in part.split("-", 1))
            out.extend(range(low, high + 1, step))
        elif part.strip():
            out.append(int(part))
    return sorted(set(out)), limit


def parse_options(argv):
    """{long option: value} and the remaining positional args."""
    opts, rest = {}, []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--":
            rest.extend(argv[index + 1:])
            break
        if not item.startswith("-") or rest:
            rest.extend(argv[index:])
            break
        name, value = item, None
        if item.startswith("--") and "=" in item:
            name, value = item.split("=", 1)
        name = SHORT.get(name, name)
        if name in FLAGS:
            opts[name] = True
        else:
            if value is None:
                index += 1
                value = argv[index]
            opts[name] = value
        index += 1
    return opts, rest


def script_options(text):
    argv = []
    for line in text.splitlines()[1:]:
        if line.startswith("#SBATCH"):
            argv.extend(shlex.split(line[len("#SBATCH"):]))
        elif line.strip() and not line.startswith("#"):
            break
    return parse_options(argv)[0]


# ------------------------------------------------------------------ state
class State:
    def __init__(self, root):
        self.root = Path(root).resolve()
        for sub in ("jobs", "scripts", "requests"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)

    def lock(self):
        handle = open(str(self.root / "lock"), "a+")
        fcntl.flock(handle, fcntl.LOCK_EX)
        return handle

    def next_id(self):
        path = self.root / "next_id"
        value = int(path.read_text()) if path.is_file() else 1001
        path.write_text(str(value + 1))
        return value

    def job_path(self, job_id):
        return self.root / "jobs" / ("%s.json" % job_id)

    def load(self, job_id):
        return json.loads(self.job_path(job_id).read_text())

    def save(self, job):
        path = self.job_path(job["id"])
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(job, indent=2, sort_keys=True))
        os.replace(str(temp), str(path))

    def jobs(self):
        out = []
        for path in sorted(self.root.glob("jobs/*.json"),
                           key=lambda p: int(p.stem)):
            try:
                out.append(json.loads(path.read_text()))
            except ValueError:
                continue
        return out

    def log(self, text):
        line = "%s %s" % (stamp(), text)
        with open(str(self.root / "emulator.log"), "a") as handle:
            handle.write(line + "\n")


def state_dir(args=None):
    value = getattr(args, "state", None) or os.environ.get("SLURM_EMU_DIR")
    if not value:
        raise SystemExit("slurm emulator: set SLURM_EMU_DIR or --state")
    return State(value)


# ------------------------------------------------------------------ clients
def cmd_sbatch(argv):
    store = state_dir()
    cli, rest = parse_options(argv)
    if not rest:
        raise SystemExit("sbatch: error: no batch script")
    script = Path(rest[0]).resolve()
    text = script.read_text()
    if not text.startswith("#!"):
        raise SystemExit("sbatch: error: This does not look like a batch script")
    opts = script_options(text)
    opts.update(cli)
    env = dict(os.environ)
    export = str(opts.get("--export", "ALL"))
    parts = export.split(",")
    if parts[0] == "NONE":
        env = {}
    for part in parts[1:] if parts[0] in ("ALL", "NONE") else parts:
        if "=" in part:
            key, value = part.split("=", 1)
            env[key] = value
    dependency = []
    if opts.get("--dependency"):
        for clause in str(opts["--dependency"]).split(","):
            kind, ids = clause.split(":", 1)
            for item in ids.split(":"):
                dependency.append([kind, item])
    indices, limit = (parse_array(opts["--array"]) if opts.get("--array")
                      else (None, None))
    with store.lock():
        job_id = store.next_id()
        copy = store.root / "scripts" / ("%d.sh" % job_id)
        copy.write_text(text)
        job = {"id": job_id, "name": opts.get("--job-name") or script.name,
               "script": str(copy), "script_path": str(script),
               "cpus": int(opts.get("--cpus-per-task") or 1),
               "mem_mb": parse_mem(opts.get("--mem") or "1000M"),
               "time_s": parse_time(opts.get("--time") or "60"),
               "dependency": dependency,
               "kill_on_invalid_dep": str(opts.get("--kill-on-invalid-dep", "no")).lower()
               in ("yes", "y", "1"),
               "output": opts.get("--output") or "slurm-%j.out",
               "partition": opts.get("--partition") or "emulated",
               "account": opts.get("--account") or "",
               "submit_dir": os.getcwd(), "env": env, "submitted": now(),
               "array": indices, "array_max": limit,
               "tasks": {str(i): {"state": "PENDING"} for i in indices}
               if indices is not None else None,
               "state": "PENDING"}
        store.save(job)
    store.log("sbatch %d %s %s" % (job_id, job["name"], " ".join(argv)))
    print(job_id if opts.get("--parsable") else "Submitted batch job %d" % job_id)
    return 0


def _request(kind, payload):
    store = state_dir()
    name = "%s-%d-%d.json" % (kind, int(now() * 1000), os.getpid())
    (store.root / "requests" / name).write_text(json.dumps(payload))
    store.log("%s %s" % (kind, json.dumps(payload)))


def cmd_scancel(argv):
    for target in argv:
        _request("cancel", {"target": target})
    return 0


def cmd_scontrol(argv):
    if not argv or argv[0] != "update":
        raise SystemExit("scontrol: only 'update JobId=.. TimeLimit=..' is emulated")
    fields = dict(item.split("=", 1) for item in argv[1:])
    fields = {key.lower(): value for key, value in fields.items()}
    _request("update", {"target": fields["jobid"],
                        "time_s": parse_time(fields["timelimit"])})
    return 0


def _units(job):
    """(label, job id of the unit, task index or None, unit dict)."""
    if job["tasks"] is None:
        yield str(job["id"]), job, None, job
        return
    for index in job["array"]:
        task = job["tasks"][str(index)]
        yield "%d_%d" % (job["id"], index), job, index, task


def cmd_squeue(argv):
    store = state_dir()
    print("%-12s %-28s %-10s %-9s %s" % ("JOBID", "NAME", "STATE", "TIME", "NODE"))
    for job in store.jobs():
        for label, _job, _index, unit in _units(job):
            if unit["state"] in TERMINAL:
                continue
            elapsed = now() - unit["start"] if unit.get("start") else 0
            print("%-12s %-28s %-10s %-9s %s" % (label, job["name"], unit["state"],
                                                 "%d:%02d" % divmod(int(elapsed), 60),
                                                 unit.get("node") or ""))
    return 0


def cmd_sacct(argv):
    store = state_dir()
    print("%-12s %-10s %-28s %-10s %-8s %-8s %s" % ("JOBID", "TASKJOBID", "NAME", "STATE",
                                                    "EXIT", "ELAPSED", "REASON"))
    for job in store.jobs():
        for label, _job, _index, unit in _units(job):
            elapsed = (unit.get("end") or now()) - unit["start"] if unit.get("start") else 0
            print("%-12s %-10s %-28s %-10s %-8s %-8s %s" % (
                label, unit.get("job_id") or "", job["name"], unit["state"],
                unit.get("exit", ""), "%d" % elapsed, unit.get("reason") or ""))
    return 0


def cmd_srun(argv):
    """Synchronous step in a --rm container (cgroup = --mem), cwd bound."""
    opts, rest = parse_options(argv)
    mem = parse_mem(opts.get("--mem") or "1G")
    store = state_dir()
    with store.lock():
        job_id = store.next_id()
    prefix = os.environ.get("SLURM_EMU_DOCKER_PREFIX", "optifem-slurm-")
    image = os.environ.get("SLURM_EMU_IMAGE", "optifem-runner:0.2.1")
    cwd = os.getcwd()
    env = {"SLURM_JOB_ID": str(job_id), "SLURM_MEM_PER_NODE": str(mem),
           "SLURM_CPUS_PER_TASK": str(opts.get("--cpus-per-task") or 1),
           "SLURMD_NODENAME": os.environ.get("SLURM_EMU_NODE", socket.gethostname())}
    command = ["docker", "run", "--rm", "--name", "%ssrun-%d" % (prefix, job_id),
               "--user", "%d:%d" % (os.getuid(), os.getgid()), "--network", "none",
               "--memory", "%dm" % mem, "--memory-swap", "%dm" % mem,
               "-v", "%s:%s" % (cwd, cwd), "-w", cwd]
    for key, value in env.items():
        command += ["-e", "%s=%s" % (key, value)]
    if rest and rest[0] in ("bash", "sh"):
        command += ["--entrypoint", "/bin/" + rest[0], image] + rest[1:]
    else:
        command += ["--entrypoint", rest[0], image] + rest[1:]
    store.log("srun %d --mem=%dM: %s" % (job_id, mem, " ".join(rest)))
    return subprocess.call(command)


# ------------------------------------------------------------------ scheduler
class Scheduler:
    def __init__(self, store, cpus, mem_mb, kill_wait, prefix, node, poll=0.5):
        self.store = store
        self.cpus, self.mem_mb = int(cpus), int(mem_mb)
        self.kill_wait = float(kill_wait)
        self.prefix = prefix
        self.node = node
        self.poll = poll
        self.procs = {}   # unit label -> Popen

    def used(self, jobs):
        cpus = mem = 0
        for job in jobs:
            for _label, _job, _index, unit in _units(job):
                if unit["state"] == "RUNNING":
                    cpus += job["cpus"]
                    mem += job["mem_mb"]
        return cpus, mem

    def dep_state(self, job, jobs):
        """'ok', 'wait' or 'never'."""
        by_id = {str(item["id"]): item for item in jobs}
        for kind, target in job["dependency"]:
            other = by_id.get(str(target))
            if other is None:
                return "never"
            states = [unit["state"] for _l, _j, _i, unit in _units(other)]
            if any(state not in TERMINAL for state in states):
                return "wait"
            if kind == "afterok" and any(state != "COMPLETED" for state in states):
                return "never"
            if kind not in ("afterok", "afterany"):
                return "never"
        return "ok"

    def handle_requests(self, jobs):
        by_id = {str(item["id"]): item for item in jobs}
        for path in sorted((self.store.root / "requests").glob("*.json")):
            try:
                request = json.loads(path.read_text())
            except ValueError:
                continue
            path.unlink()
            target = str(request["target"])
            job_id, _sep, task = target.partition("_")
            job = by_id.get(job_id)
            if job is None:
                self.store.log("request for unknown job %s ignored" % target)
                continue
            for label, _job, index, unit in _units(job):
                if task and str(index) != task:
                    continue
                if path.name.startswith("cancel"):
                    if unit["state"] == "PENDING":
                        unit.update(state="CANCELLED", reason="cancelled while pending",
                                    end=now())
                        self.store.log("%s CANCELLED (pending)" % label)
                    elif unit["state"] == "RUNNING" and not unit.get("term_sent"):
                        self.terminate(label, unit, "CANCELLED", "scancel")
                elif path.name.startswith("update"):
                    unit["time_s"] = int(request["time_s"])
                    self.store.log("%s TimeLimit=%ds" % (label, unit["time_s"]))
            self.store.save(job)

    def terminate(self, label, unit, final, reason):
        unit.update(term_sent=now(), final=final, reason=reason)
        proc = self.procs.get(label)
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
        self.store.log("%s SIGTERM (%s)" % (label, reason))

    def hard_kill(self, label, unit):
        proc = self.procs.get(label)
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        name = "%s%s" % (self.prefix, unit.get("job_id"))
        if self.prefix:
            subprocess.call(["docker", "kill", name], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
        unit["killed"] = now()
        self.store.log("%s SIGKILL after KillWait %.0f s (+ docker kill %s)"
                       % (label, self.kill_wait, name))

    def start(self, job, index, unit, label):
        with self.store.lock():
            unit_id = job["id"] if index is None else self.store.next_id()
        env = dict(job["env"])
        env.update({"SLURM_JOB_ID": str(unit_id), "SLURM_JOBID": str(unit_id),
                    "SLURM_JOB_NAME": job["name"], "SLURM_CPUS_PER_TASK": str(job["cpus"]),
                    "SLURM_MEM_PER_NODE": str(job["mem_mb"]),
                    "SLURM_JOB_NODELIST": self.node, "SLURMD_NODENAME": self.node,
                    "SLURM_SUBMIT_DIR": job["submit_dir"],
                    "SLURM_JOB_PARTITION": job["partition"],
                    "SLURM_NTASKS": "1", "SLURM_NNODES": "1"})
        if job["account"]:
            env["SLURM_JOB_ACCOUNT"] = job["account"]
        if index is not None:
            env.update({"SLURM_ARRAY_JOB_ID": str(job["id"]),
                        "SLURM_ARRAY_TASK_ID": str(index),
                        "SLURM_ARRAY_TASK_COUNT": str(len(job["array"])),
                        "SLURM_ARRAY_TASK_MIN": str(min(job["array"])),
                        "SLURM_ARRAY_TASK_MAX": str(max(job["array"]))})
        output = job["output"]
        for key, value in (("%x", job["name"]), ("%A", str(job["id"])),
                           ("%a", str(index if index is not None else "")),
                           ("%j", str(unit_id))):
            output = output.replace(key, value)
        output = Path(output if os.path.isabs(output)
                      else os.path.join(job["submit_dir"], output))
        output.parent.mkdir(parents=True, exist_ok=True)
        handle = open(str(output), "ab")
        proc = subprocess.Popen(["/bin/bash", job["script"]], cwd=job["submit_dir"],
                                env=env, stdout=handle, stderr=subprocess.STDOUT,
                                start_new_session=True)
        handle.close()
        self.procs[label] = proc
        unit.update(state="RUNNING", start=now(), job_id=unit_id, node=self.node,
                    output=str(output), time_s=unit.get("time_s") or job["time_s"],
                    pid=proc.pid)
        self.store.log("%s START job_id=%s cpus=%d mem=%dM time=%ds node=%s out=%s"
                       % (label, unit_id, job["cpus"], job["mem_mb"], unit["time_s"],
                          self.node, output))

    def tick(self):
        jobs = self.store.jobs()
        self.handle_requests(jobs)
        jobs = self.store.jobs()
        for job in jobs:
            changed = False
            for label, _job, index, unit in _units(job):
                if unit["state"] != "RUNNING":
                    continue
                proc = self.procs.get(label)
                elapsed = now() - unit["start"]
                if proc is not None and proc.poll() is not None:
                    code = proc.returncode
                    if unit.get("final"):
                        state = unit["final"]
                    else:
                        state = "COMPLETED" if code == 0 else "FAILED"
                    unit.update(state=state, end=now(), exit="%d:0" % code
                                if code >= 0 else "0:%d" % -code)
                    if self.prefix and unit.get("killed") is None and \
                            state in ("CANCELLED", "TIMEOUT"):
                        name = "%s%s" % (self.prefix, unit.get("job_id"))
                        subprocess.call(["docker", "kill", name], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
                    self.procs.pop(label, None)
                    self.store.log("%s %s exit=%s after %.0f s" % (label, state, code,
                                                                   elapsed))
                    changed = True
                elif not unit.get("term_sent") and elapsed > unit["time_s"]:
                    self.terminate(label, unit, "TIMEOUT", "time limit %ds" % unit["time_s"])
                    changed = True
                elif unit.get("term_sent") and not unit.get("killed") and \
                        now() - unit["term_sent"] > self.kill_wait:
                    self.hard_kill(label, unit)
                    changed = True
            if changed:
                self.store.save(job)
        jobs = self.store.jobs()
        for job in jobs:
            pending = [(label, index, unit) for label, _job, index, unit in _units(job)
                       if unit["state"] == "PENDING"]
            if not pending:
                continue
            dep = self.dep_state(job, jobs)
            if dep == "never":
                if job["kill_on_invalid_dep"]:
                    for label, _index, unit in pending:
                        unit.update(state="CANCELLED", end=now(),
                                    reason="DependencyNeverSatisfied")
                        self.store.log("%s CANCELLED (DependencyNeverSatisfied)" % label)
                    self.store.save(job)
                continue
            if dep == "wait":
                continue
            running = sum(1 for _l, _j, _i, unit in _units(job)
                          if unit["state"] == "RUNNING")
            for label, index, unit in pending:
                if job["array_max"] and running >= job["array_max"]:
                    break
                cpus, mem = self.used(jobs)
                if cpus + job["cpus"] > self.cpus or mem + job["mem_mb"] > self.mem_mb:
                    break
                self.start(job, index, unit, label)
                running += 1
                self.store.save(job)
        for job in self.store.jobs():
            states = [unit["state"] for _l, _j, _i, unit in _units(job)]
            overall = "PENDING" if all(s == "PENDING" for s in states) else (
                "RUNNING" if any(s in ("RUNNING", "PENDING") for s in states) else
                ("COMPLETED" if all(s == "COMPLETED" for s in states) else
                 next(s for s in states if s != "COMPLETED")))
            if overall != job["state"]:
                job["state"] = overall
                self.store.save(job)

    def serve(self):
        self.store.log("serve: node %s, %d cpus, %d MB, KillWait %.0f s, docker prefix %s"
                       % (self.node, self.cpus, self.mem_mb, self.kill_wait, self.prefix))
        (self.store.root / "serve.pid").write_text(str(os.getpid()))
        stop = {"flag": False}
        signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
        signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
        while not stop["flag"]:
            try:
                self.tick()
            except Exception as exc:  # keep scheduling; record it
                self.store.log("tick error: %s: %s" % (type(exc).__name__, exc))
            time.sleep(self.poll)
        self.store.log("serve: stopped")


def cmd_install_bin(args):
    bindir = Path(args.bin)
    bindir.mkdir(parents=True, exist_ok=True)
    me = Path(__file__).resolve()
    for name in ("sbatch", "scancel", "squeue", "sacct", "scontrol", "srun"):
        path = bindir / name
        path.write_text("#!/bin/sh\nSLURM_EMU_DIR=${SLURM_EMU_DIR:-%s} exec python3 %s %s \"$@\"\n"
                        % (shlex.quote(str(Path(args.state).resolve())),
                           shlex.quote(str(me)), name))
        path.chmod(0o755)
    print("installed sbatch scancel squeue sacct scontrol srun in %s" % bindir)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    clients = {"sbatch": cmd_sbatch, "scancel": cmd_scancel, "squeue": cmd_squeue,
               "sacct": cmd_sacct, "scontrol": cmd_scontrol, "srun": cmd_srun}
    if argv and argv[0] in clients:
        return clients[argv[0]](argv[1:])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--state", required=True)
    serve.add_argument("--cpus", type=int, default=8)
    serve.add_argument("--mem-mb", type=int, default=16000)
    serve.add_argument("--kill-wait", type=float, default=30.0)
    serve.add_argument("--docker-prefix", default="",
                       help="container name prefix of the jobs (OPTIFEM_DOCKER_PREFIX); "
                            "empty: never call docker (no hard kill of containers)")
    serve.add_argument("--node", default=socket.gethostname() + "-emu")
    install = sub.add_parser("install-bin")
    install.add_argument("--state", required=True)
    install.add_argument("--bin", required=True)
    args = parser.parse_args(argv)
    if args.command == "install-bin":
        return cmd_install_bin(args)
    return Scheduler(State(args.state), args.cpus, args.mem_mb, args.kill_wait,
                     args.docker_prefix, args.node).serve()


if __name__ == "__main__":
    sys.exit(main())
