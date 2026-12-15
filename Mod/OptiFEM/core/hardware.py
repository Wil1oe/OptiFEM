"""Hardware probe and worker recommendation.

S0 only needs the static recommendation: cores, RAM, worker count, and DOE size.
The one-variant pilot timing from SPECIFICATION.md section 6.12 belongs to S1,
because it requires the geometry/mesh/solve pipeline.
"""

import json
import math
import os
import platform as _platform
import sys
from dataclasses import dataclass

MIN_WORKERS = 1
MAX_WORKERS = 32
RAM_PER_WORKER_GB = 4.0
MIN_DOE_SAMPLES = 40
MAX_DOE_SAMPLES = 200
DOE_SAMPLES_PER_VARIABLE = 10
GIB = 1024 ** 3


@dataclass(frozen=True)
class Hardware:
    """Static hardware description used by the scheduler."""

    cores: int
    ram_bytes: int
    platform: str = ""
    cpu_model: str = ""

    @property
    def ram_gb(self):
        return self.ram_bytes / float(GIB)

    def as_dict(self):
        return {
            "cores": int(self.cores),
            "ram_bytes": int(self.ram_bytes),
            "ram_gb": round(self.ram_gb, 3),
            "platform": self.platform,
            "cpu_model": self.cpu_model,
        }


@dataclass(frozen=True)
class Settings:
    """Recommended, user-editable scheduling defaults."""

    workers: int
    doe_samples: int
    active_variables: int = 0
    cores: int = 0
    ram_gb: float = 0.0

    def as_dict(self):
        return {
            "workers": int(self.workers),
            "doe_samples": int(self.doe_samples),
            "active_variables": int(self.active_variables),
            "cores": int(self.cores),
            "ram_gb": round(float(self.ram_gb), 3),
        }


def _cgroup_ram_bytes():
    """Return a container memory limit when one is set, else 0."""
    limits = []
    for candidate in (
        "/sys/fs/cgroup/memory.max",  # cgroup v2
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",  # cgroup v1
    ):
        try:
            with open(candidate, "r", encoding="ascii") as handle:
                value = handle.read().strip()
        except OSError:
            continue
        if not value or value == "max":
            continue
        try:
            limit = int(value)
        except ValueError:
            continue
        if 0 < limit < 1 << 60:
            limits.append(limit)
    return min(limits) if limits else 0


