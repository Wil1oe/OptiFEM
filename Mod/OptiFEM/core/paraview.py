"""Headless ParaView probe and figure rendering (T-166).

The GUI may not open (no display, broken Qt), but pvbatch/pvpython work fine
headless. Probe them, render the optimum VTU, and let the report embed the
result. Every failure is recorded, never raised, unless the caller asked for
paraview="on".
"""

import glob
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "resources" / "paraview_render.py"
FIGURE_NAMES = ("paraview_displacement", "paraview_von_mises")
MIN_WIDTH, MIN_HEIGHT = 1200, 800

# T-176: no hardcoded machine paths. Discovery is config -> vendor ->
# PARAVIEW_BIN -> PATH, and every candidate is validated through freecad.cmd.
VENDOR_SUBDIR = Path("OptiFEM") / "vendor" / "paraview"
HIDDEN_HOME_DIRS = (".local", ".TinyTeX", ".config")


VERSION_TIMEOUT = 12
SCRIPT_TIMEOUT = 30
TOTAL_BUDGET = 30
HANG_EXIT = 124
CANCELLED_EXIT = 125


class RenderCancelled(RuntimeError):
    """The operator cancelled the job; only the renderer child was killed."""

# Qt can block on X11 even with --force-offscreen-rendering; remove DISPLAY and
# force the offscreen platform plugin (operator-verified PV_OK recipe). This is
# a Python env dict, never /usr/bin/env: the FreeCAD snap blocks external
# helper binaries such as env and timeout (T-172).
PROBE_SCRIPT = """\
print("PV_OK")
"""


def _tail(text, limit=400):
    text = (text or "").strip()
    return text[-limit:] if text else ""


def render_env(binary):
    """Exactly the T-187 minimal renderer env; never inherit the caller's.

    Only HOME, PATH, LD_LIBRARY_PATH=$PV/lib, QT_QPA_PLATFORM=offscreen and
    LIBGL_ALWAYS_SOFTWARE=1. PYTHONPATH, PYTHONHOME, DISPLAY and SNAP_* are
    deliberately absent.
    """
    from OptiFEM.core import pv_vendor
    return pv_vendor.render_env(binary)


def probe_env(binary=None):
    """Minimal offscreen env; with a binary it pins LD_LIBRARY_PATH to PV/lib."""
    if binary is None:
        env = {"HOME": os.environ.get("HOME", ""),
               "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "QT_QPA_PLATFORM": "offscreen",
               "LIBGL_ALWAYS_SOFTWARE": "1"}
        return env
    return render_env(binary)


