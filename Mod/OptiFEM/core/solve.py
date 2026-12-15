"""CalculiX process runner and result parser entry points."""

import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from OptiFEM.core import extract


@dataclass
class SolveResult:
    ok: bool
    returncode: int
    duration_s: float
    stdout: str
    stderr: str
    inp: str
    frd: str
    dat: str
    diagnostic: str = ""


def find_ccx():
    for name in ("ccx", "ccx_2.21", "ccx_2.20", "ccx_2.19"):
        path = shutil.which(name)
        if path:
            return path
    env_path = os.environ.get("OPTIFEM_CCX")
    if env_path and os.path.isfile(env_path):
        return env_path
    try:
        import FreeCAD
        resource = Path(FreeCAD.getResourceDir())
        for candidate in (resource / "bin" / "ccx", resource / "bin" / "ccx_2.21"):
            if candidate.is_file():
                return str(candidate)
    except Exception:
        pass
    return None


# T-227: the environment variables ccx 2.21 reads for its thread count
# (checked in the FreeCAD snap's ccx binary): OMP_NUM_THREADS is the global
# default, NUMBER_OF_CPUS an explicit cap in ccx's main, and the CCX_NPROC_*
# variables set the SPOOLES factorisation, the stiffness assembly and the
# results (stress) calculation separately.
CCX_THREAD_VARS = ("OMP_NUM_THREADS", "NUMBER_OF_CPUS",
                   "CCX_NPROC_EQUATION_SOLVER", "CCX_NPROC_STIFFNESS",
                   "CCX_NPROC_RESULTS")


def ccx_env(threads=1, base=None):
    """Environment for one ccx: every thread variable set to `threads` (>=1)."""
    env = dict(os.environ if base is None else base)
    try:
        count = max(1, int(threads))
    except (TypeError, ValueError):
        count = 1
    for name in CCX_THREAD_VARS:
        env[name] = str(count)
    return env


# T-243 (G-125): with tie (*TIE) MPCs, ccx 2.21's multi-threaded SPOOLES
# factorisation is not reproducible: the same bent-joint deck gave a tip
# deflection of 59.87, 47.79 and 61.03 mm with 10 solver threads and 59.87 mm
# every time with one (evidence T-243). A deck with *TIE therefore runs the
# equation solver on one thread; stiffness assembly and stress recovery keep
# the requested threads.
TIE_SOLVER_THREADS = 1


def deck_has_tie(inp):
    """True when the deck defines a *TIE (case-insensitive card name)."""
    try:
        with open(inp, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line[:4].upper() == "*TIE":
                    return True
    except OSError:
        return False
    return False


def solver_env(inp, threads=1, base=None):
    """ccx_env(threads) plus the single-threaded equation solver for decks
    with ties; returns (env, note) where note is "" when nothing changed."""
    env = ccx_env(threads, base)
    note = ""
    if deck_has_tie(inp) and int(env["CCX_NPROC_EQUATION_SOLVER"]) > TIE_SOLVER_THREADS:
        env["CCX_NPROC_EQUATION_SOLVER"] = str(TIE_SOLVER_THREADS)
        note = ("deck has *TIE: equation solver on %d thread (multi-threaded "
                "SPOOLES is not reproducible with tie MPCs); stiffness and "
                "results keep %s" % (TIE_SOLVER_THREADS, env["CCX_NPROC_STIFFNESS"]))
    return env, note


def run(inp, workdir, timeout=3600, threads=1):
    inp = Path(inp).resolve()
    workdir = Path(workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    if inp.parent != workdir:
        target = workdir / inp.name
        shutil.copy2(inp, target)
        inp = target
    ccx = find_ccx()
    if not ccx:
        raise RuntimeError("ccx not found; install CalculiX or use FreeCAD's bundled binary")
    base = inp.stem
    env, note = solver_env(inp, threads)
    if note:
        import sys
        print("solve: %s" % note, file=sys.stderr)
    start = time.time()
    proc = subprocess.Popen(
        [ccx, base], cwd=str(workdir), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            proc.kill()
        stdout, stderr = proc.communicate()
        dat = workdir / (base + ".dat")
        return SolveResult(False, 124, round(time.time() - start, 3), stdout, stderr,
                           str(inp), str(workdir / (base + ".frd")), str(dat),
                           diagnostic_text(stdout, stderr, dat))
    duration = round(time.time() - start, 3)
    frd = workdir / (base + ".frd")
    dat = workdir / (base + ".dat")
    return SolveResult(
        ok=proc.returncode == 0 and frd.is_file(),
        returncode=proc.returncode,
        duration_s=duration,
        stdout=stdout,
        stderr=stderr,
        inp=str(inp),
        frd=str(frd),
        dat=str(dat),
        diagnostic=diagnostic_text(stdout, stderr, dat),
    )


def diagnostic_text(stdout, stderr, dat_path):
    parts = []
    if stdout:
        parts.append("ccx stdout:" + chr(10) + stdout[-4000:])
    if stderr:
        parts.append("ccx stderr:" + chr(10) + stderr[-4000:])
    try:
        lines = Path(dat_path).read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
        if lines:
            parts.append("job.dat tail:" + chr(10) + chr(10).join(lines))
    except OSError:
        pass
    return chr(10).join(parts) or "ccx failed without output"


parse_frd = extract.parse_frd
parse_dat = extract.parse_dat

__all__ = ["SolveResult", "find_ccx", "run", "ccx_env", "CCX_THREAD_VARS",
           "deck_has_tie", "solver_env", "TIE_SOLVER_THREADS", "diagnostic_text", "parse_frd", "parse_dat"]