def _proc_meminfo_bytes():
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    return int(parts[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _sysconf_ram_bytes():
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return 0
    if pages <= 0 or page_size <= 0:
        return 0
    return int(pages) * int(page_size)


def total_ram_bytes():
    """Best-effort physical RAM in bytes, capped by a container limit."""
    total = _sysconf_ram_bytes() or _proc_meminfo_bytes()
    cgroup = _cgroup_ram_bytes()
    if total and cgroup:
        return min(total, cgroup)
    return total or cgroup


def usable_cores():
    """Number of CPUs this process may run on: the CPU affinity, capped by
    a container CPU quota (docker --cpus, cgroup cpu.max) when one is set."""
    count = 0
    try:
        affinity = os.sched_getaffinity(0)
        if affinity:
            count = len(affinity)
    except (AttributeError, OSError):
        pass
    count = count or max(1, os.cpu_count() or 1)
    quota = cgroup_cpu_limit()
    if quota:
        count = max(1, min(count, int(math.ceil(quota - 1e-9))))
    return count


# ------------------------------------------- containers / cgroups (T-239)
CGROUP_ROOT = "/sys/fs/cgroup"


def _read_text(path):
    try:
        with open(path, "r", encoding="ascii", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def cgroup_cpu_limit(root=CGROUP_ROOT):
    """CPUs allowed by a cgroup quota (v2 cpu.max 'quota period', or v1
    cfs_quota_us/cfs_period_us), e.g. 4.0 for docker --cpus 4; None when
    there is no quota."""
    text = _read_text(os.path.join(root, "cpu.max"))
    if text:
        parts = text.split()
        if parts and parts[0] != "max":
            try:
                quota = float(parts[0])
                period = float(parts[1]) if len(parts) > 1 else 100000.0
                if quota > 0 and period > 0:
                    return quota / period
            except ValueError:
                pass
        return None
    quota = _read_text(os.path.join(root, "cpu", "cpu.cfs_quota_us"))
    period = _read_text(os.path.join(root, "cpu", "cpu.cfs_period_us"))
    try:
        if quota is not None and period is not None and float(quota) > 0 \
                and float(period) > 0:
            return float(quota) / float(period)
    except ValueError:
        pass
    return None


def _cgroup_stat(text):
    values = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                values[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return values


PROC_SELF_CGROUP = "/proc/self/cgroup"


def _cgroup_level(directory, version):
    """{limit, usage, reclaimable, available, version, path} of one cgroup
    directory, or None when it has no memory limit (or cannot be read)."""
    if version == 2:
        limit = _read_text(os.path.join(directory, "memory.max"))
    else:
        limit = _read_text(os.path.join(directory, "memory.limit_in_bytes"))
    try:
        limit = int(limit) if limit and limit != "max" else None
    except ValueError:
        limit = None
    if not limit or limit >= 1 << 60:
        return None
    if version == 2:
        usage = _read_text(os.path.join(directory, "memory.current"))
        stat = _cgroup_stat(_read_text(os.path.join(directory, "memory.stat")))
        reclaimable = stat.get("inactive_file", 0)
    else:
        usage = _read_text(os.path.join(directory, "memory.usage_in_bytes"))
        stat = _cgroup_stat(_read_text(os.path.join(directory, "memory.stat")))
        reclaimable = stat.get("total_inactive_file", stat.get("inactive_file", 0))
    try:
        usage = int(usage) if usage is not None else 0
    except ValueError:
        usage = 0
    reclaimable = max(0, min(int(reclaimable or 0), usage))
    return {"limit": int(limit), "usage": int(usage), "reclaimable": reclaimable,
            "available": int(max(0, limit - usage + reclaimable)),
            "version": version, "path": directory}


def _own_cgroup(proc_cgroup):
    """(v2 path, v1 memory path) of this process from /proc/self/cgroup."""
    v2 = v1 = None
    for line in (_read_text(proc_cgroup) or "").splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        if parts[0] == "0" and parts[1] == "":
            v2 = parts[2]
        elif "memory" in parts[1].split(","):
            v1 = parts[2]
    return v2, v1


def _ancestors(base, relative):
    """base/relative, its parents, ..., base (leaf first; existing only)."""
    relative = (relative or "/").strip("/")
    parts = [part for part in relative.split("/") if part and part not in (".", "..")]
    dirs = []
    while True:
        candidate = os.path.join(base, *parts) if parts else base
        if os.path.isdir(candidate):
            dirs.append(candidate)
        if not parts:
            break
        parts.pop()
    return dirs


def cgroup_levels(root=CGROUP_ROOT, proc_cgroup=None):
    """Every memory-limited cgroup level that holds this process (G-120).

    With proc_cgroup (default /proc/self/cgroup when root is the real
    /sys/fs/cgroup) the process' own cgroup and all its ancestors are read,
    so a limit set on a Slurm job or systemd scope (no cgroup namespace) is
    seen as well as a Docker --memory limit (the container's namespace root).
    Without it only root itself is read (the T-239 behaviour)."""
    if proc_cgroup is None and root == CGROUP_ROOT:
        proc_cgroup = PROC_SELF_CGROUP
    v2 = v1 = None
    if proc_cgroup:
        v2, v1 = _own_cgroup(proc_cgroup)
    levels = []
    if os.path.isfile(os.path.join(root, "cgroup.controllers")) or \
            _read_text(os.path.join(root, "memory.max")) is not None or v2 is not None:
        for directory in _ancestors(root, v2 if v2 is not None else "/"):
            level = _cgroup_level(directory, 2)
            if level:
                levels.append(level)
    if not levels:
        base = os.path.join(root, "memory")
        if os.path.isdir(base):
            for directory in _ancestors(base, v1 if v1 is not None else "/"):
                level = _cgroup_level(directory, 1)
                if level:
                    levels.append(level)
    return levels


def cgroup_memory(root=CGROUP_ROOT, proc_cgroup=None):
    """This process' cgroup memory limit and use, or None without a limit.

    Returns {limit, usage, reclaimable, available, version, path} of the
    tightest level (least available) among this process' cgroup and its
    ancestors (cgroup_levels): usage is memory.current (v2) or
    memory.usage_in_bytes (v1); reclaimable is the inactive file cache (what
    docker stats does not count as used); available = limit - usage +
    reclaimable, never below 0. limit is the smallest limit of any level."""
    levels = cgroup_levels(root, proc_cgroup)
    if not levels:
        return None
    tightest = dict(min(levels, key=lambda level: level["available"]))
    tightest["limit"] = min(level["limit"] for level in levels)
    tightest["levels"] = len(levels)
    return tightest


def cap_meminfo(info, cgroup=None):
    """A meminfo reading ({total, available}) capped by the cgroup:
    total = min(MemTotal, limit), available = min(MemAvailable, cgroup
    available). Only ever lowers the values; None stays None, and without
    a cgroup limit the reading is returned unchanged."""
    if not info:
        return info
    if cgroup is None:
        cgroup = cgroup_memory()
    if not cgroup:
        return info
    capped = dict(info)
    if capped.get("total") is not None:
        capped["total"] = int(min(int(capped["total"]), cgroup["limit"]))
    if capped.get("available") is not None:
        capped["available"] = int(min(int(capped["available"]), cgroup["available"]))
    capped["cgroup_limit"] = cgroup["limit"]
    return capped


def cgroup_meminfo_reader(reader, cgroup_fn=None):
    """Wrap a meminfo(path=None) reader (core.mesh_advisor.meminfo) so every
    reading is capped by the cgroup memory limit (cap_meminfo). Used by the
    offload container entry point, where /proc/meminfo shows the host."""
    cgroup_fn = cgroup_fn or cgroup_memory

    def capped(path=None):
        return cap_meminfo(reader(path), cgroup_fn())

    capped.__wrapped__ = reader
    capped.cgroup_capped = True
    return capped


def install_cgroup_guard(mesh_advisor_module, cgroup_fn=None):
    """Cap mesh_advisor.meminfo (the memory guard's only reader) by the
    cgroup limit for this process. Idempotent; returns True when installed."""
    current = getattr(mesh_advisor_module, "meminfo")
    if getattr(current, "cgroup_capped", False):
        return False
    mesh_advisor_module.meminfo = cgroup_meminfo_reader(current, cgroup_fn)
    return True


def in_container():
    """True inside a Docker/Podman/OCI container (marker files or cgroup)."""
    for marker in ("/.dockerenv", "/run/.containerenv"):
        if os.path.exists(marker):
            return True
    text = _read_text("/proc/1/cgroup") or ""
    return any(word in text for word in ("docker", "containerd", "kubepods",
                                         "libpod"))


def _cpu_model():
    try:
        with open("/proc/cpuinfo", "r", encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return _platform.processor() or _platform.machine() or "unknown"


def probe():
    """Return a Hardware record for the current machine."""
    return Hardware(
        cores=usable_cores(),
        ram_bytes=int(total_ram_bytes()),
        platform=_platform.platform(),
        cpu_model=_cpu_model(),
    )


def _active_variables(model_size):
    if isinstance(model_size, bool):
        return 0
    if isinstance(model_size, int):
        return max(0, model_size)
    if isinstance(model_size, dict):
        value = model_size.get("active_variables")
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, value)
        parameters = model_size.get("parameters")
        if isinstance(parameters, (list, tuple)):
            return len(parameters)
    return 0


def recommend(hw=None, model_size=None):
    """Recommend workers and DOE size from hardware and model size.

    workers = clamp(min(cores - 1, floor(ram_gb / 4)), 1, 32)
    doe_samples = clamp(10 * active_variables, 40, 200)
    """
    if hw is None:
        hw = probe()
    ram_workers = int(math.floor(hw.ram_gb / RAM_PER_WORKER_GB))
    workers = min(int(hw.cores) - 1, ram_workers)
    workers = max(MIN_WORKERS, min(MAX_WORKERS, workers))

    active = _active_variables(model_size)
    doe = DOE_SAMPLES_PER_VARIABLE * active
    doe = max(MIN_DOE_SAMPLES, min(MAX_DOE_SAMPLES, doe))

    return Settings(
        workers=workers,
        doe_samples=doe,
        active_variables=active,
        cores=int(hw.cores),
        ram_gb=round(hw.ram_gb, 3),
    )



def worker_plan(override=None, hw=None):
    """Worker count + rationale: explicit override wins, else SPEC 6.12 formula."""
    if hw is None:
        hw = probe()
    recommended = recommend(hw)
    if override is not None:
        workers = max(MIN_WORKERS, min(MAX_WORKERS, int(override)))
        source = "override"
    else:
        workers = recommended.workers
        source = "formula"
    return workers, {"workers": workers, "source": source,
                     "recommended": recommended.workers,
                     "cores": int(hw.cores), "ram_gb": round(hw.ram_gb, 3),
                     "ram_per_worker_gb": RAM_PER_WORKER_GB}


# ------------------------------------------------ solver threads (T-227)
# Each worker runs one ccx; ccx may use several threads. The hard limit is
# threads_per_worker x workers <= total cores; the recommendation leaves
# RESERVED_CORES free for the desktop, FreeCAD and gmsh.
RESERVED_CORES = 2
DEFAULT_THREADS_PER_WORKER = 1


def total_cores():
    """The one core count used by the UI, CLI, guard and tests (T-227)."""
    return int(usable_cores())


def _cores(cores):
    return max(1, int(cores if cores is not None else total_cores()))


def recommended_cores(cores=None):
    """Cores the run should use at most: total - 2, never below 1."""
    return max(1, _cores(cores) - RESERVED_CORES)


def max_threads(workers, cores=None):
    """Largest threads per worker for `workers`: floor(cores / workers)."""
    return max(1, _cores(cores) // max(1, int(workers or 1)))


def max_workers_for(threads, cores=None):
    """Largest worker count for `threads`: floor(cores / threads)."""
    return max(1, _cores(cores) // max(1, int(threads or 1)))


def recommended_threads(workers, cores=None):
    """'Use recommended': max(1, floor((cores - 2) / workers))."""
    return max(1, (_cores(cores) - RESERVED_CORES) // max(1, int(workers or 1)))


# ------------------------------------------------- auto resources (T-239)
AUTO = "auto"


def is_auto(value):
    return isinstance(value, str) and value.strip().lower() == AUTO


def auto_workers_cap(cores=None):
    """Most workers 'auto' asks for: cores - 2 (the memory guard then
    lowers it to floor(budget / per-run estimate))."""
    return recommended_cores(cores)


def auto_threads(workers, cores=None):
    """'auto' threads per worker: floor((cores - 2) / workers), at least 1,
    so workers x threads never exceeds cores - 2."""
    return recommended_threads(max(1, int(workers or 1)), cores)


def _gb(value):
    return "%.1f GB" % (float(value) / GIB)


def resources_text(workers, threads, per_run=None, budget=None, cores=None,
                   note=None):
    """'resources: 6 workers × 1 thread (memory: 1.9 GB/run, 12.4 GB budget;
    cores 12 − 2)' — one line per stage/phase."""
    cores = _cores(cores)
    parts = []
    if per_run:
        parts.append("memory: %s/run" % _gb(per_run))
    if budget is not None:
        parts.append("%s budget" % _gb(budget))
    memory = ", ".join(parts)
    detail = "; ".join(item for item in (memory, "cores %d − %d"
                                         % (cores, RESERVED_CORES), note) if item)
    return ("resources: %d worker%s × %d thread%s (%s)"
            % (int(workers), "" if int(workers) == 1 else "s", int(threads),
               "" if int(threads) == 1 else "s", detail))


class LaunchThreads:
    """Auto threads for the samples of one phase (T-239): each launch uses
    floor((cores - 2) / concurrent), where concurrent = min(the gate's
    current limit, samples to run). The limit only changes when the memory
    probe resolves, and the probe runs alone, so threads already running
    plus new ones never exceed cores - 2."""

    def __init__(self, samples, cores=None):
        self.samples = max(1, int(samples or 1))
        self.cores = cores
        self.limit = None
        self.threads = None

    def for_launch(self, limit):
        """(threads, changed): changed is True when the concurrency changed
        since the previous launch (log a new resources line)."""
        concurrent = max(1, min(int(limit or 1), self.samples))
        changed = concurrent != self.limit
        self.limit = concurrent
        self.threads = auto_threads(concurrent, self.cores)
        return self.threads, changed


def thread_check(threads, workers, cores=None):
    """Level (ok|warn|error) and text of threads x workers against the cores.

    error: threads x workers > cores (the hard limit);
    warn:  threads x workers > cores - 2 (the 'leave 2 cores free' rule).
    """
    cores = _cores(cores)
    threads = int(threads or 1)
    workers = int(workers or 1)
    used = threads * workers
    recommended = recommended_cores(cores)
    if threads < 1 or workers < 1:
        level = "error"
        message = "threads per worker and workers must be at least 1"
    elif used > cores:
        level = "error"
        message = ("%d worker%s × %d thread%s = %d > %d cores"
                   % (workers, "" if workers == 1 else "s", threads,
                      "" if threads == 1 else "s", used, cores))
    elif used > recommended:
        level = "warn"
        message = ("%d worker%s × %d thread%s = %d cores > %d recommended "
                   "(leave %d cores free)"
                   % (workers, "" if workers == 1 else "s", threads,
                      "" if threads == 1 else "s", used, recommended,
                      RESERVED_CORES))
    else:
        level = "ok"
        message = ("%d worker%s × %d thread%s = %d of %d cores"
                   % (workers, "" if workers == 1 else "s", threads,
                      "" if threads == 1 else "s", used, cores))
    return {"threads_per_worker": threads, "workers": workers, "used": used,
            "cores": cores, "recommended_max": recommended, "level": level,
            "message": message}


def hint_text(threads, workers, cores=None):
    """Run tab hint: 'Uses T x W = N of C cores; recommended <= C-2 ...'."""
    cores = _cores(cores)
    return ("Uses %d × %d = %d of %d cores; recommended ≤ %d "
            "(leave %d cores free)"
            % (int(threads), int(workers), int(threads) * int(workers), cores,
               recommended_cores(cores), RESERVED_CORES))


def clamp_threads(threads, workers, cores=None):
    """Clamp a saved (threads, workers) pair to the hard limit.

    Workers are kept when they fit alone (capped at the cores otherwise);
    threads drop to floor(cores / workers). Returns (threads, workers, note);
    note is None when nothing changed.
    """
    cores = _cores(cores)
    try:
        threads_in = int(threads)
    except (TypeError, ValueError):
        threads_in = DEFAULT_THREADS_PER_WORKER
    try:
        workers_in = int(workers)
    except (TypeError, ValueError):
        workers_in = 1
    new_workers = max(1, min(workers_in, cores))
    new_threads = max(1, min(threads_in, max_threads(new_workers, cores)))
    if (new_threads, new_workers) == (threads_in, workers_in):
        return new_threads, new_workers, None
    note = ("Saved setting %d worker%s × %d thread%s exceeds the %d cores "
            "of this machine; clamped to %d workers × %d threads"
            % (workers_in, "" if workers_in == 1 else "s", threads_in,
               "" if threads_in == 1 else "s", cores, new_workers, new_threads))
    return new_threads, new_workers, note


def verify_threads(threads, workers, cores=None, parallel=1):
    """Threads of a verify run (T-227).

    Verify runs one at a time, so one run may use the whole budget:
    min(cores - 2, threads x workers), at least 1. When `parallel` verify
    runs share the machine the budget is split between them, so the hard
    limit still holds.
    """
    cores = _cores(cores)
    budget = min(recommended_cores(cores),
                 max(1, int(threads or 1)) * max(1, int(workers or 1)))
    return max(1, budget // max(1, int(parallel or 1)))


def thread_plan(threads, workers, cores=None):
    """Metadata record of the effective threads: per worker, workers, total."""
    cores = _cores(cores)
    threads = max(1, int(threads or 1))
    workers = max(1, int(workers or 1))
    return {"threads_per_worker": threads, "workers": workers,
            "total_threads": threads * workers, "cores": cores,
            "recommended_max": recommended_cores(cores)}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    hw = probe()
    settings = recommend(hw)
    payload = {"hardware": hw.as_dict(), "settings": settings.as_dict()}
    if "--json" in argv:
        print(json.dumps(payload, indent=2))
    else:
        print("cores: %d" % hw.cores)
        print("ram_gb: %.2f" % hw.ram_gb)
        print("workers: %d" % settings.workers)
        print("doe_samples: %d" % settings.doe_samples)
    return 0


if __name__ == "__main__":
    sys.exit(main())