def _kill_child(process):
    """Kill the renderer's own session, never the caller's process group.

    pvbatch runs with start_new_session=True, so its pgid differs from ours.
    Verify that before killpg: a snap or a test double may share our group.
    """
    if process is None:
        return
    child_group = own_group = None
    try:
        child_group = os.getpgid(process.pid)
    except (ProcessLookupError, OSError):
        child_group = None
    try:
        own_group = os.getpgid(0)
    except OSError:
        own_group = None
    if child_group is not None and own_group is not None and child_group != own_group:
        try:
            os.killpg(child_group, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        process.kill()
    except (ProcessLookupError, OSError):
        pass


def _kill_group(process):
    """Backwards-compatible alias; the guarded kill is _kill_child."""
    return _kill_child(process)


def _bounded(command, timeout, cancel=None, env=None):
    """Run without external timeout/env; (rc, stdout, stderr, timed_out, command).

    subprocess gets start_new_session=True. On timeout or cancellation the
    renderer's own session is killed with os.killpg after verifying that its
    pgid differs from ours, so FreeCAD is never signalled (T-179 rev 3).
    """
    timeout = max(1, int(timeout))
    command = list(command)
    process = None
    try:
        process = subprocess.Popen(command,
                                   env=env if env is not None else probe_env(),
                                   start_new_session=True,
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + timeout
        while True:
            if cancel is not None and cancel.is_set():
                _kill_child(process)
                try:
                    process.communicate(timeout=5)
                except (subprocess.TimeoutExpired, ValueError, OSError):
                    pass
                raise RenderCancelled("cancelled by the operator")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                out, err = process.communicate(timeout=min(0.2, remaining))
                return (process.returncode, out or "", err or "", False, command)
            except subprocess.TimeoutExpired:
                continue
    except subprocess.TimeoutExpired:
        _kill_child(process)
        try:
            out, err = process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            out, err = "", "timeout after %ss" % timeout
        return (HANG_EXIT, out or "", _tail(err), True, command)
    except (OSError, subprocess.SubprocessError) as exc:
        return (1, "", "%s: %s" % (type(exc).__name__, exc), False, command)


def _version_probe(binary, budget, env=None):
    rc, out, err, timed_out, command = _bounded([str(binary), "--version"],
                                                min(VERSION_TIMEOUT, budget),
                                                env=env or render_env(binary))
    text = (out or "") + (err or "")
    line = text.strip().splitlines()[0] if text.strip() else ""
    return {"command": " ".join(command), "returncode": rc,
            "version": line or None, "timed_out": timed_out,
            "stderr_tail": _tail(err)}


def probe_script_dir():
    """Directory for the PV_OK script: under $HOME inside a snap (T-172)."""
    import tempfile
    if snap_active():
        return Path(tempfile.mkdtemp(prefix="optifem-pv-", dir=str(Path.home())))
    return Path(tempfile.mkdtemp(prefix="optifem-pv-"))


def _script_probe(binary, budget, env=None):
    """Offscreen PV_OK probe; only this can make ParaView usable (T-166a)."""
    directory = probe_script_dir()
    script = directory / "pv_probe.py"
    try:
        script.write_text(PROBE_SCRIPT, encoding="utf-8")
        command = [str(binary), "--force-offscreen-rendering", str(script)]
        rc, out, err, timed_out, command = _bounded(
            command, min(SCRIPT_TIMEOUT, budget),
            env=env or render_env(binary))
        ok = (not timed_out) and rc == 0 and "PV_OK" in (out or "")
        return {"command": " ".join(command), "returncode": rc, "ok": ok,
                "timed_out": timed_out, "stdout_tail": _tail(out),
                "stderr_tail": _tail(err), "script_dir": str(directory)}
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _version_key(path):
    match = re.search(r"ParaView-(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(path))
    if not match:
        return (0, 0, 0)
    return tuple(int(value or 0) for value in match.groups())


def _add(found, seen, value):
    path = Path(os.path.expanduser(str(value)))
    key = os.path.realpath(str(path))
    if key not in seen:
        seen.add(key)
        found.append(path)


def appdata_dir():
    """FreeCAD app data where install.sh keeps vendor/ and config/.

    Resolved without importing FreeCAD so a host report can find a snap
    install: explicit env, SNAP_USER_COMMON, the common snap dir when it
    contains OptiFEM, FreeCAD.getUserAppDataDir() when importable, then the
    user-local FreeCAD dir.

    OPTIFEM_APPDATA is the documented override for the plugin root (vendor,
    config, logs, backups); tests/run_tests.py points it at a temp dir.
    """
    value = os.environ.get("OPTIFEM_APPDATA") or os.environ.get("APPDATA")
    if value:
        return Path(os.path.expanduser(value))
    common = os.environ.get("SNAP_USER_COMMON")
    if common:
        return Path(os.path.expanduser(common))
    snap_common = Path.home() / "snap" / "freecad" / "common"
    if (snap_common / "OptiFEM").is_dir():
        return snap_common
    try:
        import FreeCAD  # type: ignore
        return Path(FreeCAD.getUserAppDataDir())
    except Exception:
        return Path.home() / ".local" / "share" / "FreeCAD"


def _inside_freecad():
    try:
        import FreeCAD  # type: ignore  # noqa: F401
        return True
    except Exception:
        return False


def config_paths():
    """Plugin config paths, then the legacy ~/.config/OptiFEM location.

    OPTIFEM_APPDATA (G-056, T-214) pins the plugin root: when it is set the
    SNAP_USER_COMMON config is not consulted, so a test run (tests/run_tests.py
    sets it to a fresh temp dir) never reads the real install's config.
    Without the variable the order is unchanged.
    """
    host = appdata_dir() / "OptiFEM" / "config"
    paths = [host]
    common = os.environ.get("SNAP_USER_COMMON")
    if common and not os.environ.get("OPTIFEM_APPDATA"):
        candidate = Path(os.path.expanduser(common)) / "OptiFEM" / "config"
        if candidate not in paths:
            paths.append(candidate)
    legacy = Path.home() / ".config" / "OptiFEM"
    if legacy not in paths:
        paths.append(legacy)
    return tuple(paths)


def config_binary():
    """pvbatch recorded by install.sh (plugin config, then legacy)."""
    for directory in config_paths():
        path = directory / "paraview.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        binary = data.get("binary")
        if binary:
            return Path(os.path.expanduser(str(binary)))
    return None


def vendor_binaries():
    """pvbatch/pvpython under $APPDATA/OptiFEM/vendor/paraview."""
    root = appdata_dir() / VENDOR_SUBDIR
    found = []
    for name in ("pvbatch", "pvpython"):
        found.extend(sorted(glob.glob(str(root / "ParaView-*" / "bin" / name)),
                            key=_version_key, reverse=True))
    return [Path(item) for item in found]


def snap_active():
    """True when the process runs inside a snap (SNAP/SNAP_NAME set)."""
    return bool(os.environ.get("SNAP") or os.environ.get("SNAP_NAME"))


def _snap_visible_roots():
    """Roots a confined snap can read; everything else is snap_blocked."""
    roots = []
    for key in ("SNAP", "SNAP_USER_COMMON", "SNAP_USER_DATA"):
        value = os.environ.get(key)
        if value:
            roots.append(os.path.abspath(os.path.expanduser(value)))
    roots.append(os.path.abspath(os.path.expanduser("~")))
    roots.append(os.path.join(os.sep, "tmp"))
    return roots


def _is_snap_hidden_path(value):
    """Paths a confined snap cannot see (G-048).

    Hidden home directories stay blocked even when the host PATH exposes
    them, and anything outside the snap's mounted roots is blocked too.
    """
    text = os.path.abspath(os.path.expanduser(str(value)))
    home = os.path.abspath(os.path.expanduser("~"))
    for name in HIDDEN_HOME_DIRS:
        hidden = os.path.join(home, name)
        if text == hidden or text.startswith(hidden + os.sep):
            return True
    for root in _snap_visible_roots():
        if text == root or text.startswith(root + os.sep):
            return False
    return True


def _blocked_reason(path, exists, xok):
    """missing / not_executable / snap_blocked for an unusable candidate."""
    if snap_active() and _is_snap_hidden_path(path):
        return "snap_blocked"
    return "missing" if not exists else "not_executable"


def validate_binary(value):
    """Return the path when it is executable, else raise ValueError (T-171).

    Distinct messages: not found, not executable, or snap-blocked (/opt is
    outside the FreeCAD snap's mount namespace).
    """
    path = Path(os.path.expanduser(str(value)))
    exists = path.is_file()
    xok = exists and os.access(str(path), os.X_OK)
    if snap_active() and _is_snap_hidden_path(path):
        raise ValueError(
            "ParaView binary at %s is not visible from the FreeCAD snap; "
            "install ParaView into the OptiFEM vendor directory" % path)
    if xok:
        return path
    if not exists:
        raise ValueError("ParaView binary not found: %s" % path)
    raise ValueError("ParaView binary is not executable (chmod +x): %s" % path)


def _attempt(candidate, exists, xok, version=None, script=None, reason=""):
    version = version or {}
    script = script or {}
    return {
        "path": str(candidate),
        "exists": bool(exists),
        "xok": bool(xok),
        "version_cmd": version.get("command"),
        "version_rc": version.get("returncode"),
        "version_stdout_tail": version.get("version") or "",
        "script_cmd": script.get("command"),
        "script_rc": script.get("returncode"),
        "stderr_tail": _tail(script.get("stderr_tail")
                             or version.get("stderr_tail") or ""),
        "reason": reason,
    }


def candidates(extra_bin=None, env_bin=None, config_bin=None):
    """pvbatch/pvpython candidates: flag, config, vendor, PARAVIEW_BIN, PATH.

    T-176 removed arbitrary system/home scanning: the vendored tree is the
    supported install, and any external binary must be named through
    --paraview-bin, PARAVIEW_BIN, PATH, or the recorded config. Deduped by
    real path; explicit paths are kept even when missing so probe() records
    exists:false for them.
    """
    found, seen = [], set()
    if extra_bin:
        _add(found, seen, extra_bin)
    if config_bin is None:
        config_bin = config_binary()
    if config_bin:
        _add(found, seen, config_bin)
    for path in vendor_binaries():
        _add(found, seen, path)
    env = env_bin if env_bin is not None else os.environ.get("PARAVIEW_BIN")
    if env:
        _add(found, seen, env)
    for name in ("pvbatch", "pvpython"):
        on_path = shutil.which(name)
        if on_path:
            _add(found, seen, on_path)
    return found


def _source_for(path, extra_bin=None, env_bin=None, config_bin=None):
    text = os.path.abspath(os.path.expanduser(str(path)))
    if extra_bin and os.path.realpath(os.path.expanduser(str(extra_bin))) == os.path.realpath(text):
        return "paraview-bin"
    if config_bin is None:
        config_bin = config_binary()
    if config_bin and os.path.realpath(os.path.expanduser(str(config_bin))) == os.path.realpath(text):
        return "config"
    vendor_root = os.path.realpath(str(appdata_dir() / VENDOR_SUBDIR))
    if text.startswith(vendor_root + os.sep):
        return "vendor"
    env = env_bin if env_bin is not None else os.environ.get("PARAVIEW_BIN")
    if env and os.path.realpath(os.path.expanduser(env)) == os.path.realpath(text):
        return "PARAVIEW_BIN"
    for name in ("pvbatch", "pvpython"):
        which = shutil.which(name)
        if which and os.path.abspath(which) == text:
            return "PATH"
    return "path"


def status_text(path=None):
    """One line for the Run tab: ok + verification time, or the reason."""
    try:
        from OptiFEM.core import pv_vendor
        data = pv_vendor.read_config(path)
    except Exception as exc:
        return "ParaView: unknown (%s)" % exc
    status = data.get("in_snap_selftest") or {}
    if data.get("self_contained"):
        return "ParaView: ok (verified %s)" % (
            data.get("verified_at") or "unknown")
    if status.get("ok") is False:
        return "ParaView: unavailable inside FreeCAD: %s" % (
            status.get("reason") or "selftest failed")
    if status.get("reason"):
        return "ParaView: %s" % status["reason"]
    return "ParaView: not verified"


def in_snap_unavailable():
    """Reason string when paraview.json says the in-snap selftest failed."""
    if not _inside_freecad():
        return None
    try:
        from OptiFEM.core import pv_vendor
        status = pv_vendor.in_snap_status()
    except Exception:
        return None
    if status and status.get("ok") is False:
        return status.get("reason") or "in-snap selftest failed"
    return None


def probe(extra_bin=None, env_bin=None):
    """Time-bounded, offscreen probe of pvbatch/pvpython.

    Precedence: extra_bin (--paraview-bin) > PARAVIEW_BIN > discovery.
    --version gets 12 s, the offscreen PV_OK script probe gets up to 30 s,
    and the whole probe is capped at ~30 s. Only a script probe that exits 0
    and prints PV_OK makes ParaView usable. Every candidate gets an attempt
    record, including missing files (exists:false, not executed).
    """
    import time
    blocked = in_snap_unavailable()
    if blocked:
        return {"available": False, "binary": None, "kind": None,
                "version": None, "source": None, "probed": [],
                "reason": "ParaView unavailable inside FreeCAD: " + blocked,
                "attempts": [], "probe": None}
    if extra_bin:
        extra_bin = validate_binary(extra_bin)
    candidates_list = candidates(extra_bin=extra_bin, env_bin=env_bin)
    deadline = time.monotonic() + TOTAL_BUDGET
    probed = [str(candidate) for candidate in candidates_list]
    attempts = []
    timed_out = False
    for index, candidate in enumerate(candidates_list):
        exists = candidate.is_file()
        xok = exists and os.access(str(candidate), os.X_OK)
        if not xok:
            attempts.append(_attempt(candidate, exists, xok,
                                     reason=_blocked_reason(candidate, exists, xok)))
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            attempts.append(_attempt(candidate, exists, xok,
                                     reason="probe budget exhausted"))
            for rest in candidates_list[index + 1:]:
                rest_exists = rest.is_file()
                rest_xok = rest_exists and os.access(str(rest), os.X_OK)
                attempts.append(_attempt(rest, rest_exists, rest_xok,
                                         reason="not probed: budget exhausted"))
            break
        version = _version_probe(candidate, remaining,
                                 env=render_env(candidate))
        if version["timed_out"]:
            timed_out = True
            attempts.append(_attempt(candidate, exists, xok, version,
                                     reason="version probe timeout"))
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            attempts.append(_attempt(candidate, exists, xok, version,
                                     reason="probe budget exhausted"))
            break
        script = _script_probe(candidate, remaining,
                               env=render_env(candidate))
        reason = ("PV_OK" if script["ok"] else
                  ("script probe timeout" if script["timed_out"]
                   else "script probe failed (no PV_OK)"))
        attempts.append(_attempt(candidate, exists, xok, version, script, reason))
        if script["ok"]:
            for rest in candidates_list[index + 1:]:
                rest_exists = rest.is_file()
                rest_xok = rest_exists and os.access(str(rest), os.X_OK)
                attempts.append(_attempt(rest, rest_exists, rest_xok,
                                         reason="not probed: earlier candidate passed"))
            return {"available": True, "binary": str(candidate),
                    "kind": candidate.name, "version": version.get("version"),
                    "source": _source_for(candidate, extra_bin=extra_bin,
                                          env_bin=env_bin),
                    "probed": probed, "reason": None,
                    "probe": {"command": script["command"],
                              "returncode": script["returncode"],
                              "stderr_tail": script["stderr_tail"]},
                    "attempts": attempts}
        if script["timed_out"]:
            timed_out = True
    if not probed:
        reason = "no candidates"
    else:
        reason = ("probe timeout" if timed_out else
                  "no pvbatch/pvpython passed the offscreen PV_OK probe; tried %s"
                  % ", ".join(probed))
    return {"available": False, "binary": None, "kind": None, "version": None,
            "source": None, "probed": probed, "reason": reason,
            "attempts": attempts,
            "probe": attempts[-1] if attempts else None}


def _png_size(path):
    try:
        with open(path, "rb") as handle:
            header = handle.read(24)
    except OSError:
        return None
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", header[16:24])


MODEL_LABELS = ("baseline", "optimum")
FIELD_VARIANTS = (
    ("displacement_magnitude", "disp", "warped"),
    ("displacement_magnitude", "disp_undeformed", "undeformed"),
    ("von_mises_stress", "von_mises", "undeformed"),
    ("fos", "fos", "undeformed"),
)
FIELD_SLUGS = {"displacement_magnitude": "disp",
               "von_mises_stress": "von_mises",
               "fos": "fos"}
FOS_CLAMP = 10.0


def fos_value(yield_mpa, stress_mpa, clamp=FOS_CLAMP):
    """FOS = yield / von Mises, clamped for display (T-169)."""
    try:
        yield_mpa = float(yield_mpa)
        stress_mpa = float(stress_mpa)
    except (TypeError, ValueError):
        return None
    if yield_mpa <= 0:
        return None
    if stress_mpa <= 1e-6:
        return float(clamp)
    return min(float(clamp), yield_mpa / stress_mpa)


FOS_BAR_TITLE = "Factor of safety [-] (colour clamped at %g)"


def fos_bar_title(clamp=FOS_CLAMP):
    """T-250 (G-119): the FOS colour bar says that its range is a display
    clamp, not a result."""
    return FOS_BAR_TITLE % float(clamp)


def fos_annotation(fos, clamp=FOS_CLAMP):
    """T-250 (G-119): the FOS figure annotation of one model from its
    per-part FOS (core.materials.fos_by_part(), report.model_fos()): the
    minimum FOS with its part and material, never the display clamp.
    Returns {text, value, part, material, location} or None without a
    per-part minimum. location (for the marker) only when the recorded
    peak location belongs to that part."""
    low = (fos or {}).get("min") or {}
    value = low.get("fos")
    if value is None:
        return None
    part, material = low.get("part"), low.get("material")
    text = "min FOS %.3g: %s (%s)" % (float(value), part or "?", material or "?")
    if float(value) >= float(clamp):
        text += "; colour scale clamped at %g" % float(clamp)
    location = None
    where = (fos or {}).get("location") or {}
    if isinstance(where, dict) and where.get("part") == part and where.get("xyz"):
        location = [float(item) for item in where["xyz"]]
    return {"text": text, "value": float(value), "part": part, "material": material,
            "location": location}


def min_fos(yield_mpa, max_stress_mpa, clamp=FOS_CLAMP):
    """Minimum FOS over a model, from its peak stress."""
    return fos_value(yield_mpa, max_stress_mpa, clamp)


def render_models(vtu_paths, out_dir, meta=None, binary=None, timeout=900,
                  progress=None, cancel=None):
    """Render baseline/optimum x (disp, von Mises, FOS); {ok, models, ...}.

    vtu_paths: {"baseline": Path, "optimum": Path}; a missing baseline is
    reported in "missing" and the optimum renders alone. The first model's
    camera and scalar ranges are passed to the next model so the pair is
    directly comparable (T-169).
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = dict(meta or {})

    def _emit(stage, message="", done=False):
        if progress is not None:
            progress(stage, message, done)

    def _check_cancel():
        if cancel is not None and cancel.is_set():
            raise RenderCancelled("cancelled by the operator")
    _check_cancel()
    if binary is None:
        info = probe()
        if not info["available"]:
            return {"ok": False, "models": {}, "figures": {}, "missing": [],
                    "manifest": [], "error": info["reason"],
                    "probed": info["probed"]}
        binary = info["binary"]
    if not SCRIPT.is_file():
        return {"ok": False, "models": {}, "figures": {}, "manifest": [],
                "missing": [], "error": "render script missing: %s" % SCRIPT}
    env = render_env(binary)

    selftest_cmd = [str(binary), "--force-offscreen-rendering", str(SCRIPT),
                    "--selftest"]
    _emit("paraview", "renderer self-test")
    rc, out, err, timed_out, use = _bounded(selftest_cmd, min(timeout, 120),
                                            cancel=cancel, env=env)
    selftest = {"returncode": rc, "command": " ".join(use),
                "stderr_tail": _tail(err)}
    if timed_out or rc != 0 or "SELFTEST_OK" not in (out or ""):
        lines = (err or out or "").splitlines()
        print("pvbatch selftest failed (rc=%s):" % rc, file=sys.stderr)
        for line in lines[:20]:
            print(line, file=sys.stderr)
        message = "; ".join(lines[:20]) or "no SELFTEST_OK"
        return {"ok": False, "models": {}, "figures": {}, "manifest": [],
                "missing": [], "skipped": [], "selftest": selftest,
                "error": "pvbatch selftest failed: %s" % message,
                "problems": [message], "binary": str(binary)}

    models, figures, missing, problems, skipped = {}, {}, [], [], []
    warps = {}
    manifest = []
    ranges = dict(meta.get("ranges") or {})
    if not ranges:
        union = {}
        for label in MODEL_LABELS:
            path = vtu_paths.get(label)
            if not path or not Path(path).is_file():
                continue
            command = [str(binary), "--force-offscreen-rendering",
                       str(SCRIPT), "--ranges", str(path)]
            rc, out, err, timed_out, use = _bounded(command, min(timeout, 120),
                                                        cancel=cancel, env=env)
            for line in (out or "").splitlines():
                if not line.startswith("RANGES "):
                    continue
                try:
                    data = json.loads(line[len("RANGES "):])
                except ValueError:
                    continue
                for field, value in data.items():
                    low, high = float(value[0]), float(value[1])
                    if field in union:
                        union[field] = [min(union[field][0], low),
                                        max(union[field][1], high)]
                    else:
                        union[field] = [low, high]
        if union:
            ranges = union
    shared = {"camera": meta.get("camera"), "ranges": ranges or None,
              "warp_scale": meta.get("warp_scale")}
    for label in MODEL_LABELS:
        path = vtu_paths.get(label)
        if not path or not Path(path).is_file():
            missing.append(label)
            continue
        _check_cancel()
        _emit("render", label)
        model_meta = dict(meta, label=label.capitalize(),
                          camera=shared["camera"], ranges=shared["ranges"],
                          warp_scale=shared["warp_scale"],
                          fos_min=(meta.get("fos_min_by_model") or {}).get(label),
                          fos_bar_title=fos_bar_title())
        meta_path = out_dir / ("render_meta_%s.json" % label)
        meta_path.write_text(json.dumps(model_meta, indent=2), encoding="utf-8")
        command = [str(binary), "--force-offscreen-rendering",
                   str(SCRIPT), str(path), str(out_dir), label,
                   str(meta_path)]
        rc, out, err, timed_out, use = _bounded(command, timeout,
                                                 cancel=cancel, env=env)
        if timed_out or rc != 0:
            print("%s render failed (rc=%s):" % (label, rc), file=sys.stderr)
            for line in (err or "").splitlines()[:20]:
                print(line, file=sys.stderr)
        result = None
        for line in (out or "").splitlines():
            if line.startswith("RESULT "):
                try:
                    result = json.loads(line[len("RESULT "):])
                except ValueError:
                    result = None
        entry = {"returncode": rc, "command": " ".join(use),
                 "stderr_tail": _tail(err), "fields": {}, "figures": {},
                 "warp": None, "extra_fields": [],
                 "points_displaced": False, "planarity": None}
        if timed_out:
            written = [slug for _field, slug, _variant in FIELD_VARIANTS
                       if (out_dir / ("%s_%s.png" % (label, slug))).is_file()]
            if written:
                # PV_OK/figures were produced; the child only failed to exit.
                problems.append(
                    "%s: renderer did not exit cleanly; kept %d figure(s) "
                    "written before the timeout" % (label, len(written)))
            else:
                problems.append("%s: render timeout" % label)
                _emit("render", "%s timed out" % label, True)
                continue
        if result:
            entry["fields"] = result.get("fields") or {}
            entry["warp"] = result.get("warp")
            entry["extra_fields"] = result.get("extra_fields") or []
            entry["points_displaced"] = bool(result.get("points_displaced"))
            entry["planarity"] = result.get("planarity")
            if not shared["camera"] and result.get("camera"):
                shared["camera"] = result["camera"]
            if not shared["ranges"] and result.get("ranges"):
                shared["ranges"] = result["ranges"]
            warps[label] = result.get("warp") or {}
            if not shared["warp_scale"] and warps[label].get("scale"):
                shared["warp_scale"] = warps[label]["scale"]
        for field, slug, variant in FIELD_VARIANTS:
            detail = (entry["fields"].get(slug) or {})
            if detail.get("skipped"):
                skipped.append({"model": label, "field": field,
                                "variant": variant,
                                "reason": detail.get("reason")})
                continue
            if detail.get("error") and slug == "fos":
                skipped.append({"model": label, "field": field,
                                "variant": variant,
                                "reason": detail.get("error")})
                continue
            image = Path(detail.get("image") or
                         (out_dir / ("%s_%s.png" % (label, slug))))
            size = _png_size(image) if image.is_file() else None
            if size is None:
                problems.append("%s is missing or not a PNG" % image.name)
                continue
            if size[0] < MIN_WIDTH or size[1] < MIN_HEIGHT:
                problems.append("%s is %dx%d (need >=%dx%d)"
                                % (image.name, size[0], size[1],
                                   MIN_WIDTH, MIN_HEIGHT))
                continue
            entry["figures"][slug] = str(image)
            figures["%s_%s" % (label, slug)] = str(image)
            value = detail.get("value")
            location = detail.get("location")
            mode = "min" if field == "fos" else "max"
            item = {"model": label, "field": field, "variant": variant,
                    "image": str(image),
                    "max": value if mode == "max" else None,
                    "min": value if mode == "min" else None,
                    "value": value, "location": location,
                    "extremum": detail.get("extremum") or mode,
                    "unit": detail.get("unit"), "backend": "paraview",
                    "points_displaced": bool(entry.get("points_displaced"))}
            if detail.get("annotation"):
                # T-250 (G-119): the per-part minimum FOS the figure shows
                # (value/min above stay the display field's own minimum).
                item["annotation"] = detail["annotation"]
                item["fos_min"] = detail.get("fos_min")
            manifest.append(item)
        entry["extra_fields"] = entry.get("extra_fields") or []
        entry["clean_exit"] = not timed_out
        models[label] = entry
        _emit("render", "%s done" % label, True)
    note = None
    if missing:
        note = "%s VTU missing; rendered the remaining model(s) only." % (
            ", ".join(missing))
    extra_fields = sorted({name for entry in models.values()
                           for name in (entry.get("extra_fields") or [])})
    ok = bool(figures)
    error = None if ok else ("; ".join(problems) if problems else "nothing rendered")
    return {"ok": ok, "models": models, "figures": figures,
            "missing": missing, "manifest": manifest, "note": note,
            "skipped": skipped, "error": error, "problems": problems,
            "binary": str(binary), "warp": warps, "selftest": selftest,
            "camera": shared.get("camera"), "extra_fields": extra_fields}


ZONES_SCRIPT = Path(__file__).resolve().parent.parent / "resources" / "paraview_zones.py"


def render_zones(vtu_path, out_png, markers=None, binary=None, timeout=300):
    """T-247 (B-007): the singular zones excluded from M1, drawn on a model
    (core.stress_measure.write_zone_vtu) with the M1 location of each part.
    Returns {ok, image, error, command}."""
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    if binary is None:
        info = probe()
        if not info["available"]:
            return {"ok": False, "image": None, "error": info["reason"], "command": None}
        binary = info["binary"]
    if not ZONES_SCRIPT.is_file():
        return {"ok": False, "image": None, "command": None,
                "error": "render script missing: %s" % ZONES_SCRIPT}
    markers_path = out_png.with_suffix(".markers.json")
    markers_path.write_text(json.dumps(markers or [], indent=2), encoding="utf-8")
    command = [str(binary), "--force-offscreen-rendering", str(ZONES_SCRIPT),
               str(vtu_path), str(out_png), str(markers_path)]
    rc, out, err, timed_out, use = _bounded(command, timeout, env=render_env(binary))
    size = _png_size(out_png) if out_png.is_file() else None
    ok = bool(size) and not timed_out and "ZONES_OK" in (out or "")
    return {"ok": ok, "image": str(out_png) if ok else None, "command": " ".join(use),
            "returncode": rc,
            "error": None if ok else ("timeout" if timed_out else _tail(err or out))}


def render(vtu_path, out_dir, binary=None, timeout=600):
    """Legacy optimum-only adapter; prefer render_models for both models."""
    result = render_models({"optimum": vtu_path}, out_dir, meta={},
                           binary=binary, timeout=timeout)
    figures = result.get("figures") or {}
    legacy = {}
    if figures.get("optimum_disp"):
        legacy["paraview_displacement"] = figures["optimum_disp"]
    if figures.get("optimum_von_mises"):
        legacy["paraview_von_mises"] = figures["optimum_von_mises"]
    if result.get("ok") and len(legacy) == len(FIGURE_NAMES):
        return {"ok": True, "figures": legacy, "error": None,
                "command": (result.get("models", {}).get("optimum") or {}).get("command"),
                "returncode": (result.get("models", {}).get("optimum") or {}).get("returncode")}
    return {"ok": False, "figures": legacy,
            "error": result.get("error") or "render failed",
            "command": (result.get("models", {}).get("optimum") or {}).get("command"),
            "returncode": (result.get("models", {}).get("optimum") or {}).get("returncode")}


__all__ = ["probe", "render", "render_models", "render_zones", "candidates", "validate_binary",
           "probe_env", "render_env", "probe_script_dir", "fos_value",
           "min_fos", "fos_annotation", "fos_bar_title", "FIGURE_NAMES", "FIELD_SLUGS", "MODEL_LABELS",
           "MIN_WIDTH", "MIN_HEIGHT"]
