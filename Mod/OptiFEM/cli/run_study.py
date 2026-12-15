#!/usr/bin/env python3
"""S4 batch runner: parameter space, queue, worker pool, resume, detached campaigns."""

import argparse
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Mod/OptiFEM/cli/run_study.py -> ROOT is this directory; ADDON is the OptiFEM
# package and MOD its parent, which must be on sys.path for "import OptiFEM".
ROOT = Path(__file__).resolve().parent
ADDON = ROOT.parent
MOD = ADDON.parent
for _path in (str(MOD), str(ADDON)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from OptiFEM.core import mesh_settings, runner, study_db  # noqa: E402
    from OptiFEM.core import childenv, result_signature  # noqa: E402
except ImportError as _exc:
    if "FreeCAD" in str(_exc):
        sys.stderr.write(
            "run_study: FreeCAD is not importable here; "
            "run this via ./runner/optifem-run\n")
        raise SystemExit(3)
    raise
try:  # the addon copy ships beside this script (installed layout)
    from OptiFEM.cli.childcmd import python_child  # noqa: E402
except ImportError:  # dev tree without the packaged copy
    from runner.childcmd import python_child  # noqa: E402

STALE_SECONDS = 300

from OptiFEM.core import fasteners  # noqa: E402  (T-255: study.json bolts validation)


def _iso(ts=None):
    return datetime.fromtimestamp(ts or time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _campaign_dir(workdir):
    return Path(workdir) / "campaign"


def _manifest_path(workdir):
    return _campaign_dir(workdir) / "manifest.json"


def _lock_path(workdir):
    return _campaign_dir(workdir) / "lock.json"


def _read_lock(workdir):
    path = _lock_path(workdir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_lock(workdir, payload):
    _campaign_dir(workdir).mkdir(parents=True, exist_ok=True)
    path = _lock_path(workdir)
    text = json.dumps(payload, indent=2) + chr(10)
    handle = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        os.write(handle, text.encode("utf-8"))
    finally:
        os.close(handle)
    return payload


def _update_lock_pid(workdir, token, pid):
    path = _lock_path(workdir)
    existing = _read_lock(workdir)
    if not existing or existing.get("token") != token:
        return False
    existing["pid"] = int(pid)
    temp = str(path) + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(existing, indent=2) + chr(10))
    os.replace(temp, path)
    return True


def _release_lock(workdir, token):
    existing = _read_lock(workdir)
    if existing and existing.get("token") == token:
        try:
            _lock_path(workdir).unlink()
        except OSError:
            pass


def _exit_path(workdir):
    return _campaign_dir(workdir) / "exit.json"


def _read_exit(workdir):
    path = _exit_path(workdir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


# T-225: refusal reasons the Run tab shows as 'refused: <reason>'.
REFUSAL_CODES = (
    ("X001", ("memory", "memavailable", "does not fit", "needs ~")),
    ("X002", ("computed with mesh", "stale mesh", "re-run required")),
    ("X004", ("locked", "lock from dead pid", "running rows without a manifest")),
    ("X003", ("cannot start", "missing", "no active parameters", "not found",
              "invalid", "binding", "material")),
)


def refusal_code(text):
    """X001 memory, X002 stale mesh, X004 lock, X003 inputs (default)."""
    low = str(text or "").lower()
    for code, needles in REFUSAL_CODES:
        if any(needle in low for needle in needles):
            return code
    return "X003"


def _first_line(text):
    for line in str(text or "").splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _record_exit(workdir, error, state="failed", stage=None, code=None,
                 exit_code=None):
    """T-205: an early exit leaves a failed record, not a stale lock.

    T-225: every refusal or failure of a stage writes one explicit record
    {state: refused|failed|stopped, reason, stage, code} so the Run tab never
    has to parse run.log to tell 'refused' from 'complete'.
    """
    if not workdir:
        return None
    reason = _first_line(error)
    if state == "refused" and code is None:
        code = refusal_code(error)
    record = {"state": state, "error": str(error), "reason": reason,
              "stage": stage, "code": code, "pid": os.getpid(),
              "exit_code": exit_code, "finished_at": _iso(),
              "finished_epoch": time.time()}
    try:
        _campaign_dir(workdir).mkdir(parents=True, exist_ok=True)
        _exit_path(workdir).write_text(json.dumps(record, indent=2) + chr(10),
                                       encoding="utf-8")
    except OSError:
        return None
    return record


_STAGE = {"token": None, "stage": None}
# T-227: the validated --threads-per-worker of this invocation (stage.json).
_THREADS = {}
# T-239: 'auto' workers/threads of this invocation (offload runner): workers
# start at cores - 2 and the memory guard lowers them per phase; threads are
# floor((cores - 2) / concurrent samples) at each launch.
_AUTO = {"workers": False, "threads": False}


def _int_or_auto(text):
    if str(text).strip().lower() == "auto":
        return "auto"
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a whole number or 'auto'")


def _read_stage(workdir):
    try:
        payload = json.loads(_stage_path(workdir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _stage_path(workdir):
    return _campaign_dir(workdir) / "stage.json"


def _record_stage(workdir, stage, argv=None, timeout=None, resume=False):
    """T-225 run metadata: which stage started, with which timeout and why."""
    if not workdir:
        return None
    seconds, source = timeout if timeout else (None, None)
    # T-226: the stage token ties this stage's progress files to it.
    token = uuid.uuid4().hex
    _STAGE.update({"token": token, "stage": stage})
    record = {"stage": stage, "pid": os.getpid(), "started_at": _iso(),
              "started_epoch": time.time(), "argv": list(argv or []),
              "resume": bool(resume), "timeout_s": seconds,
              "timeout_source": source, "token": token}
    if _THREADS:
        record["threads"] = dict(_THREADS)
    try:
        _campaign_dir(workdir).mkdir(parents=True, exist_ok=True)
        _stage_path(workdir).write_text(json.dumps(record, indent=2) + chr(10),
                                        encoding="utf-8")
    except OSError:
        return None
    if seconds is not None:
        print("run_study: %s: timeout per sample %d s (source: %s)"
              % (stage, seconds, source), file=sys.stderr, flush=True)
    return record


def _clear_exit(workdir):
    try:
        _exit_path(workdir).unlink()
    except OSError:
        pass


def _acquire_lock(workdir, study_db, resume=False, force=False, adopt=None):
    """O_EXCL workdir lock every launch path must satisfy."""
    if adopt:
        existing = _read_lock(workdir)
        if existing and existing.get("token") == adopt:
            return existing
    existing = _read_lock(workdir)
    if existing:
        owner = int(existing.get("pid", 0))
        if _pid_alive(owner) and not force:
            raise SystemExit("workdir locked by pid %d (%s)"
                             % (owner, _lock_path(workdir)))
        if not _pid_alive(owner) and not (resume or force):
            raise SystemExit("stale lock from dead pid %d; use --resume or --force"
                             % owner)
        try:
            _lock_path(workdir).unlink()
        except OSError:
            pass
    counts, _last = _db_state(workdir)
    if (counts.get("running", 0) > 0 and _read_manifest(workdir) is None
            and not (resume or force)):
        raise SystemExit("study.db has %d running rows without a manifest; "
                         "use --resume or --force" % counts["running"])
    payload = {"pid": os.getpid(), "pgid": os.getpgid(0), "workdir": str(workdir),
               "study_db": str(study_db), "started_at": _iso(),
               "token": uuid.uuid4().hex}
    try:
        return _write_lock(workdir, payload)
    except FileExistsError:
        raise SystemExit("workdir is locked (%s)" % _lock_path(workdir))


def _read_manifest(workdir):
    path = _manifest_path(workdir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _pid_alive(pid):
    """True for a running process. T-253: a zombie (exited, not yet reaped)
    is dead: a stopped campaign whose parent never reaps it (a container's
    PID 1 that is not an init, or any non-waiting launcher) must not keep the
    workdir lock, or --resume after --stop is refused as 'locked'."""
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return not _zombie(pid)


def _db_state(workdir):
    db = Path(workdir) / "study.db"
    counts = {key: 0 for key in ("pending", "running", "done", "failed", "skipped")}
    if not db.is_file():
        counts["total"] = 0
        return counts, None
    try:
        con = study_db.connect_readonly(db)
    except sqlite3.Error:
        counts["total"] = 0
        return counts, None
    con.row_factory = sqlite3.Row
    try:
        for row in con.execute("select status, count(*) c from runs group by status"):
            counts[row["status"]] = row["c"]
        last = con.execute("select max(coalesce(finished_at, started_at, '')) from runs").fetchone()[0]
    except sqlite3.Error:
        # A freshly created WAL database has no schema yet; status must not crash.
        counts = {key: 0 for key in ("pending", "running", "done", "failed", "skipped")}
        last = None
    finally:
        con.close()
    counts["total"] = sum(counts.values())
    return counts, last


def _clear_stop_flag(workdir):
    """A new launch in this workdir starts without the previous Stop."""
    runner.clear_stop_flags(workdir)


def _stopped_by_user(workdir, alive):
    """T-223: a dead campaign with a stop flag is 'stopped', not stalled."""
    return (not alive) and runner.stop_flag_path(workdir).is_file()


# T-228 (G-109): every state --status can return. 'done' is returned once
# the stage process has exited and its progress file says finished, so a
# caller must treat it as terminal like the others (gui/run_tab.TERMINAL_STATES);
# a refusal is state 'failed' with exit_state 'refused'.
STATUS_STATES = ("running", "done", "stalled", "failed", "stopped")


def _status_payload(workdir):
    """--status payload; payload['state'] is one of STATUS_STATES."""
    payload = _status_payload_raw(workdir)
    if (payload.get("state") in ("stalled", "failed", "running")
            and _stopped_by_user(workdir, payload.get("alive"))):
        payload["state"] = "stopped"
        payload["stop_flag"] = str(runner.stop_flag_path(workdir))
    return payload


PROGRESS_GLOBS = ("campaign/progress.json", "*/campaign/progress.json",
                  "*/*/campaign/progress.json")


def _progress_files(workdir):
    """Every progress file whose stage ran with --workdir == workdir."""
    workdir = Path(workdir).resolve()
    found = []
    for pattern in PROGRESS_GLOBS:
        for path in sorted(workdir.glob(pattern)):
            payload = runner.read_progress(path)
            if payload is None:
                continue
            try:
                root = Path(payload.get("root") or "").resolve()
            except OSError:
                continue
            if root != workdir:
                continue  # a pilot-<token> run below the workdir is its own
            found.append(payload)
    return found


def _stage_progress(workdir, stage=None):
    """(active progress, all progress files of the current stage) (T-226).

    The current stage is stage.json's token; without one, the newest
    progress files that started at or after the stage start."""
    items = _progress_files(workdir)
    if not items:
        return None, []
    token = (stage or {}).get("token")
    mine = [item for item in items if token and item.get("token") == token]
    if not mine and stage and stage.get("started_epoch"):
        start = float(stage["started_epoch"]) - 1.0
        mine = [item for item in items
                if float(item.get("started_epoch") or 0) >= start]
    if not mine and (not stage or stage.get("resume")):
        # A resumed stage shows the stopped run's counts until its own
        # progress file is written (finished samples count as done).
        newest = max(items, key=lambda item: float(item.get("started_epoch") or 0))
        mine = [item for item in items if item.get("token") == newest.get("token")]
    if not mine:
        return None, []
    mine.sort(key=lambda item: float(item.get("started_epoch") or 0))
    running = [item for item in mine if item.get("state") == "running"]
    active = running[-1] if running else mine[-1]
    return active, mine


def _orders_of(items):
    """T-230: requested vs actual element order of the samples planned by
    these progress files (core.mesh_advisor.order_outcome), or None."""
    from OptiFEM.core import mesh_advisor
    results = []
    seen = set()
    for item in items or []:
        store = item.get("store")
        if not store:
            continue
        names = item.get("variants") or {}
        for value in item.get("hashes") or []:
            # T-233: a re-run at another mesh/inputs has its own folder.
            name = names.get(value) or str(value)[:16]
            path = Path(store) / "variants" / name / "run" / "result.json"
            if str(path) in seen or not path.is_file():
                continue
            seen.add(str(path))
            try:
                results.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
    return mesh_advisor.order_outcome(results)


def _run_orders(workdir):
    """Order outcome of the current stage of workdir; never raises."""
    try:
        _active, items = _stage_progress(Path(workdir), _read_stage(Path(workdir)))
        return _orders_of(items)
    except Exception:
        return None


def _warn_orders(orders, workdir=None):
    """Print the order warning (stderr goes to run.log) and return it."""
    warning = (orders or {}).get("warning")
    if warning:
        print("run_study: WARNING mesh: %s" % warning, file=sys.stderr)
    return warning


def _phase_rows(active, items):
    """Per-phase counts of an optimize (planned phases first, then actual)."""
    plan = active.get("plan") or []
    latest = {}
    for item in items:
        key = item.get("plan_id") or runner.phase_of(item.get("store") or "")
        latest[key] = item
    rows = []
    for entry in plan or [{"id": active.get("plan_id") or active.get("phase"),
                           "phase": active.get("phase"),
                           "total": active.get("total"),
                           "workers": active.get("workers"), "scale": 1.0}]:
        item = latest.get(entry.get("id"))
        row = {"id": entry.get("id"), "phase": entry.get("phase"),
               "total": int(entry.get("total") or 0),
               "workers": int(entry.get("workers") or 1),
               "scale": float(entry.get("scale") or 1.0),
               "done": 0, "failed": 0, "state": "planned"}
        if item is not None:
            finished = (int(item.get("done") or 0) + int(item.get("failed") or 0)
                        + int(item.get("skipped") or 0))
            row.update(total=int(item.get("total") or row["total"]),
                       workers=int(item.get("workers") or row["workers"]),
                       done=int(item.get("done") or 0),
                       failed=int(item.get("failed") or 0),
                       finished=finished, state=item.get("state"))
        rows.append(row)
    return rows


def _store_counts(workdir):
    """Counts of every study.db under the workdir, one entry per store, so a
    store holding rows of several runs is visible as such (T-226).

    T-229 (G-110): this is the --status overview of the whole folder, so it
    lists every live store (pilots included) by design; history/ archives are
    skipped and an unreadable store counts as empty (status_counts never
    raises). Export does not use it: export reads export_scope() only."""
    workdir = Path(workdir)
    stores = []
    paths = [workdir / "study.db"] + sorted(workdir.glob("*/study.db")) + \
        sorted(workdir.glob("*/*/study.db"))
    for path in paths:
        if not path.is_file() or "history" in path.relative_to(workdir).parts:
            continue
        counts = study_db.status_counts(path)
        if not counts.get("total"):
            continue
        progress = runner.read_progress(path.parent)
        entry = {"store": str(path.parent.relative_to(workdir)) or ".",
                 "counts": counts, "progress": bool(progress)}
        if progress:
            planned = set(progress.get("hashes") or [])
            entry["this_run_total"] = int(progress.get("total") or 0)
            entry["other_rows"] = max(0, counts["total"] - len(planned))
            entry["mesh"] = progress.get("mesh")
            entry["token"] = progress.get("token")
        stores.append(entry)
    return stores


def _requested_samples(stage):
    argv = list((stage or {}).get("argv") or [])
    for flag in ("--optimize-samples", "--samples", "--n"):
        if flag in argv:
            try:
                return int(argv[argv.index(flag) + 1])
            except (IndexError, ValueError):
                return None
    return None


def _status_payload_raw(workdir):
    """--status (T-226): the live progress file of the current stage wins;
    without one, the manifest/lock + DB counts of this run."""
    workdir = Path(workdir)
    stage = _read_stage(workdir)
    active, items = _stage_progress(workdir, stage)
    stage_alive = bool(stage) and _pid_alive(stage.get("pid"))
    ended = _read_exit(workdir)
    if stage_alive and ended and float(ended.get("finished_epoch") or 0) >= float(
            stage.get("started_epoch") or 0) - 1.0:
        stage_alive = False  # the stage wrote its exit record: it is over
    stage_ended = bool(stage) and not stage_alive and bool(ended)
    try:
        base = _legacy_status_payload(workdir, stage)
    except SystemExit:
        if active is None and not stage_alive:
            raise
        base = None
    payload = dict(base or {"workdir": str(workdir),
                            "disk_free": runner.free_disk_bytes(workdir)})
    if stage:
        payload["stage"] = payload.get("stage") or stage.get("stage")
        payload["stage_token"] = stage.get("token")
    payload["stores"] = _store_counts(workdir)
    now = time.time()
    elapsed = (now - float(stage["started_epoch"])) if stage and stage.get(
        "started_epoch") else payload.get("elapsed_s", 0.0)
    if active is None:
        if stage_alive and (base is None or base.get("state") != "running"):
            # optimize before its first progress file, export, report: alive
            # and working, with no fraction to show.
            payload.update(state="running", pid=stage.get("pid"), alive=True,
                           elapsed_s=round(elapsed, 1), eta_s=None,
                           indeterminate=True, phase=stage.get("stage"),
                           progress_age_s=0.0)
            for key in ("done", "failed", "skipped", "running", "pending", "total"):
                payload.setdefault(key, 0)
            if stage.get("stage") in ("export", "report"):
                payload.update({key: 0 for key in ("done", "failed", "skipped",
                                                   "running", "pending", "total")})
        return payload
    view = runner.progress_view(active)
    pid = active.get("pid")
    alive = (_pid_alive(pid) and not (stage_ended and pid == stage.get("pid"))) \
        or (stage_alive and stage.get("pid") == pid)
    finished_states = ("finished", "stopped")
    if alive and active.get("state") in finished_states and stage_alive:
        # Between two optimize phases (fit, NSGA): the stage is still running.
        state = "running"
    elif alive:
        state = ("stalled" if view["heartbeat_age_s"] > STALE_SECONDS
                 else "running")
    else:
        state = (base or {}).get("state") or "stalled"
        if state == "running":
            state = "stalled"
        exit_record = _read_exit(workdir)
        if base is None and exit_record and float(
                exit_record.get("finished_epoch") or 0) >= float(
                    (stage or {}).get("started_epoch") or 0) - 1.0:
            state = {"stopped": "stopped", "refused": "failed"}.get(
                exit_record.get("state"), "failed")
            payload.update(error=exit_record.get("error"),
                           exit_state=exit_record.get("state"),
                           reason=exit_record.get("reason"),
                           code=exit_record.get("code"))
        elif active.get("state") == "finished" and state in ("stalled",):
            finished = view["done"] + view["failed"] + view["skipped"]
            state = "done" if finished >= view["total"] else "stalled"
    payload.update({
        "state": state, "pid": pid, "alive": alive,
        "done": view["done"], "failed": view["failed"],
        "skipped": view["skipped"], "running": view["running"],
        "pending": view["pending"], "total": view["total"],
        "reused": view["reused"], "ignored": view.get("ignored", 0),
        "reuse_text": view.get("reuse_text"), "workers": view["workers"],
        "phase": view["phase"], "mesh": view["mesh"],
        "elapsed_s": round(float(elapsed or 0.0), 1),
        "eta_s": view["eta_s"] if state == "running" else None,
        "progress_age_s": view["progress_age_s"],
        "heartbeat_age_s": view["heartbeat_age_s"],
        "indeterminate": False})
    if not alive and view["running"]:
        # The process was killed (Stop) before it could close its progress
        # file: its running samples are pending again (resumable).
        payload["pending"] = view["pending"] + view["running"]
        payload["running"] = 0
        view = dict(view, pending=payload["pending"], running=0)
    progress = dict(view)
    if state != "running":
        progress.update(eta_s=None, eta_low_s=None, eta_high_s=None,
                        eta_reason="stage not running")
    if active.get("stage") in ("optimize", "convergence"):
        rows = _phase_rows(active, items)
        progress["phases"] = rows
        overall = runner.overall_fraction(
            [dict(row, done=row.get("finished", row["done"] + row["failed"]))
             for row in rows])
        progress["overall"] = round(overall, 4)
    else:
        total = view["total"] or 0
        progress["overall"] = round(
            (view["done"] + view["failed"] + view["skipped"]) / float(total), 4) \
            if total else 0.0
    payload["progress"] = progress
    orders = _orders_of(items)
    if orders:
        payload["mesh_orders"] = orders
    return payload


def _run_counts(workdir, stage=None):
    """DB counts of THIS run when there is no progress file (T-226): a store
    holding more rows than this stage requested is filtered to the rows
    pending/running or finished since the stage started."""
    counts, _last = _db_state(workdir)
    wanted = _requested_samples(stage)
    if (stage and stage.get("started_epoch") and wanted and not stage.get("resume")
            and counts.get("total", 0) > wanted):
        filtered = study_db.status_counts(
            Path(workdir) / "study.db", since=_iso(float(stage["started_epoch"])))
        filtered["scope"] = "rows of this run (since %s)" % stage.get("started_at")
        return filtered
    return counts


def _legacy_status_payload(workdir, stage=None):
    manifest = _read_manifest(workdir)
    if manifest is None:
        lock = _read_lock(workdir)
        exit_record = _read_exit(workdir)
        if lock is None and exit_record:
            counts = _run_counts(workdir, stage)
            return {"state": ("stopped" if exit_record.get("state") == "stopped"
                              else "failed"),
                    "error": exit_record.get("error"),
                    "exit_state": exit_record.get("state", "failed"),
                    "reason": exit_record.get("reason"),
                    "code": exit_record.get("code"),
                    "stage": exit_record.get("stage"),
                    "pid": exit_record.get("pid"), "alive": False,
                    "done": counts["done"], "failed": counts["failed"],
                    "skipped": counts["skipped"], "running": counts["running"],
                    "pending": counts["pending"], "total": counts["total"],
                    "finished_at": exit_record.get("finished_at"),
                    "elapsed_s": 0.0, "eta_s": None, "progress_age_s": 0.0,
                    "disk_free": runner.free_disk_bytes(workdir),
                    "workdir": str(workdir), "exit": str(_exit_path(workdir))}
        if lock is None and runner.stop_flag_path(workdir).is_file():
            counts = _run_counts(workdir, stage)
            return {"state": "stopped", "pid": None, "alive": False,
                    "done": counts["done"], "failed": counts["failed"],
                    "skipped": counts["skipped"], "running": counts["running"],
                    "pending": counts["pending"], "total": counts["total"],
                    "elapsed_s": 0.0, "eta_s": None, "progress_age_s": 0.0,
                    "disk_free": runner.free_disk_bytes(workdir),
                    "workdir": str(workdir)}
        if lock is None:
            raise SystemExit("no campaign manifest in %s" % workdir)
        counts = _run_counts(workdir, stage)
        alive = _pid_alive(lock.get("pid"))
        return {"state": "running" if alive else "stalled", "pid": lock.get("pid"),
                "alive": alive, "done": counts["done"], "failed": counts["failed"],
                "skipped": counts["skipped"], "running": counts["running"],
                "pending": counts["pending"], "total": counts["total"],
                "elapsed_s": 0.0, "eta_s": None, "progress_age_s": 0.0,
                "disk_free": runner.free_disk_bytes(workdir),
                "workdir": str(workdir), "lock": str(_lock_path(workdir))}
    counts = _run_counts(workdir, stage)
    db_path = Path(workdir) / "study.db"
    alive = _pid_alive(manifest.get("pid"))
    now = time.time()
    elapsed = now - float(manifest.get("started_epoch", now))
    total = counts["total"]
    done, failed, skipped = counts["done"], counts["failed"], counts["skipped"]
    running = counts["running"]
    stamps = [p.stat().st_mtime for p in (db_path, Path(str(db_path) + "-wal"),
                                            Path(str(db_path) + "-shm")) if p.is_file()]
    progress_age = (now - max(stamps)) if stamps else elapsed
    stalled = (not alive) or (running > 0 and progress_age > STALE_SECONDS)
    finished = total > 0 and (done + failed + skipped) >= total
    state = "done" if finished else ("stalled" if stalled else "running")
    exit_record = _read_exit(workdir) if state == "stalled" and not alive else None
    error = None
    if (exit_record and exit_record.get("state", "failed") == "failed"
            and float(exit_record.get("finished_epoch") or 0) >= float(
                manifest.get("started_epoch") or 0)):
        # The campaign process exited early and said why (T-205).
        state, error = "failed", exit_record.get("error")
    eta = None
    if state == "running" and done > 0:
        rate = (done + failed + skipped) / elapsed if elapsed > 0 else 0
        eta = (total - (done + failed + skipped)) / rate if rate > 0 else None
    return {"state": state, "pid": manifest.get("pid"), "alive": alive,
            "done": done, "failed": failed, "skipped": skipped, "running": running,
            "pending": counts["pending"], "total": total,
            "elapsed_s": round(elapsed, 1), "eta_s": round(eta, 1) if eta else None,
            "progress_age_s": round(progress_age, 1),
            "disk_free": runner.free_disk_bytes(workdir),
            "workdir": str(workdir), "manifest": str(_manifest_path(workdir)),
            **({"error": error} if state == "failed" else {})}


SCAN_COMMANDS = ("FreeCADCmd", "freecadcmd", "freecad.cmd", "python", "ccx",
                 "gmsh")
STOP_GRACE_S = 3.0
STOP_RESCAN_S = 5.0


def _cmdline(pid):
    try:
        raw = Path("/proc/%d/cmdline" % int(pid)).read_bytes()
    except (OSError, ValueError):
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _comm(pid):
    try:
        return Path("/proc/%d/comm" % int(pid)).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def _ancestors(pid):
    chain = []
    current = int(pid)
    for _ in range(64):
        try:
            stat = Path("/proc/%d/stat" % current).read_text(encoding="ascii",
                                                              errors="replace")
            parent = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            break
        if parent <= 1 or parent in chain:
            break
        chain.append(parent)
        current = parent
    return chain


def _owned_by_me(pid):
    try:
        return os.stat("/proc/%d" % int(pid)).st_uid == os.getuid()
    except OSError:
        return False


def _refers_to(args, root):
    """Does a cmdline reference root (a job file or variant dir inside it)?

    root must end at a path boundary: a separator, a quote (the launcher
    passes argv as JSON inside FreeCADCmd -c), whitespace or the end, so
    /x/run never matches /x/run-test.
    """
    import re
    pattern = re.compile(re.escape(root) + r"""(?=$|[/'"\s,\]])""")
    return any(pattern.search(arg) for arg in args)


def _protected(pid, exclude):
    """Never touched: this --stop/--status process and its ancestors, other
    users' processes, and a FreeCAD GUI."""
    if pid in exclude or not _owned_by_me(pid):
        return True
    if _comm(pid) == "FreeCAD":
        return True
    args = _cmdline(pid)
    joined = " ".join(args)
    return ('"--stop"' in joined or '"--status"' in joined
            or "--stop" in args or "--status" in args)


def _campaign_pids(workdir, exclude):
    """(targets, reasons): every process this workdir's campaign started.

    Sources: the manifest, lock.json and run_ui.json pids of the workdir and
    every run directory below it (pilot-*, doe, verify, ...), each recorded
    worker pid/pgid (campaign/workers.jsonl), and a /proc scan for processes
    whose cwd is inside the workdir or whose cmdline references it.
    """
    root = str(Path(workdir).resolve())
    targets = {}

    def add(pid, reason):
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return
        if (pid <= 1 or _protected(pid, exclude) or not _pid_alive(pid)
                or _zombie(pid)):
            return
        targets.setdefault(pid, reason)

    base = Path(root)
    dirs = [base] + [path for path in base.glob("*") if path.is_dir()] + [
        path for path in base.glob("*/*") if path.is_dir()
        and path.parent.name != "variants" and path.name != "variants"]
    for directory in dirs:
        manifest_path = directory / "campaign" / "manifest.json"
        for record_path, label in ((manifest_path, "manifest"),
                                   (directory / "campaign" / "lock.json", "lock"),
                                   (directory / "run_ui.json", "run_ui")):
            if not record_path.is_file():
                continue
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            pid = record.get("pid")
            if pid and _pid_alive(pid):
                args = _cmdline(pid)
                # A recycled pid must still look like ours.
                if args and _refers_to(args, root):
                    add(pid, "%s %s" % (label, record_path))
        for entry in runner.read_workers(directory):
            for key in ("pid", "pgid"):
                pid = entry.get(key)
                if pid and _pid_alive(pid):
                    args = _cmdline(pid)
                    if args and (_refers_to(args, root)
                                 or str(entry.get("job") or "\0") in " ".join(args)):
                        add(pid, "worker %s" % directory)
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in targets or pid in exclude:
            continue
        if not _comm(pid).startswith(SCAN_COMMANDS):
            # The scan only matches solver/worker processes, never a shell
            # or editor that happens to sit in (or name) the workdir.
            continue
        try:
            cwd = os.readlink(str(entry / "cwd"))
        except OSError:
            cwd = ""
        if cwd == root or cwd.startswith(root + os.sep):
            add(pid, "cwd %s" % cwd)
            continue
        if _refers_to(_cmdline(pid), root):
            add(pid, "cmdline")
    # Every descendant of a target (ccx runs in its own session).
    for pid in list(targets):
        for child in runner.descendants(pid):
            add(child, "child of %d" % pid)
    return targets


def _signal(pid, sig):
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    sent = False
    if pgid and pgid == pid:
        try:
            os.killpg(pgid, sig)
            sent = True
        except OSError:
            pass
    try:
        os.kill(pid, sig)
        sent = True
    except OSError:
        pass
    return sent


def _stop(workdir, grace=STOP_GRACE_S, rescan=STOP_RESCAN_S):
    """Stop everything a workdir's campaign started; final, never respawns.

    1. write <workdir>/campaign/stop.flag (the campaign loop checks it before
       every new sample);
    2. SIGTERM every campaign process, recorded worker group and descendant,
       SIGKILL after `grace` seconds;
    3. re-scan until nothing is left (or `rescan` seconds pass).
    Returns {"killed": [...], "remaining": [...], "stop_flag": path}.
    """
    workdir = Path(workdir).resolve()
    flag = runner.write_stop_flag(workdir)
    exclude = {os.getpid()} | set(_ancestors(os.getpid()))
    killed = []
    remaining = []
    deadline = time.time() + max(0.0, float(grace)) + max(0.0, float(rescan))
    first = True
    while True:
        targets = _campaign_pids(workdir, exclude)
        if not targets:
            remaining = []
            if not first or time.time() >= deadline:
                break
            # One quiet re-check: a sample may have been spawning.
            first = False
            time.sleep(0.5)
            continue
        first = False
        for pid in targets:
            _signal(pid, signal.SIGTERM)
        until = time.time() + float(grace)
        while time.time() < until and any(_pid_alive(pid) for pid in targets):
            time.sleep(0.1)
        for pid in targets:
            if _pid_alive(pid):
                _signal(pid, signal.SIGKILL)
        time.sleep(0.2)
        for pid in targets:
            if pid not in killed:
                killed.append(pid)
        remaining = sorted(pid for pid in targets if _pid_alive(pid)
                           and not _zombie(pid))
        if time.time() >= deadline:
            break
    remaining = sorted(set(remaining) | set(_campaign_pids(workdir, exclude)))
    remaining = [pid for pid in remaining if not _zombie(pid)]
    # T-229 (G-110): Stop must return the 'running' rows of whatever stage
    # was killed (pilot, doe, infill, verify, their fallback stores), so it
    # scans every live store, never the history/ archives; a store it cannot
    # open is skipped.
    live = [workdir / "study.db"] + list(workdir.glob("*/study.db")) + [
        path for path in workdir.glob("*/*/study.db")
        if "history" not in path.relative_to(workdir).parts]
    for db_path in live:
        if db_path.is_file():
            try:
                store = study_db.RunStore(db_path)
                store.reset_running()
                store.close()
            except Exception:
                pass
    for directory in [workdir] + [path for path in workdir.glob("*") if path.is_dir()]:
        lock = _read_lock(directory)
        if lock and not _pid_alive(lock.get("pid", 0)):
            _release_lock(directory, lock.get("token"))
        manifest = _read_manifest(directory)
        if manifest is not None:
            manifest["state"] = "stopped"
            manifest["stopped_at"] = _iso()
            manifest["stop_pids"] = sorted(killed)
            try:
                _manifest_path(directory).write_text(
                    json.dumps(manifest, indent=2) + chr(10), encoding="utf-8")
            except OSError:
                pass
    return {"killed": sorted(killed), "remaining": remaining, "stop_flag": str(flag)}


def _zombie(pid):
    try:
        stat = Path("/proc/%d/stat" % int(pid)).read_text(encoding="ascii",
                                                          errors="replace")
        return stat.rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError, ValueError):
        return False


def _detach_command(args, workdir):
    """Exact child argv; every launch-affecting parent flag must be forwarded."""
    command = python_child(ROOT / "run_study.py",
                           "--study", str(Path(args.study).resolve()),
                           "--samples", str(args.samples), "--workers", str(args.workers),
                           "--seed", str(args.seed), "--workdir", str(workdir))
    if args.resume:
        command.append("--resume")
    if args.keep_bulk is not None:
        command += ["--keep-bulk", str(args.keep_bulk)]
    if args.stub_script:
        command += ["--stub-script", args.stub_script]
    if getattr(args, "mesh_size", None) is not None:
        command += ["--mesh-size", repr(float(args.mesh_size))]
    if getattr(args, "mesh_order", None) is not None:
        command += ["--mesh-order", str(int(args.mesh_order))]
    if getattr(args, "allow_memory_overcommit", False):
        command.append("--allow-memory-overcommit")
    threads = getattr(args, "threads_per_worker", None)
    if threads is not None and int(threads) != 1:
        command += ["--threads-per-worker", str(int(threads))]
    return command


def _detach(args):
    workdir = Path(args.workdir or (Path(args.study).parent / "s4-run")).resolve()
    campaign = _campaign_dir(workdir)
    campaign.mkdir(parents=True, exist_ok=True)
    lock = _acquire_lock(workdir, workdir / "study.db",
                         resume=args.resume, force=args.force)
    _clear_stop_flag(workdir)
    token = lock["token"]
    command = _detach_command(args, workdir)
    log = open(campaign / "campaign.log", "w", encoding="utf-8")
    process = subprocess.Popen(command, cwd=str(ROOT), stdout=log,
                               stderr=subprocess.STDOUT, start_new_session=True,
                               env=childenv.env_for(command, OPTIFEM_LOCK_TOKEN=token))
    started = time.time()
    manifest = {"pid": process.pid, "started_at": _iso(started),
                "started_epoch": started, "study": str(Path(args.study).resolve()),
                "samples": args.samples, "workers": args.workers, "seed": args.seed,
                "threads_per_worker": int(getattr(args, "threads_per_worker", 1) or 1),
                "workdir": str(workdir), "command": command}
    _manifest_path(workdir).write_text(json.dumps(manifest, indent=2) + chr(10), encoding="utf-8")
    _update_lock_pid(workdir, token, process.pid)
    print("detached pid %d workdir %s manifest %s" % (process.pid, workdir,
                                                       _manifest_path(workdir)))
    return 0


# ---------------------------------------------------------------------------
# S5 real-study optimization leg
# ---------------------------------------------------------------------------

DISP_LIMIT_MM = 4.0e-5
STRESS_LIMIT_MPA = 1.0


MIN_PARETO_POINTS = 5
NSGA_POP = 96
NSGA_GENS = 150


def _mesh_error(record):
    """True when a FEA record failed with a gmsh MeshError."""
    error = (record.get("result") or {}).get("error") or {}
    return not record.get("ok") and error.get("type") == "MeshError"


def _retry_mesh_failures(records, rerun):
    """Rerun MeshError records once at the caller's mesh and replace them.

    Returns (records, fallback_used, replaced_indices). Records whose retry
    also fails stay as they are, so verification still rejects them.
    """
    failed = [record for record in records if _mesh_error(record)]
    if not failed:
        return records, False, []
    retried = rerun([record["values"] for record in failed])
    by_key = {json.dumps(record["values"], sort_keys=True): record
              for record in retried}
    replaced = []
    for index, record in enumerate(records):
        if not _mesh_error(record):
            continue
        replacement = by_key.get(json.dumps(record["values"], sort_keys=True))
        if replacement is None or _mesh_error(replacement):
            continue
        records[index] = replacement
        replaced.append(index)
    return records, bool(replaced), replaced


def _min_wall_mm(study):
    """Minimum wall thickness implied by an outer/inner radius parameter pair.

    Studies that name a pair like Tube_OD/Tube_Wall (or *outer*/*inner*) get a
    verification mesh that cannot collapse the wall; anything else returns None.
    The rule lives in core.mesh_settings (T-222) so the Run tab shares it.
    """
    return mesh_settings.min_wall_mm(study, active_only=True)


def _verify_meshes(study):
    """(base size, verify mesh, fallback mesh) from core.mesh_settings (T-222).

    The base is the effective mesh: --mesh-size/--mesh-order, study.mesh or
    the 8 mm / order 1 default.
    """
    fine_mesh = mesh_settings.verify_mesh(study, _min_wall_mm(study))
    fallback = mesh_settings.verify_fallback_mesh(study)
    return fallback["size"], fine_mesh, fallback


def _verify_mesh_choice(study, study_path, values_list, attempt_dir, info=None):
    """T-250 (G-128): the verify mesh this verify phase can run.

    The verify mesh is size/1.5 at the study order. When the memory guard
    (measured basis first, T-245; the largest of these designs, T-232)
    refuses it, the finest size between size/1.5 and the study size that
    fits is used, with the note 'verify mesh limited by memory: X mm'; when
    not even the study size fits, the verify is skipped with a note (the
    chain goes on). With --allow-memory-overcommit, or without
    /proc/meminfo, the verify mesh is used as derived.
    Returns {mesh, requested, limited, skipped, note, tried}."""
    from OptiFEM.core import runner as core_runner
    from OptiFEM.core import mesh_advisor
    base_size, fine, _fallback = _verify_meshes(study)
    choice = {"mesh": dict(fine), "requested": dict(fine), "limited": False,
              "skipped": False, "note": "", "tried": []}
    if _MEMORY.get("allow_overcommit") or not values_list:
        return choice
    attempt_dir = Path(attempt_dir)
    opt_root = Path(_MEMORY.get("root") or attempt_dir.parent)
    roots = (attempt_dir, attempt_dir.parent, opt_root, opt_root.parent)
    try:
        calib = core_runner.stage_calibration(roots, study)
    except Exception:
        calib = None
    base = (calib or {}).get("volume_mm3") or mesh_advisor.study_volume(study)
    try:
        volumes = core_runner.design_volumes(
            study, _base_document(study, study_path), values_list,
            cache_dir=opt_root, base_volume=base, source="planned samples")
    except Exception:
        volumes = mesh_advisor.volume_basis(base, [], source="planned samples")
    budget = mesh_advisor.memory_budget(info if info is not None
                                        else mesh_advisor.meminfo())
    if budget is None:
        return choice
    fit = mesh_advisor.verify_fit(
        base_size, int(fine["order"]), calib, budget["budget"], volume_mm3=base,
        contact=mesh_advisor.contact_kind(study), verify_size=fine["size"],
        volume_info=volumes,
        candidates=mesh_settings.verify_candidates(study, _min_wall_mm(study)))
    choice.update({"limited": fit["limited"], "skipped": fit["skipped"],
                   "note": fit["note"], "tried": fit["tried"]})
    if fit["size"] is None:
        if not fit["tried"]:
            # No element estimate at all (no volume): the probe rules apply.
            choice.update({"skipped": False, "note": ""})
            return choice
        choice["mesh"] = None
    else:
        choice["mesh"] = {"size": float(fit["size"]), "order": int(fine["order"])}
    return choice


def _apply_verify_choice(choice):
    """Record the verify mesh actually used (optimization.json verify_mesh,
    verify_mesh_requested, verify_mesh_note, verify_skipped) and print it."""
    global _RUN_MESH
    if _RUN_MESH is None:
        _RUN_MESH = {}
    if choice.get("note"):
        print("optimize: %s" % choice["note"], flush=True)
    if choice.get("limited") or choice.get("skipped"):
        _RUN_MESH["verify_mesh_requested"] = dict(choice["requested"])
        _RUN_MESH["verify_mesh_note"] = choice["note"]
        _RUN_MESH["verify_mesh_limited"] = bool(choice.get("limited"))
        _RUN_MESH["verify_skipped"] = bool(choice.get("skipped"))
    if choice.get("mesh"):
        _RUN_MESH["verify_mesh"] = dict(choice["mesh"])


def _fea_summary(doe_records, infill=None, verify_records=None):
    """FEA counts every artifact should carry, including a rejected one."""
    infill = infill or []
    verify_records = verify_records or []
    return {"doe_runs": len(doe_records),
            "doe_ok": sum(1 for record in doe_records if record.get("ok")),
            "doe_failed": sum(1 for record in doe_records if not record.get("ok")),
            "infill": infill,
            "verify_runs": len(verify_records),
            "verify_ok": sum(1 for record in verify_records if record.get("ok"))}


def _rejection_artifact(holdout, gate_r2, doe_records, reason="holdout R2 < 0.80"):
    """Rejected artifact: diagnose from the counts, never report fea null."""
    summary = _fea_summary(doe_records)
    return {"status": "rejected", "reason": reason, "holdout": holdout,
            "gate_r2": gate_r2, "fea": summary,
            "failed_count": summary["doe_failed"]}


def _selection_mismatch(verify_records, chosen_hashes):
    """Hashes of verify runs that are not the chosen candidate (S008)."""
    mismatched = []
    for record in verify_records:
        digest = record.get("param_hash") or study_db.canonical_hash(
            record.get("values") or {})
        if digest not in chosen_hashes:
            mismatched.append(digest)
    return mismatched


def _with_fixed(values, space):
    """Ensure fixed/derived parameters are present in a values dict.

    A fixed parameter without a value is dropped by _values_from_norm, and the
    worker then holds the model value; carrying it explicitly keeps the DOE row
    and its verification on the same geometry (T-147).
    """
    merged = dict(values)
    for variable in getattr(space, "variables", []) or []:
        name = variable.get("name")
        if not name or name in merged:
            continue
        if variable.get("fixed") or variable.get("type") == "derived":
            value = variable.get("value")
            if value is not None:
                merged[name] = value
    return merged


def _select_fast_candidate(mass, stress, disp):
    """Minimum-mass feasible DOE candidate for the single-point fast path.

    Returns (index, mass) or None when nothing satisfies both limits.
    """
    feasible = sorted(
        (float(m), index) for index, (m, s, dv)
        in enumerate(zip(mass, stress, disp))
        if s / STRESS_LIMIT_MPA - 1.0 <= 0 and dv / DISP_LIMIT_MM - 1.0 <= 0)
    if not feasible:
        return None
    return feasible[0][1], feasible[0][0]


class _FastFront(object):
    """Minimal stand-in for the NSGA result on the single-point fast path."""

    def __init__(self, X, F, feasible):
        self.X = X
        self.F = F
        self.feasible = feasible


def _effective_infill_rounds(min_pareto, rounds):
    """A single-point front needs no enrichment: min_pareto <= 1 -> 0 rounds.

    Pure and front-independent on purpose: the infill block runs before the
    surrogate front exists, so the decision may only use the resolved minimum.
    """
    if min_pareto <= 1 and rounds:
        return 0, True
    return rounds, False


def _resolve_infill_rounds(study):
    """optimization.infill_rounds (deviation D-006); default 2, floor 0."""
    raw = ((study.get("optimization") or {}).get("infill_rounds"))
    value = None
    if raw is not None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = None
    if value is None or value < 0:
        if raw is not None:
            print("optimize: WARNING invalid optimization.infill_rounds=%r; using 2"
                  % (raw,), file=sys.stderr)
        return 2
    return value


def _resolve_nsga(study):
    """optimization.nsga_pop / nsga_gens (deviation D-005).

    Defaults 96/150; floors 32/50. Invalid or too-small values fall back with a
    warning. Only the surrogate search is affected, not the 0.80 R2 gate.
    """
    options = study.get("optimization") or {}
    resolved = []
    for key, default, floor in (("nsga_pop", NSGA_POP, 32),
                                ("nsga_gens", NSGA_GENS, 50)):
        raw = options.get(key)
        value = None
        if raw is not None:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                value = None
        if value is None or value < floor:
            if raw is not None:
                print("optimize: WARNING invalid optimization.%s=%r (floor %d); "
                      "using the default %d" % (key, raw, floor, default),
                      file=sys.stderr)
            value = default
        resolved.append(value)
    return resolved[0], resolved[1]


SELECTION_MODES = ("surrogate", "direct")


def _ui_settings_selection(study_path):
    """The Run tab's saved choice in study-ui-settings.json (pure, no Qt)."""
    if not study_path:
        return None
    from OptiFEM.gui import run_tab
    return run_tab.load_ui_settings(study_path).get("selection")


def resolve_selection(study, study_path=None, flag=None):
    """(mode, source): --selection, study, study-ui-settings.json, default (T-212).

    Invalid values warn and fall through to the next source. Nothing is written.
    """
    sources = (("cli flag", lambda: flag),
               ("study", lambda: ((study or {}).get("optimization") or {}).get("selection")),
               ("study-ui-settings.json", lambda: _ui_settings_selection(study_path)))
    for source, read in sources:
        raw = read()
        if raw is None:
            continue
        mode = str(raw).strip().lower()
        if mode in SELECTION_MODES:
            return mode, source
        print("optimize: WARNING invalid selection=%r from %s; trying the next source"
              % (raw, source), file=sys.stderr)
    return "surrogate", "default"


def _resolve_selection(study):
    """optimization.selection: 'surrogate' (default) or 'direct' (T-149)."""
    return resolve_selection(study)[0]


def _unverified_row(row, note):
    """A solved (study-mesh) row standing in for a skipped verify (T-250)."""
    out = dict(row, verified=False, verify_skipped=True, verify_note=note)
    out.setdefault("margin_disp_mm", DISP_LIMIT_MM - float(out["max_displacement_mm"]))
    out.setdefault("margin_stress_mpa",
                   STRESS_LIMIT_MPA - float(out.get("max_stress_mpa") or 0.0))
    out.setdefault("g_disp", float(out["max_displacement_mm"]) / DISP_LIMIT_MM - 1.0)
    out.setdefault("g_stress", float(out.get("max_stress_mpa") or 0.0)
                   / STRESS_LIMIT_MPA - 1.0)
    return out


def _surrogate_verify_skipped(study, study_path, workdir, doe_records, infill_records,
                              materials, choice, selection_source, started, disk_start):
    """T-250 (G-128): no verify mesh fits, not even the study size. The
    lightest feasible SOLVED row (DOE or infill, study mesh) is the chosen
    design, recorded unverified with the note; the chain goes on."""
    rows = _direct_candidates(list(doe_records) + list(infill_records), study,
                              materials)
    feasible = sorted((row for row in rows if row["feasible"]),
                      key=lambda row: (row["mass_kg"], _stress_key(row)))
    note = choice["note"]
    if not feasible:
        _write_optimization(workdir, {
            "schema": "optifem/optimization/v1", "status": "no_feasible_design",
            "study": str(study_path), "workdir": str(workdir),
            "feasible_count": 0, "candidates": len(rows),
            "constraints": _constraints_block(),
            "fea": _fea_summary(doe_records),
            "chosen": None, "verify_skipped": True, "verify_mesh_note": note,
            "closest": _direct_choice(rows)[1] if rows else [],
            "note": "%s; no solved row is feasible" % note}, "surrogate",
            selection_source)
        print("optimize: %s; no solved row is feasible" % note, file=sys.stderr)
        return 3
    chosen = _unverified_row(feasible[0], note)
    _write_optimization(workdir, {
        "schema": "optifem/optimization/v1", "status": "passed",
        "study": str(study_path), "workdir": str(workdir),
        "fea": _fea_summary(doe_records),
        "feasible_count": len(feasible), "candidates": len(rows),
        "constraints": _constraints_block(),
        "pareto": [chosen], "knee": {"index": 0, "distance": 0.0},
        "chosen": chosen, "verify_skipped": True, "verify_mesh_note": note,
        "note": "the chosen point is the lightest feasible solved row (study mesh); %s"
                % note,
        "resources": {"wall_s": round(time.time() - started, 2),
                      "disk_free_start": disk_start,
                      "disk_free_end": runner.free_disk_bytes(workdir)}},
        "surrogate", selection_source)
    print("optimize: %s; chosen the lightest feasible solved row" % note, flush=True)
    return 0


# T-222: mesh metadata of the running optimize (set by optimize_study).
_RUN_MESH = None


def _mesh_metadata(study):
    """mesh, mesh_source and verify_mesh recorded in run/optimization metadata."""
    info = mesh_settings.describe(study)
    info["verify_mesh"] = _verify_meshes(study)[1]
    return info


def _signature_record(info):
    return {key: info.get(key) for key in ("signature", "version", "components",
                                           "mesh", "strategy")}


def _write_optimization(workdir, payload, mode, source):
    """Write optimization.json with selection_mode and selection_source (T-212)."""
    payload.setdefault("selection_mode", mode)
    payload["selection_source"] = source
    if _MEMORY.get("timeout_s"):
        # T-225: the effective per-sample timeout and where it came from.
        payload.setdefault("timeout_s", _MEMORY["timeout_s"])
        payload.setdefault("timeout_source", _MEMORY.get("timeout_source"))
    if _MEMORY.get("threads"):
        # T-227: the effective ccx threads (per worker, workers, verify).
        payload.setdefault("threads", dict(_MEMORY["threads"]))
    if _RUN_MESH:
        # T-222: the mesh the DOE ran on, so staleness checks can compare it.
        for key, value in _RUN_MESH.items():
            payload.setdefault(key, value)
    signatures = _MEMORY.get("signatures") or {}
    if signatures.get("doe"):
        # T-233: the result signature of the DOE rows (and the verify
        # rows), so Apply optimum and the Run tab can tell when the study
        # inputs changed, not only the mesh.
        payload.setdefault("result_signature", _signature_record(signatures["doe"]))
    if signatures.get("verify"):
        payload.setdefault("verify_result_signature",
                           _signature_record(signatures["verify"]))
    if "mesh_orders" not in payload:
        # T-230: requested vs actual element order of this optimize.
        orders = _run_orders(workdir)
        if orders:
            payload["mesh_orders"] = orders
            _warn_orders(orders)
    stores = _MEMORY.get("stores")
    if stores and _MEMORY.get("root") == str(Path(workdir).resolve()):
        # T-229 (G-110): the exact stores (and rows) this optimize used, so
        # export and report read those and nothing else under the workdir.
        payload.setdefault("stores", [dict(item, hashes=list(item["hashes"]))
                                      for item in stores.values()])
    (workdir / "optimization.json").write_text(json.dumps(payload, indent=2) + chr(10),
                                               encoding="utf-8")


def _direct_candidates(doe_records, study, materials=None):
    """Measured DOE rows with CAD mass, stress, displacement and feasibility."""
    rows = []
    for record in doe_records:
        if not record.get("ok") or not record.get("result"):
            continue
        result = record["result"].get("results") or {}
        stress = float(result.get("max_stress_mpa") or 0.0)
        disp = float(result.get("max_displacement_mm") or 0.0)
        mass = result.get("mass_kg")
        source = result.get("mass_source") or "mesh"
        if not isinstance(mass, (int, float)) or mass <= 0.0:
            mass = _mass_from_values(record["values"], study, materials)
            source = "declared"
        row = {"values": dict(record["values"]), "mass_kg": float(mass),
               "mass_source": source, "max_stress_mpa": stress,
               "max_displacement_mm": disp,
               "feasible": bool(stress <= STRESS_LIMIT_MPA
                                and disp <= DISP_LIMIT_MM)}
        if _scoring_on():
            # T-247: per-part measure vs per-part limit (utilisation <= 1).
            evaluation = _stress_eval(record["result"], record.get("result_path"))
            row.update(_stress_fields(evaluation))
            row["feasible"] = bool(evaluation["scored"]
                                   and evaluation["utilisation"] <= 1.0
                                   and disp <= DISP_LIMIT_MM)
        rows.append(row)
    return rows


def _row_stress_check(records, values):
    """The stored stress_check of the record with these values (or None)."""
    digest = study_db.canonical_hash(values)
    for record in records or []:
        if record.get("param_hash") == digest or record.get("values") == values:
            metrics = ((record.get("result") or {}).get("results") or {})
            check = metrics.get("stress_check")
            if isinstance(check, dict):
                return check
    return None


def _direct_choice(candidates):
    """(chosen, closest): the lightest feasible row, or the closest misses."""
    feasible = [row for row in candidates if row["feasible"]]
    if feasible:
        return min(feasible, key=lambda row: (row["mass_kg"], _stress_key(row))), []
    closest = sorted(candidates,
                     key=lambda row: max(_stress_key(row) / (1.0 if _scoring_on()
                                                             else STRESS_LIMIT_MPA),
                                         row["max_displacement_mm"] / DISP_LIMIT_MM))[:3]
    return None, closest


def _resolve_min_pareto(study):
    """optimization.min_pareto_points (deviation D-004).

    Default 5, floor 2; values below 5 are accepted with a warning because they
    make the front-size check weaker. The 0.80 R2 gate is untouched.
    """
    raw = ((study.get("optimization") or {}).get("min_pareto_points"))
    value = None
    if raw is not None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = None
    if value is None or value < 1:
        if raw is not None:
            print("optimize: WARNING invalid optimization.min_pareto_points=%r; "
                  "using the default %d" % (raw, MIN_PARETO_POINTS), file=sys.stderr)
        return MIN_PARETO_POINTS
    if value == 1:
        print("optimize: WARNING optimization.min_pareto_points=1 accepts a single "
              "non-dominated candidate; the front has no trade-off", file=sys.stderr)
    elif value < MIN_PARETO_POINTS:
        print("optimize: WARNING optimization.min_pareto_points=%d is below the "
              "default %d; the front-size check is weaker" % (value, MIN_PARETO_POINTS),
              file=sys.stderr)
    return value


def _resolve_limits(study):
    """optimization.limits override for the feasibility gate (deviation D-003).

    Values must be finite and > 0; anything missing or invalid falls back to
    the historical constants with a warning. The 0.80 R2 gate is not affected.
    """
    limits = ((study.get("optimization") or {}).get("limits") or {})
    resolved = {}
    for key, default in (("max_displacement_mm", DISP_LIMIT_MM),
                         ("max_stress_mpa", STRESS_LIMIT_MPA)):
        raw = limits.get(key)
        if raw is None:
            print("optimize: WARNING optimization.limits.%s is not set; using the "
                  "fallback %g" % (key, default), file=sys.stderr)
        value = None
        if raw is not None:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = None
        if value is None or value != value or value <= 0 or value == float("inf"):
            if raw is not None:
                print("optimize: WARNING invalid optimization.limits.%s=%r; "
                      "using the default %g" % (key, raw, default), file=sys.stderr)
            value = default
        resolved[key] = value
    return resolved["max_displacement_mm"], resolved["max_stress_mpa"]


# ---------------------------------------------------------------------------
# T-247 (B-007): stress scoring (measure + limit) of solved rows
# ---------------------------------------------------------------------------
# A study scores stress by optimization.stress_measure (raw peak by default;
# 'peak_away_from_edges' = M1; 'percentile' = M2) against
# optimization.stress_limit (one MPa limit by default; 'per_part_fos' =
# yield of each part / FOS). The default keeps every pre-T-247 code path and
# number unchanged. Otherwise each row's per-part measures are computed from
# its run/job.inp + job.frd (core.stress_measure) and stored in result.json
# results.stress_check; feasibility then uses the utilisation max(value /
# limit) over the parts, and the governing part is recorded.

_SCORING = {"default": True, "measure": None, "limit": None, "yields": None,
            "d_ref": {}, "lock": threading.Lock(), "legacy_stress": None}


def _scoring_setup(study, study_path, legacy_stress=None):
    """Read the study's stress measure and limit (SystemExit on a bad block)."""
    from OptiFEM.core import stress_measure as sm
    from OptiFEM.core import materials as materials_mod
    try:
        measure = sm.measure_spec(study)
        limit = sm.limit_spec(study, fallback_mpa=legacy_stress)
    except ValueError as exc:
        raise SystemExit("stress scoring: %s" % exc)
    default = measure["kind"] == sm.KIND_RAW and limit["kind"] == sm.LIMIT_SINGLE
    yields = None
    if not default:
        yields = materials_mod.part_yields(study, Path(study_path).parent)
        if limit["kind"] == sm.LIMIT_FOS and not any(
                item.get("yield_mpa") for item in yields.get("parts") or []):
            raise SystemExit("stress scoring: optimization.stress_limit is per part "
                             "(yield / FOS) but no part has a yield in the materials "
                             "table")
        if limit["kind"] == sm.LIMIT_SINGLE and not limit.get("mpa"):
            raise SystemExit("stress scoring: optimization.stress_limit is a single "
                             "limit but no MPa value is set")
    _SCORING.update({"default": default, "measure": measure, "limit": limit,
                     "yields": yields, "d_ref": {}, "legacy_stress": legacy_stress})
    return _SCORING


def _scoring_on():
    return not _SCORING.get("default", True)


def _scoring_lines():
    """Lines that say how stress is scored (none for the default)."""
    from OptiFEM.core import stress_measure as sm
    if not _scoring_on():
        return []
    lines = ["stress measure: %s; limit %s" % (sm.measure_text(_SCORING["measure"]),
                                             sm.limit_text(_SCORING["limit"]))]
    limits = _part_limit_table()
    if limits:
        lines.append("stress limits per part: %s" % ", ".join(
            "%s %s" % (part, ("%.4g MPa" % value) if value else "not checked (%s)" % why)
            for part, (value, _y, why) in sorted(limits.items())))
    return lines


def _scoring_measure_text():
    from OptiFEM.core import stress_measure as sm
    return "%s, limit %s" % (sm.measure_text(_SCORING.get("measure")),
                             sm.limit_text(_SCORING.get("limit")))


def _part_limit_table():
    from OptiFEM.core import stress_measure as sm
    parts = [item.get("part") for item in (_SCORING.get("yields") or {}).get("parts") or []
             if item.get("part") and item.get("part") != "model"]
    return sm.part_limits(_SCORING.get("limit") or {}, _SCORING.get("yields"), parts)


def _same_measure(stored, wanted):
    if not isinstance(stored, dict) or not isinstance(wanted, dict):
        return False
    return (stored.get("kind") == wanted.get("kind")
            and str(stored.get("d")) == str(wanted.get("d"))
            and float(stored.get("p") or 0) == float(wanted.get("p") or 0))


def _write_json_atomic(path, payload):
    path = Path(path)
    tmp = path.with_name(path.name + ".t247.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + chr(10), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _ensure_stress_check(result_path, payload=None, d_ref=None, write=True,
                         force=False):
    """(stress_check, note) of one solved row for the study's measure.

    Uses result.json results.stress_check when it was computed with the same
    measure (and, when d_ref is given, with a reference d); otherwise computes
    it from run/job.inp + run/job.frd and stores it in result.json. Without
    those files the row cannot be scored here: (None, 'needs re-solve ...')
    -- never a silent default."""
    from OptiFEM.core import stress_measure as sm
    result_path = Path(result_path)
    if payload is None:
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, "no readable result.json"
    results = payload.get("results") if isinstance(payload.get("results"), dict) else None
    if results is None:
        return None, "result.json has no results"
    wanted = _SCORING.get("measure") or {}
    stored = results.get("stress_check")
    if (not force and isinstance(stored, dict) and _same_measure(stored.get("measure"), wanted)
            and sm.is_current(stored)
            and (d_ref is None or stored.get("d_reference"))):
        return stored, None
    run_dir = result_path.parent
    inp, frd = run_dir / "job.inp", run_dir / "job.frd"
    if not inp.is_file() or not frd.is_file():
        if isinstance(stored, dict) and _same_measure(stored.get("measure"), wanted):
            if not sm.is_current(stored):
                # T-250 (G-140): computed before hole rims had their own d;
                # kept (nothing is re-solved) and said so.
                stored = dict(stored)
                stored["warnings"] = list(stored.get("warnings") or []) + [
                    sm.OLD_RULE_TEXT]
            return stored, None
        return None, ("needs re-solve: the raw solver files (job.inp/job.frd) of this "
                      "row are not here (rescore it where they are)")
    with _SCORING["lock"]:
        check = sm.compact(sm.compute_files(inp, frd, d=wanted.get("d", sm.AUTO),
                                            p=wanted.get("p", sm.DEFAULT_P),
                                            d_ref=d_ref), wanted)
    if check is None:
        return None, "stress measures could not be computed"
    results["stress_check"] = check
    payload["results"] = results
    if write:
        _write_json_atomic(result_path, payload)
    return check, None


def _stress_eval(payload, result_path=None, d_ref=None):
    """Scored stress of one result payload.

    {"raw_mpa", "value_mpa", "limit_mpa", "utilisation", "governing",
     "parts", "scored", "note"}. Default scoring: value = raw peak,
    limit = the single STRESS_LIMIT_MPA."""
    from OptiFEM.core import stress_measure as sm
    metrics = (payload or {}).get("results") or {}
    raw = float(metrics.get("max_stress_mpa") or 0.0)
    if not _scoring_on():
        limit = STRESS_LIMIT_MPA
        return {"raw_mpa": raw, "value_mpa": raw, "limit_mpa": limit,
                "utilisation": raw / limit if limit else float("inf"),
                "governing": None, "parts": None, "scored": True, "note": None}
    check, note = (None, "no result.json path")
    if result_path is not None:
        check, note = _ensure_stress_check(result_path, payload, d_ref=d_ref)
    elif isinstance(metrics.get("stress_check"), dict):
        check, note = metrics["stress_check"], None
    if check is None:
        return {"raw_mpa": raw, "value_mpa": None, "limit_mpa": None,
                "utilisation": None, "governing": None, "parts": None,
                "scored": False, "note": note}
    judged = sm.evaluate(check, _SCORING["measure"], _SCORING["limit"],
                         _SCORING.get("yields"))
    parts = {}
    for part, item in judged["parts"].items():
        row = check["parts"].get(part) or {}
        parts[part] = {"raw_mpa": row.get("raw_mpa"), "m1_mpa": row.get("m1_mpa"),
                       "m2_mpa": row.get("m2_mpa"), "value_mpa": item["value_mpa"],
                       "measure": item["measure"], "limit_mpa": item["limit_mpa"],
                       "yield_mpa": item["yield_mpa"], "fos": item["fos"],
                       "margin": item["margin"],
                       "excluded_fraction": row.get("excluded_fraction"),
                       "d_mm": row.get("d_mm")}
        if item.get("note"):
            parts[part]["note"] = item["note"]
    governing = judged.get("governing")
    if governing is None:
        return {"raw_mpa": raw, "value_mpa": None, "limit_mpa": None,
                "utilisation": None, "governing": None, "parts": parts,
                "scored": False, "note": "no part could be checked against a limit"}
    return {"raw_mpa": raw, "value_mpa": governing["value_mpa"],
            "limit_mpa": governing["limit_mpa"], "utilisation": governing["utilisation"],
            "governing": governing["part"], "parts": parts, "scored": True,
            "note": "; ".join(check.get("warnings") or []) or None}


def _stress_fields(evaluation):
    """Row fields of a scored (non-default) evaluation."""
    return {"stress_measure": (_SCORING.get("measure") or {}).get("kind"),
            "stress_mpa": evaluation["value_mpa"],
            "stress_limit_mpa": evaluation["limit_mpa"],
            "stress_utilisation": evaluation["utilisation"],
            "governing_part": evaluation["governing"],
            "stress_by_part": evaluation["parts"],
            "stress_scored": evaluation["scored"],
            "stress_note": evaluation["note"]}


def _stress_key(row):
    """The stress objective of a row: raw MPa (default) or utilisation."""
    if _scoring_on():
        value = row.get("stress_utilisation")
        return float("inf") if value is None else float(value)
    return float(row["max_stress_mpa"])


def _stress_text(row):
    """'stress 75.5 MPa (limit 100)' or 'Bamboo_Long M1 27.4 MPa (limit 22.5, 122%)'."""
    if not _scoring_on():
        return "stress %.4g MPa (limit %.4g)" % (row["max_stress_mpa"], STRESS_LIMIT_MPA)
    if not row.get("stress_scored"):
        return "stress not scored (%s)" % (row.get("stress_note") or "no stress check")
    from OptiFEM.core import stress_measure as sm
    kind = (_SCORING.get("measure") or {}).get("kind")
    return "%s %s %.4g MPa (limit %.4g, %.0f%%)" % (
        row.get("governing_part"), sm.KIND_SHORT.get(kind, kind), row["stress_mpa"],
        row["stress_limit_mpa"], 100.0 * row["stress_utilisation"])


def _constraints_block():
    """optimization.json 'constraints' (T-247: plus the stress scoring)."""
    if not _scoring_on():
        return {"max_displacement_mm": DISP_LIMIT_MM, "max_stress_mpa": STRESS_LIMIT_MPA}
    return {"max_displacement_mm": DISP_LIMIT_MM,
            "stress_measure": dict(_SCORING["measure"]),
            "stress_limit": dict(_SCORING["limit"]),
            "stress_limits_by_part_mpa": {part: value for part, (value, _y, _w)
                                          in sorted(_part_limit_table().items())},
            "max_stress_mpa": None,
            "note": "feasible = every part's %s <= its limit and max displacement <= "
                    "%g mm; the raw peak is recorded, not used for the limit"
                    % ((_SCORING["measure"] or {}).get("kind"), DISP_LIMIT_MM)}
OPT_SAMPLES = 96
INFILL_ROUNDS = 2
INFILL_BATCH = 8
VERIFY_BATCH = 8


def _study_load(path):
    from OptiFEM.core import study as study_mod
    data = study_mod.load(path)
    # T-255: a fastener the worker cannot use is refused here, before any solve.
    bad = fasteners.problems(data)
    if bad:
        raise study_mod.StudyError("; ".join(bad))
    return data


def _base_document(study, study_path):
    path = Path(study["base_document"])
    if not path.is_absolute():
        path = (Path(study_path).parent / path).resolve()
    return path


def _active_variables(space):
    return [v for v in space.variables
            if not v.get("fixed") and v.get("type") != "derived"]


def _values_from_norm(space, row):
    from OptiFEM.core import parameters
    active = _active_variables(space)
    values = {}
    for variable in space.variables:
        if variable.get("fixed") or variable.get("type") == "derived":
            values[variable["name"]] = variable.get("value")
    for variable, coordinate in zip(active, row):
        kind = variable["type"]
        if kind == "continuous":
            lo = float(variable["min"]); hi = float(variable["max"])
            values[variable["name"]] = lo + (hi - lo) * float(coordinate)
        elif kind in ("discrete", "integer", "categorical"):
            options = parameters._discrete_values(variable)
            index = int(round(float(coordinate) * (len(options) - 1)))
            index = min(len(options) - 1, max(0, index))
            values[variable["name"]] = options[index]
        else:
            values[variable["name"]] = coordinate
    return values


def _norm_from_values(space, values):
    from OptiFEM.core import parameters
    encoded = parameters.encode(space, values)
    active = _active_variables(space)
    names = [v["name"] for v in active]
    mapping = {v["name"]: encoded[i] for i, v in enumerate(space.variables)}
    return [mapping[name] for name in names]


def _bounds_for(active):
    bounds = []
    for v in active:
        if v["type"] in ("discrete", "integer", "categorical"):
            bounds.append((float(v["min"]) if "min" in v else 0.0,
                           float(v["max"]) if "max" in v else 1.0))
        elif v["type"] == "continuous":
            bounds.append((float(v["min"]), float(v["max"])))
        else:
            bounds.append((0.0, 1.0))
    return bounds


def _study_material_table(study, study_path):
    """The study's resolved materials table {name: row}, or None if unresolvable.

    Same lookup as the job (core.runner.resolve_materials, relative to the base
    document), so the fallback mass uses each part's own density (G-098).
    """
    from OptiFEM.core import runner as core_runner
    try:
        base_dir = _base_document(study, study_path).parent
        materials, _part_materials = core_runner.resolve_materials(study, base_dir)
    except Exception:
        return None
    return materials


def _mass_from_values(values, study, materials=None):
    """Declared per-part volumes, or box dims, each part at its own density.

    Fallback only: the worker's measured mass_kg wins wherever it exists. The
    Length/Width/Height convention only fits box specimens; a study with
    other parameter ids (e.g. Tube_OD/Tube_Wall) must declare volumes per part,
    otherwise the mass is unknown (0.0). Densities come from core.mass, the
    same helper the worker uses: mass = sum(V_part x rho_part) (G-098);
    materials is the resolved table (_study_material_table).
    """
    from OptiFEM.core import mass as mass_mod
    # materials.csv declares density in kg/m3; volumes here are mm3 -> 1e-9.
    parts = [part for part in (study.get("parts") or []) if part.get("name")]
    volumes = {str(part["name"]): part.get("volume_mm3") for part in parts}
    if volumes and all(isinstance(item, (int, float)) for item in volumes.values()):
        densities = mass_mod.study_part_densities(study, materials)
        return mass_mod.mass_kg(volumes, densities)
    dims = [values.get("Length"), values.get("Width"), values.get("Height")]
    if all(isinstance(item, (int, float)) for item in dims):
        volume = float(dims[0]) * float(dims[1]) * float(dims[2])
        if parts:
            distinct = set(mass_mod.study_part_densities(study, materials).values())
            if len(distinct) != 1:
                return 0.0  # one box volume cannot be split over two densities
            density = distinct.pop()
        else:
            density = mass_mod.density_of(study.get("material") or {}) or 0.0
        return volume * density * mass_mod.MM3_TO_M3
    return 0.0


# T-223: set by optimize_study from the memory guard.
_MEMORY = {"verify_workers": None, "allow_overcommit": False, "started": None,
           "root": None, "resume": False, "timeout_s": None,
           "timeout_source": None, "threads_per_worker": 1,
           "stage_workers": None}


def threads_for_phase(workers, jobs, verify=False, threads=None,
                      stage_workers=None, cores=None):
    """ccx threads of one optimize phase (T-227).

    DOE and infill: threads per worker as set. Verify: one run may use
    min(cores - 2, threads x stage workers), split between the verify runs
    that run at the same time, at least 1.
    """
    from OptiFEM.core import hardware
    threads = int(threads if threads is not None
                  else (_MEMORY.get("threads_per_worker") or 1))
    if not verify:
        return max(1, threads)
    stage_workers = int(stage_workers or _MEMORY.get("stage_workers") or workers or 1)
    parallel = max(1, min(int(workers or 1), int(jobs or 1)))
    return hardware.verify_threads(threads, stage_workers, cores, parallel)


def threads_check(threads, workers, cores=None):
    """CLI validation of --threads-per-worker (T-227): (error, warning)."""
    from OptiFEM.core import hardware
    if threads is None or int(threads) < 1:
        return "--threads-per-worker must be at least 1", None
    check = hardware.thread_check(threads, workers or 1, cores)
    if check["level"] == "error":
        return "--threads-per-worker: %s" % check["message"], None
    if check["level"] == "warn":
        return None, "--threads-per-worker: %s" % check["message"]
    return None, None


def _kept_check(row, values, variant_dir, signature=None):
    """(record, reason): T-225 --resume keeps a finished sample (record) or
    returns None when it must (re-)run: pending/running rows, failed rows
    without a result.json (interrupted, e.g. killed by a Stop before T-225)
    and (T-235, G-116) 'done' rows whose result is incomplete: no ok
    result.json, one from an earlier solve, or a truncated/overwritten
    job.frd. reason says why a 'done' row is re-run (None otherwise).
    Read-only."""
    status = row.get("status")
    if status not in ("done", "failed"):
        return None, None
    result_path = Path(variant_dir) / "run" / "result.json"
    payload = None
    if status == "done":
        check = result_signature.check_result(variant_dir, signature)
        if not check["ok"]:
            return None, check["reason"]
        payload = check["result"]
    else:
        if result_path.is_file():
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception:
                payload = None
        if payload is None:
            return None, None
    return ({"param_hash": row["param_hash"], "values": values, "result": payload,
             "ok": status == "done", "wall": float(row.get("wall_time") or 0.0),
             "peak_rss": 0, "result_path": str(result_path), "kept": True}, None)


def _kept_record(row, values, variant_dir, signature=None):
    """The kept record of _kept_check(), or None when the sample must run."""
    return _kept_check(row, values, variant_dir, signature)[0]


def _signed_records(records, phase, use):
    """T-233: only records of the phase's result signature feed the
    surrogate / direct selection (every record _run_fea returns already
    has it; anything else is dropped and logged). Logs the set's signature."""
    current = (_MEMORY.get("signatures") or {}).get(phase) or {}
    signature = current.get("signature")
    kept = [record for record in records
            if signature is None or record.get("signature") in (None, signature)
            and (record.get("signature") or not record.get("ok"))]
    dropped = len(records) - len(kept)
    print("optimize: %s: %d row(s) (%d ok), result signature %s (%s)%s"
          % (use, len(kept), sum(1 for record in kept if record.get("ok")),
             result_signature.short(signature), current.get("mesh_text"),
             "; %d row(s) of another signature dropped" % dropped if dropped else ""),
          flush=True)
    return kept


def _register_store(store_dir, mesh, hashes, result_sig=None):
    """Record one optimize store (T-229, G-110): its path relative to the
    optimize workdir, run token, mesh signature and the rows it planned.
    T-233: plus the result signature of its rows (export reads only rows
    with it). _write_optimization copies these into
    optimization.json["stores"]."""
    stores = _MEMORY.get("stores")
    root = _MEMORY.get("root")
    if stores is None or not root:
        return None
    store_dir = Path(store_dir).resolve()
    try:
        relative = store_dir.relative_to(Path(root)).as_posix()
    except ValueError:
        return None
    signature = mesh_settings.signature(mesh) if mesh else None
    entry = stores.get(relative)
    if entry is None:
        entry = {"path": relative, "phase": runner.phase_of(store_dir),
                 "token": _STAGE.get("token"),
                 "mesh": ({"size": signature[0], "order": signature[1]}
                          if signature else None),
                 "hashes": []}
        stores[relative] = entry
    if result_sig:
        entry["signature"] = result_sig
    for digest in hashes:
        if digest not in entry["hashes"]:
            entry["hashes"].append(digest)
    entry["count"] = len(entry["hashes"])
    return entry


def _plan_entry(store_dir):
    """The optimize plan item of one _run_fea store (T-226)."""
    plan = _MEMORY.get("plan") or []
    name = Path(store_dir).name
    for item in plan:
        if item.get("id") == name:
            return item
    phase = runner.phase_of(store_dir)
    for item in plan:
        if item.get("phase") == phase:
            return item
    return None


def _fea_tracker(study, store_dir, jobs, workers, mesh_override=None, threads=1,
                 reuse=None):
    """Progress file of one optimize phase (DOE, infill, verify) (T-226);
    reuse (T-233) adds the signature, ignored count and reuse line."""
    planned = [item[0] for item in jobs]
    initial = {item[0]: ("done" if item[5].get("ok") else "failed")
               for item in jobs if item[5] is not None}
    mesh = dict(mesh_override) if mesh_override else None
    try:
        mesh_text = mesh_settings.text(mesh or mesh_settings.effective_mesh(study))
    except Exception:
        mesh_text = None
    entry = _plan_entry(store_dir)
    plan = _MEMORY.get("plan") or []
    prior = _MEMORY.get("prior")
    if prior and entry and float(entry.get("scale") or 1.0) != 1.0:
        prior = dict(prior, time_per_run_s=float(prior["time_per_run_s"])
                     * float(entry["scale"]),
                     source="%s x %.3g (elements ratio)"
                     % (prior.get("source"), float(entry["scale"])))
    later = plan
    if entry is not None and entry.get("phase") == "verify":
        # Measured DOE times scaled by the elements ratio, until a verify
        # sample finishes.
        doe_times = _MEMORY.get("doe_times") or []
        if doe_times:
            import statistics as _statistics
            prior = {"time_per_run_s": _statistics.median(doe_times[-10:])
                     * float(entry.get("scale") or 1.0),
                     "source": "DOE median x %.3g (elements ratio)"
                     % float(entry.get("scale") or 1.0)}
    tracker = runner.ProgressTracker(
        store_dir, _stage_label(), planned, root=_MEMORY.get("root") or store_dir,
        token=_STAGE.get("token"), mesh=mesh_text, workers=workers,
        initial=initial, plan=later, prior=prior,
        extra={"plan_id": (entry or {}).get("id") or Path(store_dir).name,
               "threads_per_worker": int(threads),
               "total_threads": int(threads) * max(1, min(int(workers),
                                                          len(planned) or 1)),
               "cores": _cores(),
               "variants": {item[0]: Path(item[3]).name for item in jobs},
               **(reuse or {})})
    _MEMORY.setdefault("trackers", []).append(tracker)
    return tracker.begin()


def _phase_memory(study, study_path, values_list, workdir, workers, run_mesh,
                  roots, cache_dir=None, info=None, evaluator=None):
    """(workers, volumes) for one optimize phase (T-232, G-113).

    The phase's own samples are evaluated (CAD volume per sample, cached per
    parameter hash); the memory plan at the phase's mesh (the verify mesh
    for verify runs) uses the largest. Workers are reduced to fit, and a
    phase whose largest design does not fit raises SystemExit (nothing
    starts). Without any volume nothing changes here (the launch guard and
    the probe already hold it to 1 worker)."""
    from OptiFEM.core import runner as core_runner
    from OptiFEM.core import mesh_advisor
    if not values_list or not run_mesh:
        return workers, None
    calib = core_runner.stage_calibration(roots, study)
    base = (calib or {}).get("volume_mm3") or mesh_advisor.study_volume(study)
    try:
        volumes = core_runner.design_volumes(
            study, _base_document(study, study_path), values_list,
            cache_dir=cache_dir or workdir, evaluator=evaluator, base_volume=base,
            source="planned samples")
    except Exception as exc:
        print("optimize: memory volume (%s): not evaluated (%s)"
              % (runner.phase_of(workdir), exc), flush=True)
        volumes = mesh_advisor.volume_basis(base, [], source="planned samples")
    if not volumes or not volumes.get("volume_mm3"):
        return workers, volumes
    mesh = mesh_settings.normalise(run_mesh)
    plan = mesh_advisor.memory_plan(
        float(mesh["size"]), int(mesh["order"]), workers, calib=calib, info=info,
        contact=mesh_advisor.contact_kind(study), volume_info=volumes)
    phase = runner.phase_of(workdir)
    _MEMORY["phase_plan"] = plan
    print("optimize: memory volume (%s): %s" % (phase, volumes.get("text")), flush=True)
    if not plan.get("available"):
        return workers, volumes
    if plan.get("refuse"):
        raise SystemExit("%s: cannot continue (memory, %s): %s"
                         % (_stage_label(), phase, plan["message"]))
    if plan.get("reduced"):
        workers = max(1, min(int(workers), int(plan["workers"])))
        print("optimize: memory (%s): %s" % (phase, plan["message"]), flush=True)
    return workers, volumes


def _optimize_volumes(study, study_path, workdir, samples, seed, calib=None,
                      evaluator=None, indices=None):
    """Volume basis of an optimize launch (T-232): the planned DOE samples
    (deterministic from the seed) and the parameter-range corners (infill
    and verify points can lie anywhere in the ranges); the larger wins.
    T-254: `indices` (a Slurm DOE array task) limits it to those rows, no
    corners (the task runs nothing else)."""
    from OptiFEM.core import doe as doe_mod
    from OptiFEM.core import mesh_advisor
    from OptiFEM.core import parameters
    space = parameters.build_space(study)
    active = _active_variables(space)
    planned = []
    if active and samples:
        try:
            planned = [_values_from_norm(space, row)
                       for row in doe_mod.latin_hypercube(int(samples), len(active),
                                                          int(seed))]
        except Exception:
            planned = []
    if indices is not None:
        planned = [planned[item] for item in indices if 0 <= item < len(planned)]
    base = (calib or {}).get("volume_mm3") or mesh_advisor.study_volume(study)
    try:
        return runner.design_volumes(study, _base_document(study, study_path),
                                     planned, bounds=indices is None,
                                     cache_dir=workdir,
                                     evaluator=evaluator, base_volume=base)
    except Exception as exc:
        print("optimize: memory volume: designs not evaluated (%s)" % exc, flush=True)
        return mesh_advisor.volume_basis(base, [], source="planned samples")


def _stage_label():
    """'optimize' or 'convergence' (T-238): the stage _run_fea runs for."""
    return _MEMORY.get("stage_name") or "optimize"


def _run_fea(study, study_path, values_list, workdir, workers, mesh_override=None,
             kind=None):
    """kind='convergence' (T-238): a convergence level; its mesh override is
    a level of the study order and threads stay as set (not the verify
    one-at-a-time rule)."""
    from OptiFEM.core import runner as core_runner
    from concurrent.futures import ThreadPoolExecutor
    workdir = Path(workdir); workdir.mkdir(parents=True, exist_ok=True)
    label = _stage_label()
    if mesh_override and kind != "convergence" and _MEMORY.get("verify_workers"):
        # The finer verify mesh can need far more RAM than the DOE mesh.
        workers = max(1, min(int(workers), int(_MEMORY["verify_workers"])))
    started = _MEMORY.get("started") or time.time()
    # T-227: ccx threads of this phase (verify: the one-at-a-time rule).
    auto_threads = bool(_AUTO.get("threads"))
    if auto_threads:
        from OptiFEM.core import hardware as _hardware
        threads = _hardware.auto_threads(max(1, min(int(workers), len(values_list) or 1)))
    else:
        threads = threads_for_phase(workers, len(values_list),
                                    verify=bool(mesh_override) and kind != "convergence")
    print("%s: %s threads: %d per worker \u00d7 %d worker(s)"
          % (label, runner.phase_of(workdir), threads,
             max(1, min(int(workers), len(values_list) or 1))), flush=True)
    guard = core_runner.CampaignGuard(workdir, started=started).start()
    base_doc = _base_document(study, study_path)
    store = study_db.RunStore(workdir / "study.db")
    try:
        run_mesh = dict(mesh_override) if mesh_override else \
            mesh_settings.effective_mesh(study)
    except Exception:
        run_mesh = None
    # T-233 (G-115): the phase's result signature (verify: the verify mesh).
    # Only rows with it are reused; rows of other meshes/inputs are kept
    # but never counted as done, and a re-run gets a new row.
    current = result_signature.for_study(study, base_doc, mesh=run_mesh)
    signature = current["signature"]
    resume = bool(_MEMORY.get("resume"))
    reuse = {"reused": 0, "ignored": [], "to_run": 0, "incomplete": 0,
             "kept_aside": 0, "notes": []}
    # T-235 (G-116): rows this phase re-solves (fresh Start: every finished
    # row; Resume: 'done' rows with an incomplete result). They are reset to
    # pending and their run/ moved aside just before the workers start.
    to_reset = []
    jobs = []
    for values in values_list:
        param_hash = study_db.canonical_hash(values)
        row, row_plan = result_signature.resolve(store, values, current, workdir,
                                                 study, base_doc)
        if row is None:
            continue
        reuse["ignored"].extend(reason for _row, reason in row_plan["ignored"])
        variant_dir = study_db.variant_dir(workdir, row)
        variant_dir.mkdir(parents=True, exist_ok=True)
        job = core_runner.study_to_job(study, values, base_doc, variant_dir,
                                       threads_per_worker=threads)
        result_signature.stamp(job, current)
        # Record the launcher the runner actually used; the worker otherwise
        # re-resolves and can name FreeCADCmd (T-145).
        try:
            job["freecad_cli"] = core_runner.cli_path()
        except Exception:
            pass
        if mesh_override:
            job["mesh"] = dict(mesh_override)
        job_path = variant_dir / "job.json"
        kept, why = (_kept_check(row, values, variant_dir, signature) if resume
                     else (None, None))
        if kept is None:
            if why:
                reuse["incomplete"] += 1
                reuse["notes"].append(result_signature.incomplete_text(
                    why, param_hash))
            if row["status"] in ("done", "failed"):
                # Judged now, before job.json gets a new run token.
                keep = result_signature.check_result(variant_dir, signature)["ok"]
                if not resume and keep:
                    reuse["kept_aside"] += 1
                to_reset.append((row["run_id"], variant_dir, keep))
            # Resume rewrites a pending job, so it runs with this invocation's
            # threads; every written job gets a fresh run token (T-235).
            core_runner.write_job(job_path, job)
            reuse["to_run"] += 1
        else:
            kept["signature"] = signature
            if kept.get("ok"):
                reuse["reused"] += 1
        jobs.append((param_hash, row["run_id"], values, variant_dir, job_path, kept))
    phase_name = runner.phase_of(workdir)
    reuse_line = result_signature.reuse_text(
        reuse["reused"], reuse["ignored"], reuse["to_run"],
        mesh_text=current.get("mesh_text"), resume=resume,
        incomplete=reuse["incomplete"], kept_aside=reuse["kept_aside"],
        label=True)
    print("%s: %s: %s" % (label, phase_name, reuse_line), flush=True)
    for note in reuse["notes"]:
        print("%s: %s: %s" % (label, phase_name, note), flush=True)
    print("%s: %s: result signature %s (%s)"
          % (label, phase_name, result_signature.short(signature),
             current.get("mesh_text")), flush=True)
    _MEMORY.setdefault("signatures", {}).setdefault(phase_name, current)
    _register_store(workdir, run_mesh, [item[0] for item in jobs], signature)
    tracker = _fea_tracker(study, workdir, jobs, workers, mesh_override,
                           threads=threads,
                           reuse={"signature": signature,
                                  "ignored": len(reuse["ignored"]),
                                  "incomplete": reuse["incomplete"],
                                  "kept_aside": reuse["kept_aside"],
                                  "reuse_text": reuse_line})
    command = core_runner.cli_command()
    # T-231 (G-112): a phase whose (order, contact) has no measured memory
    # basis runs its first sample alone as a probe (verify runs included).
    opt_root = Path(_MEMORY.get("root") or workdir)
    roots = (workdir, workdir.parent, opt_root, opt_root.parent)
    # T-232 (G-113): this phase's own samples (DOE, infill or verify points)
    # at this phase's mesh: the largest design sets the per-run estimate.
    volumes = None
    _MEMORY["phase_plan"] = None
    if not _MEMORY.get("allow_overcommit"):
        workers, volumes = _phase_memory(
            study, study_path, [item[2] for item in jobs if item[5] is None],
            workdir, workers, run_mesh, roots, cache_dir=opt_root)
    first = ((volumes or {}).get("largest") or {}).get("hash")
    if first:
        # The largest design goes first: it is the probe when one is needed.
        jobs.sort(key=lambda item: 0 if item[0] == first else 1)
    gate = core_runner.stage_gate(
        study, workers, roots,
        mesh=run_mesh, enabled=not _MEMORY.get("allow_overcommit"),
        note=lambda text: print("%s: memory probe (%s): %s"
                                % (label, runner.phase_of(workdir), text), flush=True),
        volumes=volumes, first=first)
    if gate.probing and first:
        gate.probe_sample = first
        gate.note(core_runner.probe_text(volumes))
    # T-239: one resources line per phase (and again when the probe changes
    # the workers); auto threads follow the gate's concurrency.
    from OptiFEM.core import hardware as _hw
    to_run = sum(1 for item in jobs if item[5] is None)
    launch_threads = _hw.LaunchThreads(to_run) if auto_threads else None
    phase_plan = _MEMORY.get("phase_plan") or {}

    def resources_line(limit, threads_now):
        line = _hw.resources_text(
            max(1, min(int(limit or 1), to_run or 1)), threads_now,
            phase_plan.get("per_run_bytes"), phase_plan.get("budget_bytes"),
            note=("probe first" if gate.probing else None) if auto_threads
            else "threads as set")
        print("%s: %s: %s" % (label, runner.phase_of(workdir), line), flush=True)
        tracker.meta["resources"] = line
        tracker.write()
        return line

    if launch_threads is not None:
        initial, _changed = launch_threads.for_launch(gate.limit)
        resources_line(gate.limit, initial)
    else:
        resources_line(gate.limit if gate.probing else workers, threads)
    thread_lock = threading.Lock()
    # T-225: --timeout over study.solver.timeout_s over the 1800 s default.
    timeout = int(_MEMORY.get("timeout_s")
                  or core_runner.effective_timeout(study)[0])
    # T-235 (G-116): before any worker starts, the rows this phase re-solves
    # are pending and their earlier run/ is aside (a complete result goes to
    # run.previous, partial files are deleted): a Stop, crash or kill can
    # never leave a 'done' row over old or partial files.
    for run_id, variant_dir, keep in to_reset:
        core_runner.retire_run(variant_dir, signature, keep=keep)
        store.reset_row(run_id)
    worker_name = "%s-%s@%d" % (label, runner.phase_of(workdir), os.getpid())

    def run_one(item):
        param_hash, run_id, values, variant_dir, job_path, kept = item
        result_path = variant_dir / "run" / "result.json"
        if kept is not None:
            # T-225 --resume: a finished sample is kept, never re-run.
            return kept
        not_started = {"param_hash": param_hash, "values": values, "result": None,
                       "ok": False, "wall": 0.0, "peak_rss": 0, "stopped": True,
                       "result_path": str(result_path)}
        if not gate.acquire(param_hash):
            # The memory probe showed that no further run fits.
            return not_started
        state = {"ran": False}
        try:
            return run_sample(item, state, not_started)
        finally:
            gate.release(state["ran"], param_hash)

    def run_sample(item, state, not_started):
        param_hash, run_id, values, variant_dir, job_path, kept = item
        result_path = variant_dir / "run" / "result.json"
        if guard.may_launch() != "ok":
            # Stop flag (or memory stayed low): never start another sample.
            return not_started
        if launch_threads is not None:
            with thread_lock:
                threads_now, changed = launch_threads.for_launch(gate.limit)
                if changed:
                    resources_line(gate.limit, threads_now)
            _set_job_threads(job_path, threads_now)
        tracker.start(param_hash)
        # T-235: the row is 'running' while its worker runs, and the solve
        # starts from an empty run/ (no result.json of an earlier solve).
        core_runner.retire_run(variant_dir, signature)
        store.mark_running(run_id, worker_name)
        outcome = core_runner._run_one(command, job_path, variant_dir, timeout,
                                       guard=guard, registry=workdir)
        state["ran"] = True
        payload = None
        if result_path.is_file():
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception:
                payload = None
        ok = (outcome["returncode"] == 0 and not outcome["timed_out"]
              and payload is not None and payload.get("status") == "ok")
        if not ok and guard.stopped() and not outcome.get("oom"):
            # T-225: killed by Stop: the row goes back to pending (T-235:
            # it was 'running'), resumable, not a solver failure.
            store.reconcile(run_id)
            tracker.release(param_hash)
            return {"param_hash": param_hash, "values": values, "result": None,
                    "ok": False, "wall": outcome["wall_time"], "peak_rss": 0,
                    "stopped": True, "result_path": str(result_path)}
        if outcome["timed_out"]:
            core_runner._stamp_result(result_path, "S002",
                                      "timed out after %d s" % timeout)
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception:
                payload = None
        if outcome.get("oom"):
            ok = False
            core_runner._stamp_result(result_path, core_runner.OOM_CODE,
                                      core_runner.OOM_TEXT)
            core_runner._stamp_oom(result_path)
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception:
                payload = None
        if ok and _scoring_on():
            # T-247: score the row now, while its raw files are here (the
            # offload brings result.json back, not job.frd).
            try:
                check, note = _ensure_stress_check(
                    result_path, payload, d_ref=_SCORING["d_ref"].get(param_hash))
                if check is None:
                    print("%s: stress check of %s: %s" % (label, param_hash[:12], note),
                          flush=True)
            except Exception as exc:  # the row stays unscored, never a default
                print("%s: stress check of %s failed: %s: %s"
                      % (label, param_hash[:12], type(exc).__name__, exc), flush=True)
        store.finish(run_id, "done" if ok else "failed",
                     None if ok else ("S002" if outcome["timed_out"] else "UNKNOWN"),
                     str(result_path) if result_path.is_file() else None,
                     outcome["wall_time"])
        if outcome.get("peak_rss"):
            core_runner.record_peak(store, run_id, outcome["peak_rss"])
        tracker.finish(param_hash, "done" if ok else "failed", outcome["wall_time"])
        return {"param_hash": param_hash, "values": values, "result": payload,
                "ok": ok, "wall": outcome["wall_time"],
                "peak_rss": outcome["peak_rss"],
                "result_path": str(result_path), "signature": signature}

    records = []
    try:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            for record in pool.map(run_one, jobs):
                records.append(record)
    finally:
        guard.stop()
        tracker.close("stopped" if guard.stopped() else "finished")
        if runner.phase_of(workdir) == "doe":
            _MEMORY["doe_times"] = list(tracker.sample_times)
    store.close()
    if guard.stopped():
        raise SystemExit("%s: stopped by user (%s)"
                         % (label, core_runner.stop_flag_path(_MEMORY.get("root")
                                                              or workdir)))
    if gate.stopped:
        # T-231: the probe's measured peak says no further run fits.
        raise SystemExit("%s: cannot continue (memory): %s"
                         % (label, gate.events[-1] if gate.events else "memory probe"))
    return records


def _set_job_threads(job_path, threads):
    """T-239: the ccx threads of a pending job (kept run token)."""
    try:
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if int(job.get("threads_per_worker") or 1) == int(threads):
        return False
    job["threads_per_worker"] = int(threads)
    Path(job_path).write_text(json.dumps(job, indent=2) + chr(10), encoding="utf-8")
    return True


def _targets(records, study, space, materials=None):
    """Targets plus the values of the records that produced them.

    Failed records are skipped, so an index into these lists is NOT an index
    into the DOE batch. Carrying the values keeps the fast path pointing at the
    candidate it actually selected (T-147).
    """
    X, mass, stress, disp, values = [], [], [], [], []
    for record in records:
        if not record["ok"] or not record["result"]:
            continue
        result = record["result"].get("results") or {}
        if _scoring_on():
            evaluation = _stress_eval(record["result"], record.get("result_path"))
            if not evaluation["scored"]:
                print("optimize: sample %s left out of the targets: %s"
                      % (str(record.get("param_hash") or "")[:12], evaluation["note"]),
                      file=sys.stderr)
                continue
        X.append(_norm_from_values(space, record["values"]))
        values.append(dict(record["values"]))
        # The worker measures the variant mesh; prefer its number to the
        # study's declared volume or box dims (T-141).
        reported = result.get("mass_kg")
        if isinstance(reported, (int, float)) and reported > 0.0:
            mass.append(float(reported))
        else:
            mass.append(_mass_from_values(record["values"], study, materials))
        if _scoring_on():
            # T-247: the stress target is the utilisation (limit 1.0).
            stress.append(float(evaluation["utilisation"]))
        else:
            stress.append(float(result.get("max_stress_mpa", 0.0)))
        disp.append(float(result.get("max_displacement_mm", 0.0)))
    return X, mass, stress, disp, values


def _holdout_metrics(X, y, seed, holdout=8, restarts=4):
    import numpy as np
    from OptiFEM.core import surrogate
    X = np.asarray(X, float); y = np.asarray(y, float)
    n = len(y)
    if n - holdout < 2:
        return {"r2": None, "cv_r2": None, "cv_rmse": None}
    rng = np.random.default_rng(seed)
    order = rng.permutation(n)
    test = order[:holdout]; train = order[holdout:]
    model = surrogate.fit_gp(X[train], y[train], restarts=restarts, seed=seed)
    pred = model.predict(X[test])
    truth = y[test]
    total = float(np.sum((truth - truth.mean()) ** 2))
    r2 = 1.0 - float(np.sum((truth - pred) ** 2) / total) if total > 0 else 1.0
    cv_r2, cv_rmse = surrogate.cross_validate(model, X, y, k=5, seed=seed,
                                              restarts=3)
    return {"r2": round(float(r2), 6), "cv_r2": round(float(cv_r2), 6),
            "cv_rmse": round(float(cv_rmse), 8)}


def _fit_all(X, y, seed):
    from OptiFEM.core import surrogate
    return surrogate.fit_gp(X, y, restarts=6, seed=seed)


def _nsga_surrogate(models, bounds, seed, pop=96, gens=150):
    from OptiFEM.core import optimize
    mass_gp, stress_gp, disp_gp = models

    import numpy as np
    lo = np.array([b[0] for b in bounds], float)
    hi = np.array([b[1] for b in bounds], float)
    span = np.maximum(hi - lo, 1e-12)

    def normalized(X):
        return (np.asarray(X, float) - lo) / span

    def objective(X):
        Xn = normalized(X)
        return np.column_stack([mass_gp.predict(Xn), stress_gp.predict(Xn)])

    def constraint(X):
        Xn = normalized(X)
        return np.column_stack([
            (disp_gp.predict(Xn) / DISP_LIMIT_MM) - 1.0,
            (stress_gp.predict(Xn) / STRESS_LIMIT_MPA) - 1.0])

    return optimize.nsga2(objective, constraint, bounds, pop=pop, gens=gens,
                          seed=seed)


def _verified_from_records(verify_records, study, materials=None):
    """Verified Pareto candidates; mass and mass_source come from the record.

    The worker measures mass on the verification mesh, so the optimizer must
    copy that value rather than recompute it: the heuristic produced 0.1367 kg
    for a candidate the fast path had selected at 0.06426 kg (T-145).
    """
    verified = []
    for record in verify_records:
        if not record.get("ok") or not record.get("result"):
            continue
        result = record["result"].get("results") or {}
        values = record.get("values") or {}
        stress_v = float(result.get("max_stress_mpa") or 0.0)
        disp_v = float(result.get("max_displacement_mm") or 0.0)
        reported_mass = result.get("mass_kg")
        if isinstance(reported_mass, (int, float)) and reported_mass > 0.0:
            mass_v = float(reported_mass)
        else:
            mass_v = _mass_from_values(values, study, materials)
        source = result.get("mass_source")
        if not source:
            declared = [part.get("volume_mm3") for part in (study.get("parts") or [])]
            source = ("declared" if declared and
                      all(isinstance(value, (int, float)) for value in declared)
                      else "mesh")
        g_disp = disp_v / DISP_LIMIT_MM - 1.0
        g_stress = stress_v / STRESS_LIMIT_MPA - 1.0
        row = {
            "values": values, "mass_kg": mass_v, "mass_source": source,
            "max_stress_mpa": stress_v, "max_displacement_mm": disp_v,
            "g_disp": g_disp, "g_stress": g_stress,
            "feasible": bool(g_disp <= 0 and g_stress <= 0),
            "margin_disp_mm": DISP_LIMIT_MM - disp_v,
            "margin_stress_mpa": STRESS_LIMIT_MPA - stress_v,
            "mesh": (record.get("result") or {}).get("mesh"),
            "peak_rss": record.get("peak_rss")}
        if _scoring_on():
            # T-247: a verified row keeps the DOE row's zones (d in mm) when
            # it has one (_SCORING["d_ref"]), so the same quantity is judged.
            digest = study_db.canonical_hash(values) if values else None
            evaluation = _stress_eval(record["result"], record.get("result_path"),
                                      d_ref=_SCORING["d_ref"].get(digest))
            row.update(_stress_fields(evaluation))
            row["g_stress"] = (evaluation["utilisation"] - 1.0 if evaluation["scored"]
                               else None)
            row["feasible"] = bool(evaluation["scored"] and g_disp <= 0
                                   and row["g_stress"] <= 0)
            row["margin_stress_mpa"] = (evaluation["limit_mpa"] - evaluation["value_mpa"]
                                        if evaluation["scored"] else None)
        verified.append(row)
    return verified


def _knee(F):
    import numpy as np
    F = np.asarray(F, float)
    if len(F) < 3:
        return 0, 0.0
    span = F.max(axis=0) - F.min(axis=0)
    span[span == 0] = 1.0
    N = (F - F.min(axis=0)) / span
    start, end = N[0], N[-1]
    chord = end - start
    norm = float(np.linalg.norm(chord))
    if norm == 0:
        return 0, 0.0
    distances = [abs(np.cross(chord, point - start)) / norm for point in N]
    index = int(np.argmax(distances))
    return index, float(distances[index])


def _select_spread(F, count):
    import numpy as np
    F = np.asarray(F, float)
    if len(F) <= count:
        return list(range(len(F)))
    order = np.argsort(F[:, 0])
    picks = [int(order[int(round(i * (len(order) - 1) / (count - 1)))])
              for i in range(count)]
    return sorted(set(picks))


def _acquisition_select(models, X_existing, bounds, rng_seed, pool_size, batch):
    import numpy as np
    from OptiFEM.core import doe as doe_mod
    mass_gp, stress_gp, disp_gp = models
    d = len(bounds)
    pool = doe_mod.latin_hypercube(pool_size, d, rng_seed)
    lo = np.array([b[0] for b in bounds], float)
    hi = np.array([b[1] for b in bounds], float)
    Xpool = lo + pool * (hi - lo)
    mu, sigma = mass_gp.predict(pool, return_std=True)
    sigma = np.maximum(sigma, 1e-12)
    best = float(np.min(mass_gp.predict(np.asarray(X_existing, float))))
    z = (best - mu) / sigma
    from math import erf, sqrt
    phi = np.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
    Phi = 0.5 * (1.0 + np.vectorize(erf)(z / math.sqrt(2.0)))
    ei = (best - mu) * Phi + sigma * phi
    mu_d, sd_d = disp_gp.predict(pool, return_std=True)
    mu_s, sd_s = stress_gp.predict(pool, return_std=True)
    sd_d = np.maximum(sd_d, 1e-12); sd_s = np.maximum(sd_s, 1e-12)
    Phi_d = 0.5 * (1.0 + np.vectorize(erf)((DISP_LIMIT_MM - mu_d) / (sd_d * math.sqrt(2.0))))
    Phi_s = 0.5 * (1.0 + np.vectorize(erf)((STRESS_LIMIT_MPA - mu_s) / (sd_s * math.sqrt(2.0))))
    feas = np.clip(Phi_d * Phi_s, 1e-6, 1.0)
    existing_norm = np.asarray(X_existing, float)
    pool_norm = pool
    min_dist = np.array([
        float(np.min(np.sqrt(np.sum((existing_norm - row) ** 2, axis=1))))
        if len(existing_norm) else 1.0 for row in pool_norm])
    max_ei = float(np.max(ei)) or 1.0
    max_dist = float(np.max(min_dist)) or 1.0
    score = (ei / max_ei) * feas + 0.1 * (min_dist / max_dist)
    selected = []
    chosen_scores = []
    for _ in range(min(batch, pool_size)):
        index = int(np.argmax(score))
        selected.append(index)
        chosen_scores.append(float(score[index]))
        dist = np.sqrt(np.sum((pool_norm - pool_norm[index]) ** 2, axis=1))
        score = score + 0.1 * (dist / max_dist)
        score[index] = -np.inf
    return [Xpool[index] for index in selected], chosen_scores


def _direct_optimize(study, study_path, workdir, doe_records, seed, samples, workers,
                     started, disk_start, sample_hash, bounds, active, d,
                     selection_source="study"):
    """selection=direct: pick the lightest measured feasible row, verify it (T-149)."""
    import csv
    import time
    materials = _study_material_table(study, study_path)
    candidates = _direct_candidates(doe_records, study, materials)
    feasible = [row for row in candidates if row["feasible"]]
    chosen, closest = _direct_choice(candidates)
    if chosen is None:
        detail = "; ".join(
            "%r %s disp %.4g mm (limit %.4g)"
            % (row["values"], _stress_text(row),
               row["max_displacement_mm"], DISP_LIMIT_MM) for row in closest)
        if _scoring_on():
            # T-247: the honest outcome is recorded (nothing is relaxed).
            _write_optimization(workdir, {
                "schema": "optifem/optimization/v1", "status": "no_feasible_design",
                "selection_mode": "direct", "study": str(study_path),
                "workdir": str(workdir), "feasible_count": 0,
                "candidates": len(candidates), "constraints": _constraints_block(),
                "fea": _fea_summary(doe_records),
                "closest": closest, "chosen": None,
                "candidates_scored": [dict(row) for row in candidates],
                "note": "no DOE row meets every part's stress limit and the "
                        "displacement limit; the closest rows are listed with their "
                        "governing part and margin"}, "direct", selection_source)
        raise SystemExit(
            "optimize: no feasible DOE candidate (selection=direct); increase "
            "samples or widen parameters. Closest rows: %s" % (detail or "none"))
    base_size, fine_mesh, fallback_mesh = _verify_meshes(study)
    # A DOE row can pass on the coarse mesh and break the limit on the finer
    # verification mesh (T-149: stress 28.1 -> 49.9 MPa). Walk the feasible rows
    # in ascending mass and accept the first one that is feasible AFTER
    # verification, not before it.
    ordered = sorted(feasible, key=lambda row: (row["mass_kg"], _stress_key(row)))
    attempts = ordered[:5]
    final = None
    rejections = []
    fallback = False
    retried = []
    for index, candidate in enumerate(attempts, 1):
        chosen_values = _with_fixed(candidate["values"], None)
        if _scoring_on():
            # T-247: the verify mesh judges the DOE row's zones (d in mm).
            _SCORING["d_ref"][study_db.canonical_hash(chosen_values)] = \
                _row_stress_check(doe_records, candidate["values"])
        attempt_dir = workdir / ("verify" if index == 1 else "verify%d" % index)
        # T-250 (G-128): the finest verify mesh that fits (or skip).
        choice = _verify_mesh_choice(study, study_path, [chosen_values], attempt_dir)
        _apply_verify_choice(choice)
        if choice["skipped"]:
            final = _unverified_row(candidate, choice["note"])
            verify_records = []
            break
        fine_mesh = choice["mesh"]
        verify_records = _run_fea(study, study_path, [chosen_values], attempt_dir,
                                  workers, mesh_override=fine_mesh)
        verify_records, fallback, retried = _retry_mesh_failures(
            verify_records,
            lambda values, target=attempt_dir: _run_fea(
                study, study_path, values, target / "fallback", workers,
                mesh_override=fallback_mesh))
        chosen_hash = study_db.canonical_hash(chosen_values)
        mismatched = _selection_mismatch(verify_records, {chosen_hash})
        if mismatched:
            payload = {"status": "failed", "failure_code": "S008",
                       "error": {"type": "SelectionMismatchError",
                                 "message": "S008: verification ran %s but the chosen candidate is %s"
                                            % (", ".join(item[:12] for item in mismatched),
                                               chosen_hash[:12])},
                       "selection_mode": "direct"}
            _write_optimization(workdir, payload, "direct", selection_source)
            print("optimize: %s" % payload["error"]["message"], file=sys.stderr)
            return 3
        rows = _verified_from_records(verify_records, study, materials)
        if not rows:
            rejections.append("attempt %d: no verified result" % index)
            continue
        row = rows[0]
        if row["feasible"]:
            final = row
            break
        rejections.append(
            "attempt %d: %s, disp %.4g mm (limit %.4g)"
            % (index, _stress_text(row),
               row["max_displacement_mm"], DISP_LIMIT_MM))
    if final is None:
        raise SystemExit(
            "optimize: no verified-feasible candidate (selection=direct); increase "
            "samples, tighten the search space or widen the limits. Tried: %s"
            % ("; ".join(rejections) or "none"))
    wall = time.time() - started
    peak_rss = max([record.get("peak_rss") or 0 for record in doe_records] +
                   [record.get("peak_rss") or 0 for record in verify_records] + [0])
    artifact = {
        "schema": "optifem/optimization/v1",
        "status": "passed",
        "selection_mode": "direct",
        "study": str(study_path), "workdir": str(workdir),
        "doe": {"seed": seed, "n": samples, "d": d, "bounds": bounds,
                "sample_hash": sample_hash,
                "parameters": [variable["name"] for variable in active]},
        "fea": _fea_summary(doe_records, [], verify_records),
        "feasible_count": len(feasible),
        "candidates": len(candidates),
        "constraints": _constraints_block(),
        "pareto": [final],
        "knee": {"index": 0, "distance": 0.0},
        "chosen": final,
        "verify_mesh_fallback": fallback,
        "verify_retried": retried,
        "note": ("selection=direct: no surrogate, no R2 gate; the chosen point is the "
                 "lightest measured feasible DOE row, re-solved on the verification mesh"
                 if not final.get("verify_skipped") else
                 "selection=direct: the chosen point is the lightest measured feasible "
                 "DOE row; %s" % final.get("verify_note")),
        **({"verify_skipped": True} if final.get("verify_skipped") else {}),
        **({"candidates_scored": [dict(row) for row in candidates]}
           if _scoring_on() else {}),
        "resources": {"wall_s": round(wall, 2), "peak_rss_bytes": int(peak_rss),
                      "disk_free_start": disk_start,
                      "disk_free_end": runner.free_disk_bytes(workdir)},
    }
    _write_optimization(workdir, artifact, "direct", selection_source)
    with open(workdir / "pareto.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["mass_kg", "max_stress_mpa", "max_displacement_mm",
                         "feasible", "margin_disp_mm", "margin_stress_mpa"])
        writer.writerow([final["mass_kg"], final["max_stress_mpa"],
                         final["max_displacement_mm"], final["feasible"],
                         final["margin_disp_mm"], final["margin_stress_mpa"]])
    if _scoring_on():
        print("optimize: direct selection picked the minimum-mass feasible DOE row "
              "(mass %.6g kg, %s, disp %.6g mm) out of %d feasible rows"
              % (final["mass_kg"], _stress_text(final), final["max_displacement_mm"],
                 len(feasible)), file=sys.stderr)
        return 0
    print("optimize: direct selection picked the minimum-mass feasible DOE row "
          "(mass %.6g kg, stress %.6g MPa, disp %.6g mm) out of %d feasible rows"
          % (final["mass_kg"], final["max_stress_mpa"], final["max_displacement_mm"],
             len(feasible)), file=sys.stderr)
    return 0


def _memory_calibration(workdir, study):
    """Calibration from this workdir, else from its parent (the pilot runs in
    <workdir>/pilot-<token>, a sibling of the optimize run)."""
    from OptiFEM.core import mesh_advisor
    for candidate in (Path(workdir), Path(workdir).parent):
        try:
            calib = mesh_advisor.calibration(candidate, study)
        except Exception:
            calib = None
        if calib:
            return calib
    return None


def _cores():
    from OptiFEM.core import hardware
    return hardware.total_cores()


def _threads_metadata(threads, workers, cores=None):
    """{threads_per_worker, workers, total_threads, cores, verify_threads}."""
    from OptiFEM.core import hardware
    record = hardware.thread_plan(threads, workers, cores)
    record["verify_threads"] = hardware.verify_threads(
        threads, workers, record["cores"], 1)
    record["verify_rule"] = "min(cores - 2, threads x workers), at least 1"
    return record


DOE_TASK_FILE = "doe-task.json"


def _doe_task(study, study_path, workdir, values_list, hashes, indices, seed, samples,
              workers, selection_mode, min_pareto):
    """T-254: the DOE rows of one Slurm array task, nothing after them.
    doe-task.json (written before the solve, updated after) names the rows,
    so a killed task still says which sample it held."""
    record = {"schema": "optifem/doe-task/v1", "indices": list(indices),
              "hashes": [hashes[item] for item in indices],
              "values": [values_list[item] for item in indices],
              "seed": int(seed), "samples": int(samples), "state": "running",
              "started": _iso()}
    _write_json_atomic(workdir / DOE_TASK_FILE, record)
    plan, prior = _optimize_plan(study, workdir, samples, workers, selection_mode,
                                 min_pareto)
    for item in plan:
        if item.get("phase") == "doe":
            item["total"] = len(indices)
    _MEMORY["plan"], _MEMORY["prior"] = [item for item in plan
                                         if item.get("phase") == "doe"], prior
    _MEMORY["doe_times"] = []
    records = _run_fea(study, study_path, [values_list[item] for item in indices],
                       workdir / "doe", workers)
    record.update(state="finished", finished=_iso(),
                  ok=[bool(item.get("ok")) for item in records])
    _write_json_atomic(workdir / DOE_TASK_FILE, record)
    print("optimize: DOE task: %d row(s) %s solved (%d ok); selection runs in the "
          "gather job" % (len(indices), ",".join(str(item) for item in indices),
                          sum(1 for item in records if item.get("ok"))), flush=True)
    return 0


def _optimize_plan(study, workdir, samples, workers, selection_mode, min_pareto):
    """Planned phases of one optimize (T-226): DOE, infill rounds, verify,
    each {id, phase, total, workers, scale}; scale is the per-sample time
    relative to a DOE sample (verify: elements ratio). Plus the mesh
    advisor's per-run estimate for the DOE mesh (or None)."""
    from OptiFEM.core import mesh_advisor
    plan = [{"id": "doe", "phase": "doe", "total": int(samples),
             "workers": int(workers), "scale": 1.0}]
    if selection_mode != "direct":
        rounds, _forced = _effective_infill_rounds(
            min_pareto, _resolve_infill_rounds(study))
        for index in range(1, rounds + 1):
            plan.append({"id": "infill%d" % index, "phase": "infill",
                         "total": INFILL_BATCH, "workers": int(workers),
                         "scale": 1.0})
    verify_total = 1 if (selection_mode == "direct" or min_pareto <= 1) else 12
    base = mesh_settings.effective_mesh(study)
    try:
        fine = _verify_meshes(study)[1]
        scale = mesh_advisor.verify_scale(base["size"], fine["size"],
                                          base.get("order", 1),
                                          fine.get("order", 1))
    except Exception:
        scale = 1.0
    verify_workers = int(_MEMORY.get("verify_workers") or workers)
    plan.append({"id": "verify", "phase": "verify", "total": verify_total,
                 "workers": max(1, min(verify_workers, verify_total)),
                 "scale": round(float(scale), 4)})
    try:
        prior = mesh_advisor.run_time_estimate(
            study, workdir, calib=_memory_calibration(workdir, study))
    except Exception:
        prior = None
    return plan, prior


def optimize_reuse_plan(study_path, workdir=None, samples=OPT_SAMPLES, seed=0,
                        resume=True, quiet=False):
    """T-233 --plan-only: the DOE reuse plan of an optimize launch, read-only.

    The DOE samples come from the seed exactly as optimize_study() draws
    them; each is matched against workdir/doe/study.db by parameter hash AND
    result signature (current mesh, after --mesh-size/--mesh-order, contact
    model, model file and study inputs). Nothing is solved, migrated or
    written. quiet (T-237): no printed lines (the Run tab's Resume check)."""
    from OptiFEM.core import doe as doe_mod
    from OptiFEM.core import parameters
    study_path = Path(study_path).resolve()
    workdir = Path(workdir or (study_path.parent / "s5-opt")).resolve()
    study = _study_load(study_path)
    space = parameters.build_space(study)
    active = _active_variables(space)
    if not active:
        raise SystemExit("optimize: no active parameters")
    norm = doe_mod.latin_hypercube(int(samples), len(active), int(seed))
    values_list = [_values_from_norm(space, row) for row in norm]
    base_doc = _base_document(study, study_path)
    current = result_signature.for_study(study, base_doc)
    store_dir = workdir / "doe"
    rows = []
    if (store_dir / "study.db").is_file():
        rows = study_db.read_rows(store_dir / "study.db")
    by_hash = {}
    for row in rows:
        by_hash.setdefault(row["param_hash"], []).append(row)
    samples_out = []
    reused = derived = to_run = incomplete = kept_aside = 0
    ignored = []
    notes = []
    latest = None
    for values in values_list:
        digest = study_db.canonical_hash(values)
        plan = result_signature.classify(by_hash.get(digest, []), current,
                                         store_dir, study, base_doc)
        reasons = [reason for _row, reason in plan["ignored"]]
        ignored.extend(reasons)
        row = plan["row"]
        state = "run"
        why = None
        latest = _later(latest, _row_epoch(row))
        if resume and row is not None:
            kept, why = _kept_check(row, values,
                                    study_db.variant_dir(store_dir, row),
                                    current["signature"])
            if kept is not None and kept.get("ok"):
                state = "reused"
                reused += 1
                derived += 1 if plan["derived"] else 0
            elif why:
                # T-235: a 'done' row whose result is incomplete is re-run.
                state = "incomplete"
                incomplete += 1
                notes.append(result_signature.incomplete_text(why, digest))
        elif row is not None and row.get("status") in ("done", "failed") and \
                result_signature.check_result(
                    study_db.variant_dir(store_dir, row),
                    current["signature"])["ok"]:
            kept_aside += 1
        if state != "reused":
            to_run += 1
        samples_out.append({"param_hash": digest, "state": state,
                            "run_id": (row or {}).get("run_id"),
                            "row_status": (row or {}).get("status"),
                            "reason": why,
                            "legacy_derived": bool(plan["derived"]),
                            "ignored": [{"run_id": item.get("run_id"),
                                         "reason": reason}
                                        for item, reason in plan["ignored"]]})
    line = result_signature.reuse_text(reused, ignored, to_run,
                                       mesh_text=current.get("mesh_text"),
                                       resume=resume, incomplete=incomplete,
                                       kept_aside=kept_aside, label=True)
    if not quiet:
        print("optimize (plan only, nothing solved): doe: %s" % line, flush=True)
        for note in notes:
            print("optimize (plan only): doe: %s" % note, flush=True)
        print("optimize (plan only): result signature %s (%s); %d reused row(s) "
              "proven from pre-signature results"
              % (result_signature.short(current["signature"]),
                 current.get("mesh_text"), derived), flush=True)
    return {"latest_epoch": latest, "phase": "doe", "store": str(store_dir), "samples": len(values_list),
            "reused": reused, "legacy_derived": derived, "to_run": to_run,
            "incomplete": incomplete, "kept_aside": kept_aside,
            "incomplete_notes": notes,
            "ignored": len(ignored), "text": line, "resume": bool(resume),
            "signature": current["signature"],
            "components": current["components"], "mesh": current.get("mesh"),
            "rows": samples_out}


def _row_epoch(row):
    """Latest started/finished time of a store row (UTC ISO) as an epoch,
    or None."""
    latest = None
    for key in ("finished_at", "started_at"):
        value = (row or {}).get(key)
        if not value:
            continue
        try:
            stamp = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        latest = _later(latest, stamp)
    return latest


def _later(first, second):
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def _store_completeness(workdir, entry):
    """T-237: the rows of one optimization.json store entry (infill/verify)
    checked with the T-235 resume rule (_kept_check), read-only:
    {phase, samples, to_run, incomplete, notes, latest_epoch}."""
    store_dir = Path(workdir) / str(entry.get("path") or "")
    signature = entry.get("signature")
    hashes = list(entry.get("hashes") or [])
    out = {"phase": entry.get("phase") or str(entry.get("path")),
           "samples": len(hashes), "to_run": 0, "incomplete": 0, "notes": [],
           "latest_epoch": None}
    rows = []
    if hashes and (store_dir / "study.db").is_file():
        rows = study_db.read_rows(store_dir / "study.db")
    for digest in hashes:
        matches = [row for row in rows if row["param_hash"] == digest and (
            not signature or not row.get("signature")
            or row.get("signature") == signature)]
        row = matches[-1] if matches else None
        if row is None:
            out["to_run"] += 1
            continue
        out["latest_epoch"] = _later(out["latest_epoch"], _row_epoch(row))
        kept, why = _kept_check(row, None, study_db.variant_dir(store_dir, row),
                                signature)
        if kept is None:
            out["to_run"] += 1
            if why:
                out["incomplete"] += 1
                out["notes"].append(result_signature.incomplete_text(why, digest))
    return out


def optimize_completeness(study_path, workdir, samples=OPT_SAMPLES, seed=0):
    """T-237 (G-118): is the optimize stage of ``workdir`` finished? Read-only,
    no FreeCAD document, nothing solved or written.

    Same rules as T-235: the DOE plan-only check (optimize_reuse_plan with
    resume, the run's samples/seed and the current result signature), the
    infill and verify rows optimization.json records (their own stores and
    signatures, _kept_check), and optimization.json itself (missing, or
    older than the latest of those rows). Returns
    {unfinished, to_run, incomplete, phases, notes, optimization: ok|missing|
    stale, reason}. Raises when the plan cannot be computed (the caller keeps
    the recorded stage)."""
    workdir = Path(workdir).resolve()
    opt_path = workdir / "optimization.json"
    phases = []
    notes = []
    latest = None
    plan_error = None
    try:
        doe = optimize_reuse_plan(study_path, workdir, samples=samples, seed=seed,
                                  resume=True, quiet=True)
    except (Exception, SystemExit) as exc:
        doe = None
        plan_error = "%s: %s" % (type(exc).__name__, exc)
    if doe is None and opt_path.is_file():
        raise RuntimeError("optimize plan check failed: %s" % plan_error)
    if doe is not None:
        phases.append({"phase": "doe", "samples": doe["samples"],
                       "to_run": doe["to_run"], "incomplete": doe["incomplete"]})
        notes.extend(doe["incomplete_notes"])
        latest = _later(latest, doe.get("latest_epoch"))
    optimization = None
    state = "missing"
    if opt_path.is_file():
        optimization = _read_optimization(workdir)
        state = "ok"
        for entry in optimization.get("stores") or []:
            if not isinstance(entry, dict) or entry.get("phase") == "doe":
                continue
            phase = _store_completeness(workdir, entry)
            phases.append({key: phase[key] for key in
                           ("phase", "samples", "to_run", "incomplete")})
            notes.extend(phase["notes"])
            latest = _later(latest, phase["latest_epoch"])
        if latest is not None and opt_path.stat().st_mtime + 1.0 < latest:
            state = "stale"
    to_run = sum(item["to_run"] for item in phases)
    incomplete = sum(item["incomplete"] for item in phases)
    reason = None
    if to_run:
        # 'incomplete': a finished row whose result is not usable (T-235);
        # 'unfinished': a row still pending/running (e.g. after Stop).
        reason = "%d optimize sample%s %s %s" % (
            to_run, "" if to_run == 1 else "s", "is" if to_run == 1 else "are",
            "incomplete" if incomplete == to_run else "unfinished")
        if 0 < incomplete < to_run:
            reason += " (%d incomplete)" % incomplete
    elif state == "missing":
        reason = "optimize has not finished (no optimization.json)"
    elif state == "stale":
        reason = "optimization.json is older than the latest optimize results"
    return {"unfinished": bool(reason), "to_run": to_run,
            "incomplete": incomplete, "phases": phases, "notes": notes,
            "optimization": state, "reason": reason, "plan_error": plan_error,
            "workdir": str(workdir)}


def optimize_study(study_path, workdir, seed=0, samples=OPT_SAMPLES, workers=3,
                   selection=None, allow_memory_overcommit=False, timeout=None,
                   resume=False, threads_per_worker=1, doe_indices=None):
    """doe_indices (T-254, Slurm array task): solve only these rows of the
    DOE (the same Latin hypercube as the full run: same seed, same rows),
    write doe-task.json and stop after the DOE phase (no selection)."""
    import hashlib
    import numpy as np
    from OptiFEM.core import doe as doe_mod
    study_path = Path(study_path).resolve()
    workdir = Path(workdir or (study_path.parent / "s5-opt")).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    disk_start = runner.free_disk_bytes(workdir)
    study = _study_load(study_path)
    global _RUN_MESH
    _RUN_MESH = _mesh_metadata(study)
    print("optimize: mesh %s (%s); verify %s"
          % (mesh_settings.text(_RUN_MESH["mesh"]), _RUN_MESH["mesh_source"],
             mesh_settings.text(_RUN_MESH["verify_mesh"])), flush=True)
    # T-223: memory guard for the DOE mesh and, separately, the verify mesh.
    timeout_s, timeout_source = runner.effective_timeout(study, timeout)
    _MEMORY.update({"started": time.time(), "root": str(workdir),
                    "allow_overcommit": bool(allow_memory_overcommit),
                    "verify_workers": None, "resume": bool(resume),
                    "timeout_s": timeout_s, "timeout_source": timeout_source,
                    "threads_per_worker": max(1, int(threads_per_worker or 1)),
                    "stage_workers": None, "threads": None,
                    "stores": {}, "signatures": {}, "stage_name": "optimize"})
    error, _warning = threads_check(threads_per_worker, workers)
    if error:
        raise SystemExit("optimize: cannot start: %s" % error)
    calib = _memory_calibration(workdir, study)
    # T-232 (G-113): the largest DOE sample or parameter-range corner sets
    # the projected peak per run (and the verify estimate), not the base.
    if doe_indices is not None:
        doe_indices = sorted(set(int(item) for item in doe_indices))
        outside = [item for item in doe_indices if not 0 <= item < int(samples)]
        if outside:
            raise SystemExit("optimize: cannot start: --doe-index %s outside 0..%d"
                             % (",".join(str(item) for item in outside),
                                int(samples) - 1))
    volumes = (None if allow_memory_overcommit else
               _optimize_volumes(study, study_path, workdir, samples, seed, calib,
                                 indices=doe_indices))
    try:
        workers, memory_plan = runner.memory_guard(
            study, workers, workdir=workdir, include_verify=doe_indices is None,
            allow_overcommit=allow_memory_overcommit,
            calib=calib,
            volume_fn=lambda: runner.model_volume(
                study, _base_document(study, study_path)), volumes=volumes)
    except runner.RunnerMemoryError as exc:
        raise SystemExit("optimize: cannot start: %s" % exc)
    if memory_plan.get("verify_workers") and not memory_plan.get("overcommit"):
        _MEMORY["verify_workers"] = int(memory_plan["verify_workers"])
    # T-225: the stage actually starts here (the memory guard passed): only
    # now does a launch or --resume clear the previous Stop.
    _clear_stop_flag(workdir)
    print("optimize: timeout per sample %d s (source: %s)%s"
          % (timeout_s, timeout_source, "; resuming (finished samples kept)"
             if resume else ""), flush=True)
    print("optimize: workers %d%s" % (workers, (" (memory: %s)" % memory_plan["message"])
                                      if memory_plan.get("reduced") else ""),
          flush=True)
    _MEMORY["stage_workers"] = int(workers)
    _MEMORY["threads"] = _threads_metadata(threads_per_worker, workers)
    print("optimize: threads: %d per worker \u00d7 %d worker(s) = %d of %d cores; "
          "verify %d thread(s) per run"
          % (_MEMORY["threads"]["threads_per_worker"], int(workers),
             _MEMORY["threads"]["total_threads"], _MEMORY["threads"]["cores"],
             _MEMORY["threads"]["verify_threads"]), flush=True)
    # In memory only: the CLI never writes study.json for the selection (T-212).
    selection_mode, selection_source = resolve_selection(study, study_path, selection)
    print("optimize: selection=%s (source: %s)" % (selection_mode, selection_source),
          flush=True)
    global DISP_LIMIT_MM, STRESS_LIMIT_MPA
    DISP_LIMIT_MM, STRESS_LIMIT_MPA = _resolve_limits(study)
    _scoring_setup(study, study_path, legacy_stress=STRESS_LIMIT_MPA)
    if _scoring_on():
        # T-247: the optimizer's stress target is the utilisation (max over
        # the parts of measure / part limit), so its limit is 1.
        STRESS_LIMIT_MPA = 1.0
        for line in _scoring_lines():
            print("optimize: %s" % line, flush=True)
    min_pareto = _resolve_min_pareto(study)
    nsga_pop, nsga_gens = _resolve_nsga(study)
    from OptiFEM.core import parameters
    space = parameters.build_space(study)
    active = _active_variables(space)
    bounds = _bounds_for(active)
    d = len(active)
    if d < 1:
        raise SystemExit("optimize: no active parameters")
    norm = doe_mod.latin_hypercube(samples, d, seed)
    values_list = [_values_from_norm(space, row) for row in norm]
    hashes = [study_db.canonical_hash(values) for values in values_list]
    if len(set(hashes)) != len(hashes):
        raise SystemExit("optimize: duplicate parameter vectors in DOE")
    sample_hash = hashlib.sha256(json.dumps(sorted(hashes)).encode()).hexdigest()
    store = study_db.RunStore(workdir / "study.db")
    store.put_artifact("optimize/doe", {
        "seed": seed, "n": samples, "d": d,
        "bounds": bounds, "sample_hash": sample_hash,
        "parameters": [v["name"] for v in active]})
    store.close()

    if doe_indices is not None:
        return _doe_task(study, study_path, workdir, values_list, hashes, doe_indices,
                         seed, samples, workers, selection_mode, min_pareto)
    _MEMORY["plan"], _MEMORY["prior"] = _optimize_plan(
        study, workdir, samples, workers, selection_mode, min_pareto)
    _MEMORY["doe_times"] = []
    doe_records = _run_fea(study, study_path, values_list, workdir / "doe", workers)
    doe_records = _signed_records(doe_records, "doe",
                                  "direct candidates" if selection_mode == "direct"
                                  else "surrogate training set")
    materials = _study_material_table(study, study_path)
    X, mass, stress, disp, doe_values = _targets(doe_records, study, space, materials)
    if selection_mode == "direct":
        return _direct_optimize(study, study_path, workdir, doe_records, seed, samples,
                                workers, started, disk_start, sample_hash, bounds,
                                active, d, selection_source)
    if len(X) < 24:
        raise SystemExit("optimize: DOE produced too few FEA results (%d)" % len(X))
    holdout = {
        "mass": _holdout_metrics(X, mass, seed + 1),
        "stress": _holdout_metrics(X, stress, seed + 2),
        "displacement": _holdout_metrics(X, disp, seed + 3),
    }
    doe_X = [list(row) for row in X]
    doe_stress = list(stress)
    from OptiFEM.core import surrogate
    models = (_fit_all(X, mass, seed + 4), _fit_all(X, stress, seed + 5),
              _fit_all(X, disp, seed + 6))
    store = study_db.RunStore(workdir / "study.db")
    store.put_artifact("optimize/fit", {
        "holdout": holdout, "n": len(X),
        "r2_min": min(v["r2"] for v in holdout.values() if v["r2"] is not None)})
    store.close()
    gate_r2 = min(v["r2"] for v in holdout.values() if v["r2"] is not None)
    if gate_r2 < 0.80:
        artifact = _rejection_artifact(holdout, gate_r2, doe_records)
        _write_optimization(workdir, artifact, "surrogate", selection_source)
        print("optimize: rejected (gate R2 %s < 0.80); %d/%d DOE runs failed"
              % (gate_r2, artifact["failed_count"], artifact["fea"]["doe_runs"]),
              file=sys.stderr)
        return 3

    infill = []
    infill_records = []
    infill_rounds, forced = _effective_infill_rounds(
        min_pareto, _resolve_infill_rounds(study))
    if forced:
        print("optimize: min_pareto_points=%d; forcing infill_rounds=0 "
              "(a single-point front needs no enrichment)" % min_pareto,
              file=sys.stderr)
    for round_index in range(1, infill_rounds + 1):
        X_real = [ _values_from_norm(space, row) for row in X ]
        chosen, scores = _acquisition_select(
            models, np.asarray([_norm_from_values(space, v) for v in X_real], float),
            bounds, seed + 100 + round_index, 1000, INFILL_BATCH)
        # map chosen real X back through normalized coordinates
        chosen_values = []
        for row in chosen:
            normalized = [(float(row[i]) - bounds[i][0]) / (bounds[i][1] - bounds[i][0])
                          for i in range(d)]
            chosen_values.append(_values_from_norm(space, normalized))
        records = _run_fea(study, study_path, chosen_values, workdir / ("infill%d" % round_index), workers)
        infill_records.extend(records)
        Xn, mn, sn, dn, _values_n = _targets(records, study, space, materials)
        X.extend(Xn); mass.extend(mn); stress.extend(sn); disp.extend(dn)
        models = (_fit_all(X, mass, seed + 4), _fit_all(X, stress, seed + 5),
                  _fit_all(X, disp, seed + 6))
        infill.append({"round": round_index, "batch": len(records),
                       "acquisition": scores, "ok": sum(1 for r in records if r["ok"]),
                       "holdout": {
                           "mass": _holdout_metrics(X, mass, seed + 1),
                           "stress": _holdout_metrics(X, stress, seed + 2),
                           "displacement": _holdout_metrics(X, disp, seed + 3)}})
        store = study_db.RunStore(workdir / "study.db")
        store.put_artifact("optimize/infill/%d" % round_index, infill[-1])
        store.close()

    if min_pareto <= 1:
        # Fast path: one point is acceptable, so the NSGA search is unnecessary.
        selected = _select_fast_candidate(mass, stress, disp)
        if selected is None:
            raise SystemExit("optimize: no feasible DOE candidate "
                             "(fast path, min_pareto_points<=1)")
        best_index, best_mass = selected
        # _targets already normalises X, so final.X keeps the candidate's
        # normalised row here. The real values are carried separately: feeding
        # the normalised row through _values_from_norm again turned a 14 mm
        # radius into a 0.75 mm one, which gmsh cannot tetrahedralise.
        final = _FastFront([[float(v) for v in X[best_index]]],
                           [[best_mass, float(stress[best_index])]], [True])
        # best_index indexes the successful-record lists, not the DOE batch:
        # values_list[best_index] pointed at a different parameter vector when a
        # DOE run failed, and the verify then solved a different geometry (T-147).
        final_values = [_with_fixed(doe_values[best_index], space)]
        F = np.asarray(final.F, float)
        feasible = np.asarray(final.feasible, bool)
        store = study_db.RunStore(workdir / "study.db")
        store.put_artifact("optimize/nsga", {
            "skipped": True, "reason": "min_pareto_points<=1",
            "candidate": best_index, "mass_kg": best_mass,
            "feasible_candidates": sum(
                1 for m, s, dv in zip(mass, stress, disp)
                if s / STRESS_LIMIT_MPA - 1.0 <= 0 and dv / DISP_LIMIT_MM - 1.0 <= 0),
            "objectives": ["mass_kg", "max_stress_mpa"]})
        store.close()
        print("optimize: fast path (min_pareto_points<=1): picked the minimum-mass "
              "feasible DOE candidate #%d (mass %.6g kg); NSGA skipped"
              % (best_index, best_mass), file=sys.stderr)
    else:
        final = _nsga_surrogate(models, bounds, seed + 7, pop=nsga_pop, gens=nsga_gens)
        F = np.asarray(final.F, float)
        feasible = np.asarray(final.feasible, bool)
        # NSGA searches inside the real bounds, so its X rows are real values;
        # normalise once to build the values dicts the worker expects.
        final_values = [
            _values_from_norm(space, [
                (float(final.X[i][j]) - bounds[j][0]) /
                (bounds[j][1] - bounds[j][0]) for j in range(d)])
            for i in range(len(final.X))]
        store = study_db.RunStore(workdir / "study.db")
        store.put_artifact("optimize/nsga", {
            "pop": nsga_pop, "gens": nsga_gens, "front": len(F),
            "feasible": int(np.sum(feasible)),
            "objectives": ["mass_kg", "max_stress_mpa"]})
        store.close()

    indices = list(range(len(final.X)))
    feasible_idx = [i for i in indices if feasible[i]]
    if not feasible_idx:
        raise SystemExit("optimize: Pareto front has no feasible candidates")
    pool_idx = feasible_idx if len(feasible_idx) >= min_pareto else indices
    if len(pool_idx) < min_pareto:
        raise SystemExit("optimize: Pareto front has fewer than %d candidates"
                         % min_pareto)
    chosen_idx = _select_spread(F[pool_idx], min(12, len(pool_idx)))
    chosen_idx = [pool_idx[i] for i in chosen_idx]
    verify_values = [_with_fixed(final_values[i], space) for i in chosen_idx]
    chosen_hashes = {study_db.canonical_hash(values) for values in verify_values}
    # size/2 produced a gmsh failure ("No tetrahedra in region 1") on the thin
    # tube wall; size/1.5 refines without collapsing the wall (T-129), and the
    # wall itself caps the refinement so a 2.95 mm wall is not asked for a
    # 1.47 mm tetrahedron edge on a 0.75 mm geometry (T-134).
    base_size, fine_mesh, fallback_mesh = _verify_meshes(study)
    # T-250 (G-128): the finest verify mesh that fits the largest of these
    # designs, or skip the verify (the solved rows then stand unverified).
    choice = _verify_mesh_choice(study, study_path, verify_values, workdir / "verify")
    _apply_verify_choice(choice)
    if choice["skipped"]:
        return _surrogate_verify_skipped(study, study_path, workdir, doe_records,
                                         infill_records, materials, choice,
                                         selection_source, started, disk_start)
    fine_mesh = choice["mesh"]
    verify_records = _run_fea(study, study_path, verify_values, workdir / "verify",
                              workers, mesh_override=fine_mesh)
    # A refined mesh can be finer than a thin wall can carry (gmsh: "No
    # tetrahedra in region 1"). _run_fea records that as an ok=False row, so the
    # retry must look at the records, not at exceptions.
    verify_records, verify_mesh_fallback, verify_retried = _retry_mesh_failures(
        verify_records,
        lambda values: _run_fea(study, study_path, values,
                                workdir / "verify_fallback", workers,
                                mesh_override=fallback_mesh))
    mismatched = _selection_mismatch(verify_records, chosen_hashes)
    if mismatched:
        payload = {
            "status": "failed",
            "failure_code": "S008",
            "error": {"type": "SelectionMismatchError",
                      "message": "S008: verification ran %s but the chosen candidate is %s; "
                                 "the verify values drifted from the selected DOE row"
                                 % (", ".join(item[:12] for item in mismatched),
                                    ", ".join(sorted(item[:12] for item in chosen_hashes)))},
            "chosen_hashes": sorted(chosen_hashes),
            "verify_hashes": [record.get("param_hash") for record in verify_records],
        }
        _write_optimization(workdir, payload, "surrogate", selection_source)
        print("optimize: %s" % payload["error"]["message"], file=sys.stderr)
        return 3
    if verify_mesh_fallback:
        print("optimize: verification retried at the study mesh size %.3g for "
              "%d candidate(s): %s" % (base_size, len(verify_retried),
                                       verify_retried), file=sys.stderr)
    elif any(_mesh_error(record) for record in verify_records):
        print("optimize: verification mesh still fails for some candidates; "
              "they are rejected", file=sys.stderr)
    verified = _verified_from_records(verify_records, study, materials)
    non_dominated = []
    for candidate in verified:
        dominated = False
        for other in verified:
            if other is candidate:
                continue
            if (other["mass_kg"] <= candidate["mass_kg"] and
                    _stress_key(other) <= _stress_key(candidate) and
                    (other["mass_kg"] < candidate["mass_kg"] or
                     _stress_key(other) < _stress_key(candidate))):
                dominated = True
                break
        if not dominated:
            non_dominated.append(candidate)
    non_dominated.sort(key=lambda p: p["mass_kg"])
    pareto = [p for p in non_dominated if p["feasible"]]
    distinct = {(round(p["mass_kg"], 12), round(_stress_key(p), 12))
                for p in pareto}
    if len(distinct) < min_pareto:
        artifact = {"status": "failed",
                    "reason": "fewer than %d verified feasible Pareto points" % min_pareto,
                    "verified": len(verified), "non_dominated": len(non_dominated),
                    "feasible_pareto": len(pareto), "distinct": len(distinct),
                    "min_pareto_points": min_pareto,
                    "verify_mesh_fallback": verify_mesh_fallback,
                    "verify_retried": verify_retried}
        _write_optimization(workdir, artifact, "surrogate", selection_source)
        return 3
    Fv = np.asarray([[p["mass_kg"], _stress_key(p)] for p in pareto])
    knee_index, knee_distance = _knee(Fv)
    chosen = pareto[knee_index]
    wall = time.time() - started
    peak_rss = max([r["peak_rss"] for r in doe_records] +
                   [r["peak_rss"] for r in verify_records] + [0])
    artifact = {
        "schema": "optifem/optimization/v1",
        "status": "passed" if gate_r2 >= 0.90 else "passed_with_verification",
        "study": str(study_path), "workdir": str(workdir),
        "doe": {"seed": seed, "n": samples, "d": d, "bounds": bounds,
                "sample_hash": sample_hash, "parameters": [v["name"] for v in active]},
        "fea": _fea_summary(doe_records, infill, verify_records),
        "holdout": holdout, "gate_r2": gate_r2,
        "verify_mesh_fallback": verify_mesh_fallback,
        "verify_retried": verify_retried,
        "nsga": {"pop": 96, "gens": 150, "seed": seed + 7,
                 "front": len(F), "feasible": int(np.sum(feasible))},
        "constraints": _constraints_block(),
        "pareto": pareto,
        "knee": {"index": knee_index, "distance": knee_distance},
        "chosen": chosen,
        "resources": {"wall_s": round(wall, 2), "peak_rss_bytes": int(peak_rss),
                      "disk_per_run_bytes": runner.measured_per_run_bytes(workdir / "doe"),
                      "disk_free_start": disk_start,
                      "disk_free_end": runner.free_disk_bytes(workdir)},
        "determinism": {"sample_hash": sample_hash,
                        "cv_repeat_equal": _holdout_metrics(doe_X, doe_stress, seed + 2) == holdout["stress"],
                        "cv_repeat": {"stress": _holdout_metrics(doe_X, doe_stress, seed + 2)},
                        "note": "DOE holdout repeat must match bit-for-bit; infill points are not in the holdout"},
    }
    _write_optimization(workdir, artifact, "surrogate", selection_source)
    import csv
    with open(workdir / "pareto.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["mass_kg", "max_stress_mpa", "max_displacement_mm",
                         "feasible", "margin_disp_mm", "margin_stress_mpa"])
        for point in pareto:
            writer.writerow([point["mass_kg"], point["max_stress_mpa"],
                             point["max_displacement_mm"], point["feasible"],
                             point["margin_disp_mm"], point["margin_stress_mpa"]])
    store = study_db.RunStore(workdir / "study.db")
    store.put_artifact("optimize/verify", {"n": len(verified),
                                           "non_dominated": len(non_dominated)})
    store.put_artifact("optimize/pareto", {"pareto": pareto,
                                           "knee": {"index": knee_index,
                                                    "distance": knee_distance},
                                           "chosen": chosen})
    store.put_artifact("optimize/summary", artifact)
    store.close()
    print(json.dumps({"status": artifact["status"], "r2_min": gate_r2,
                      "pareto_points": len(pareto),
                      "feasible": len(pareto),
                      "knee": knee_index, "wall_s": round(wall, 2),
                      "workdir": str(workdir)}, indent=2, sort_keys=True))
    return 0 if gate_r2 >= 0.90 else 0




# ---------------------------------------------------------------------------
# F-03 (T-238): mesh convergence stage
# ---------------------------------------------------------------------------

CONVERGE_TARGETS = ("optimum", "baseline")
CONVERGE_FILE = "convergence.json"
CONVERGE_DIR = "convergence"


def _converge_level_dir(index, size):
    return "L%d-%smm" % (int(index), ("%.4g" % float(size)))


def converge_targets(study, workdir, wanted=CONVERGE_TARGETS, optimization=None):
    """(targets, notes, optimization): the chosen optimum of optimization.json
    and the baseline picked by the export rule (nominal design, else the
    first finished DOE row that is not the optimum). Refuses with one line
    when there is no optimum."""
    workdir = Path(workdir)
    if optimization is None:
        optimization = _read_optimization(workdir)
    chosen = optimization.get("chosen") if isinstance(optimization, dict) else None
    if not isinstance(chosen, dict) or not chosen.get("values"):
        raise SystemExit("convergence: cannot start: no chosen optimum in %s; run "
                         "--optimize first" % (workdir / "optimization.json"))
    values = dict(chosen["values"])
    digest = study_db.canonical_hash(values)
    targets = [{"name": "optimum", "values": values, "hash": digest,
                "source": "optimization.json chosen"}]
    notes = []
    if "baseline" in wanted:
        scoped = export_scope(workdir, optimization)["rows"]
        usable = [entry for entry in scoped if entry["row"]["status"] != "done"
                  or Path(entry["result_path"]).is_file()]
        rows = ([entry["row"] for entry in usable if entry["phase"] == "doe"]
                or [entry["row"] for entry in usable])
        selection = (_select_baseline(rows, digest, _nominal_values(study)) if rows
                     else {"source": None, "reason": "no finished optimize rows"})
        if selection.get("source"):
            targets.append({"name": "baseline", "values": selection["values"],
                            "hash": selection["hash"], "source": selection["source"]})
        else:
            notes.append("baseline none: %s" % selection.get("reason"))
    return targets, notes, optimization


def _target_results(workdir, targets, optimization):
    """{hash: result.json} of each target's existing optimize run (read-only):
    the CAD volume per part gives the memory basis of the plan."""
    found = {}
    wanted = {target["hash"] for target in targets}
    try:
        rows = export_scope(workdir, optimization)["rows"]
    except Exception:
        rows = []
    for entry in rows:
        digest = entry["row"]["param_hash"]
        if digest not in wanted or digest in found or entry["row"]["status"] != "done":
            continue
        try:
            found[digest] = json.loads(Path(entry["result_path"]).read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return found


def _target_volumes(study, targets, results, calib=None):
    """mesh_advisor.volume_basis() of the targets from their recorded CAD
    volumes (no FreeCAD needed); None when no volume is known."""
    from OptiFEM.core import mesh_advisor
    samples = []
    for target in targets:
        volumes = (((results.get(target["hash"]) or {}).get("results") or {})
                   .get("mass_cad_volumes_mm3"))
        total = None
        if isinstance(volumes, dict) and volumes:
            try:
                total = sum(float(value) for value in volumes.values())
            except (TypeError, ValueError):
                total = None
        samples.append({"values": target["values"], "hash": target["hash"],
                        "volume_mm3": total})
    base = (calib or {}).get("volume_mm3") or mesh_advisor.study_volume(study)
    if not any(item["volume_mm3"] for item in samples) and not base:
        return None
    # "planned samples": the targets are the designs this stage runs.
    return mesh_advisor.volume_basis(base, samples, source="planned samples")


def converge_plan(study_path, workdir, levels=3, ratio=1.5, targets=CONVERGE_TARGETS,
                  workers=1, info=None, mesh=None):
    """The --converge plan (read-only, nothing solved): levels at the study
    order, each through the memory guard, the ratio limited by memory when
    the finest level does not fit, the cost per level and in total.
    T-245: `mesh` ({size, order}) replaces the effective mesh (the offload
    planner passes the stage's --mesh-size/--mesh-order)."""
    from OptiFEM.core import mesh_advisor
    study_path = Path(study_path).resolve()
    workdir = Path(workdir or (study_path.parent / "s5-opt")).resolve()
    study = _study_load(study_path)
    wanted = mesh
    mesh = dict(mesh_settings.effective_mesh(study))
    mesh.update({key: value for key, value in (wanted or {}).items()
                 if value is not None})
    chosen, notes, optimization = converge_targets(study, workdir, targets)
    calib = _memory_calibration(workdir, study)
    results = _target_results(workdir, chosen, optimization)
    volumes = _target_volumes(study, chosen, results, calib)
    plan = mesh_advisor.convergence_plan(
        float(mesh["size"]), int(mesh["order"]), ratio=ratio, levels=levels,
        targets=len(chosen), workers=workers, calib=calib, info=info,
        contact=mesh_advisor.contact_kind(study), volume_info=volumes)
    plan.update({"schema": "optifem/convergence-plan/v1", "study": str(study_path),
                 "workdir": str(workdir), "mesh_source": mesh_settings.mesh_source(study),
                 "targets": [{key: target[key] for key in ("name", "hash", "source")}
                             for target in chosen],
                 "notes": notes,
                 "calibration": ({key: calib.get(key) for key in
                                  ("k", "size", "order", "elements", "wall_time_s",
                                   "volume_mm3", "rows")} if calib else None)})
    for level in plan.get("levels") or []:
        level["store"] = "%s/%s" % (CONVERGE_DIR,
                                    _converge_level_dir(level["index"], level["size"]))
    _plan_reuse(plan, study, study_path, workdir, chosen, int(mesh["order"]))
    return plan


def _level_reuse(study, base_doc, store, chosen, run_mesh):
    """T-250 (G-139): how many targets of one convergence level have a
    finished result of the current signature in `store` (read-only):
    {finished, targets, signature}."""
    from OptiFEM.core import study_db
    out = {"finished": 0, "targets": len(chosen), "signature": None}
    db = Path(store) / "study.db"
    if not db.is_file() or not chosen:
        return out
    try:
        rows = study_db.read_rows(db)
        current = result_signature.for_study(study, base_doc, mesh=run_mesh)
    except Exception:
        return out
    signature = current.get("signature")
    out["signature"] = signature
    for target in chosen:
        digest = study_db.canonical_hash(target["values"])
        for row in rows:
            if (row.get("param_hash") != digest or row.get("signature") != signature
                    or row.get("status") != "done"):
                continue
            variant = study_db.variant_dir(Path(store), row)
            if result_signature.check_result(variant, signature)["ok"]:
                out["finished"] += 1
                break
    return out


def _plan_reuse(plan, study, study_path, workdir, chosen, order):
    """Mark the levels whose every target already has a finished result of
    the current signature: 'reused (no solve)'; their time leaves the total
    (T-250, G-139: resume/extend a convergence in place). A plan the memory
    guard refused is admitted when every level of the requested ratio is
    reused (nothing would be solved)."""
    from OptiFEM.core import mesh_advisor
    try:
        base_doc = _base_document(study, study_path)
    except Exception:
        base_doc = None
    if plan.get("refuse"):
        sizes = mesh_advisor.convergence_sizes(plan["h0"], plan["ratio_requested"],
                                               plan["levels_requested"])
        infos = [_level_reuse(study, base_doc, Path(workdir) / CONVERGE_DIR /
                              _converge_level_dir(index + 1, size), chosen,
                              {"size": float(size), "order": int(order)})
                 for index, size in enumerate(sizes)]
        if not infos or not all(info["targets"] and info["finished"] == info["targets"]
                                for info in infos):
            return plan
        plan.update(ok=True, refuse=False, ratio=plan["ratio_requested"],
                    ratio_limited=False, total_s=0.0, refused_message=plan.get("message"))
        plan["levels"] = [{
            "index": index + 1, "label": "L%d" % (index + 1), "size": size,
            "order": int(order), "elements": None, "per_run_bytes": None,
            "memory_text": "n/a", "memory_source": "n/a", "workers": 0,
            "runs": len(chosen), "time_per_run_s": None, "time_s": 0.0,
            "probe_first": False, "status": "reused", "deferred": False,
            "decision": "reused", "refuse": False,
            "store": "%s/%s" % (CONVERGE_DIR, _converge_level_dir(index + 1, size))}
            for index, size in enumerate(sizes)]
        plan["cost_line"] = ("Convergence plan: %s mm order %d: every level is already "
                             "finished" % (" / ".join("%.3g" % size for size in sizes),
                                           int(order)))
    reused = []
    for level in plan["levels"]:
        info = _level_reuse(study, base_doc, Path(workdir) / level["store"], chosen,
                            {"size": float(level["size"]), "order": int(order)})
        level["reuse"] = info
        if info["targets"] and info["finished"] == info["targets"]:
            reused.append(level["label"])
            if plan.get("total_s") is not None and level.get("time_s"):
                plan["total_s"] = max(0.0, plan["total_s"] - float(level["time_s"]))
            level["time_s"] = 0.0
            level["decision"] = "reused: %d/%d finished, signature matches (no solve)" % (
                info["finished"], info["targets"])
        elif info["finished"]:
            level["decision"] = "%s; %d/%d finished kept" % (
                level.get("decision"), info["finished"], info["targets"])
    plan["reused_levels"] = reused
    if reused:
        note = "levels %s reused (finished, same signature): no solve" % ", ".join(reused)
        plan["reuse_note"] = note
        plan["cost_line"] = "%s; %s" % (plan.get("cost_line") or "", note)
    return plan


def _required_fos(study, yields, stress_limit):
    """The FOS the stress limit stands for: the Constraints tab's stored FoS,
    else governing yield / stress limit (e.g. 45 / 22.5 = 2)."""
    limits = ((study.get("optimization") or {}).get("limits") or {})
    source = limits.get("stress_source") if isinstance(limits.get("stress_source"),
                                                       dict) else {}
    try:
        value = float(source.get("fos"))
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    governing = (yields or {}).get("governing")
    if governing and stress_limit:
        return float(governing["yield_mpa"]) / float(stress_limit)
    return None


def _part_peaks(result, variant_dir):
    """(per-part peaks, location) of one result: result.json metadata
    (T-238 worker), else derived from the run's job.inp + job.frd."""
    from OptiFEM.core import extract
    metrics = (result or {}).get("results") or {}
    peaks = metrics.get("max_stress_by_part_mpa")
    location = metrics.get("max_stress_location")
    if isinstance(peaks, dict) and peaks:
        return peaks, location
    run = Path(variant_dir) / "run" if variant_dir else None
    if run is None:
        return {}, None
    try:
        info = extract.part_stress_files(run / "job.inp", run / "job.frd")
    except Exception:
        info = None
    compact = extract.compact_part_stress(info)
    return compact.get("max_stress_by_part_mpa") or {}, compact.get("max_stress_location")


def _level_values(record, yields, d_ref=None):
    """Quantities of one target at one level from its record, or None."""
    from OptiFEM.core import materials as materials_mod
    if not record or not record.get("ok") or not record.get("result"):
        return None, None, None
    metrics = record["result"].get("results") or {}
    variant_dir = Path(record["result_path"]).parent.parent \
        if record.get("result_path") else None
    if _scoring_on():
        return _level_values_scored(record, yields, metrics, d_ref)
    peaks, location = _part_peaks(record["result"], variant_dir)
    values = {"max_displacement_mm": metrics.get("max_displacement_mm"),
              "mass_kg": metrics.get("mass_kg"),
              "max_stress_mpa": metrics.get("max_stress_mpa")}
    for part, peak in (peaks or {}).items():
        values["max_stress_mpa:%s" % part] = peak
    fos = materials_mod.fos_by_part(yields, peaks, overall=metrics.get("max_stress_mpa"))
    values["min_fos"] = (fos.get("min") or {}).get("fos")
    if location:
        from OptiFEM.core import extract
        location = dict(location, text=extract.LOCATION_TEXT.get(
            location.get("location"), location.get("location")))
    return values, fos, location


def _level_values_scored(record, yields, metrics, d_ref=None):
    """T-247: per-part values of the study's stress measure (M1/M2) at one
    convergence level; min FOS = min yield / measure; the raw peaks are kept
    as information ('raw_mpa:<part>'), not assessed."""
    from OptiFEM.core import materials as materials_mod
    evaluation = _stress_eval(record["result"], record.get("result_path"), d_ref=d_ref)
    if not evaluation["scored"]:
        print("convergence: %s: %s" % (str(record.get("param_hash") or "")[:12],
                                       evaluation["note"]), flush=True)
        return None, None, None
    values = {"max_displacement_mm": metrics.get("max_displacement_mm"),
              "mass_kg": metrics.get("mass_kg"),
              "max_stress_mpa": metrics.get("max_stress_mpa"),
              "stress_utilisation": evaluation["utilisation"],
              "governing_part": evaluation["governing"]}
    measured = {}
    for part, item in (evaluation["parts"] or {}).items():
        values["max_stress_mpa:%s" % part] = item["value_mpa"]
        values["raw_mpa:%s" % part] = item["raw_mpa"]
        if item["value_mpa"] is not None:
            measured[part] = item["value_mpa"]
    fos = materials_mod.fos_by_part(yields, measured)
    values["min_fos"] = (fos.get("min") or {}).get("fos")
    location = None
    governing = (evaluation["parts"] or {}).get(evaluation["governing"]) or {}
    check = ((record["result"].get("results") or {}).get("stress_check") or {})
    row = (check.get("parts") or {}).get(evaluation["governing"]) or {}
    where = row.get("m1_location") if governing.get("measure") == "peak_away_from_edges" \
        else None
    if where:
        location = {"part": evaluation["governing"], "node": where.get("node"),
                    "xyz": where.get("xyz"), "location": "away from singular zones",
                    "text": "%.3g mm from the nearest %s zone (d %.3g mm)"
                            % (where.get("zone_distance_mm") or 0.0,
                               where.get("nearest_zone") or "singular",
                               row.get("d_mm") or 0.0),
                    "value_mpa": governing.get("value_mpa")}
    return values, fos, location


def _store_rows(store_dir):
    try:
        return {row["param_hash"]: row
                for row in study_db.read_rows(Path(store_dir) / "study.db")}
    except Exception:
        return {}


def _verify_order_note(optimization, order):
    verify = (optimization or {}).get("verify_mesh") or {}
    try:
        verify_order = int(verify.get("order"))
    except (TypeError, ValueError):
        return None
    if verify_order == int(order):
        return None
    return ("The optimize verify mesh (%s) runs order %d while the study mesh is "
            "order %d: the verify run mixes orders. Matching orders are recommended "
            "(outline section 7); the verify rule is unchanged here."
            % (mesh_settings.text(verify), verify_order, int(order)))


def converge_study(study_path, workdir, levels=3, ratio=1.5,
                   targets=CONVERGE_TARGETS, workers=1, threads_per_worker=1,
                   timeout=None, resume=False, info=None):
    """F-03: re-solve the chosen optimum and the baseline at three mesh levels
    of the study order (h0, h0/r, h0/r^2) in workdir/convergence/, then
    Richardson/GCI per quantity, verdicts and convergence.json at the
    workdir root. Every level goes through the memory guard (probe first on
    the finest); --resume keeps finished levels (same result signature)."""
    from OptiFEM.core import convergence as conv
    from OptiFEM.core import materials as materials_mod
    from OptiFEM.core import mesh_advisor
    study_path = Path(study_path).resolve()
    workdir = Path(workdir or (study_path.parent / "s5-opt")).resolve()
    started = time.time()
    study = _study_load(study_path)
    mesh = mesh_settings.effective_mesh(study)
    order = int(mesh["order"])
    if (workdir / CONVERGE_FILE).is_file() and not resume:
        # T-250 (G-139): a folder that holds convergence results is
        # continued in place: finished levels of the same signature are
        # kept, never re-solved or overwritten.
        resume = True
        print("convergence: %s holds convergence results: finished levels with the "
              "same signature are kept (resume)" % workdir, flush=True)
    plan = converge_plan(study_path, workdir, levels, ratio, targets, workers, info=info)
    for line in mesh_advisor.convergence_plan_lines(plan):
        print("convergence: %s" % line, flush=True)
    for note in plan.get("notes") or []:
        print("convergence: %s" % note, flush=True)
    if plan.get("refuse"):
        raise SystemExit("convergence: cannot start: %s" % plan["message"])
    chosen, _notes, optimization = converge_targets(study, workdir, targets)
    _scoring_setup(study, study_path, legacy_stress=_resolve_limits(study)[1])
    for line in _scoring_lines():
        print("convergence: %s; the finer levels keep the coarsest level's zones "
              "(d in mm)" % line if line.startswith("stress measure") else
              "convergence: %s" % line, flush=True)
    timeout_s, timeout_source = runner.effective_timeout(study, timeout)
    first_time = (plan["levels"][0].get("time_per_run_s") or None)
    stage_plan = []
    for level in plan["levels"]:
        scale = ((level.get("time_per_run_s") or 0) / first_time) if first_time else 1.0
        stage_plan.append({"id": Path(level["store"]).name, "phase": "convergence",
                           "total": len(chosen), "workers": max(1, level["workers"]),
                           "scale": round(float(scale or 1.0), 4)})
    _MEMORY.update({"started": time.time(), "root": str(workdir),
                    "allow_overcommit": False, "verify_workers": None,
                    "resume": bool(resume), "timeout_s": timeout_s,
                    "timeout_source": timeout_source,
                    "threads_per_worker": max(1, int(threads_per_worker or 1)),
                    "stage_workers": int(workers), "stores": {}, "signatures": {},
                    "stage_name": "convergence", "plan": stage_plan,
                    "prior": ({"time_per_run_s": first_time,
                               "source": "convergence plan estimate"}
                              if first_time else None),
                    "threads": _threads_metadata(threads_per_worker, workers)})
    # The stage starts here (the plan passed the guard): clear an old Stop.
    _clear_stop_flag(workdir)
    print("convergence: timeout per sample %d s (source: %s)%s"
          % (timeout_s, timeout_source,
             "; resuming (finished levels kept)" if resume else ""), flush=True)
    volumes = {}
    for item in ((_target_volumes(study, chosen, _target_results(
            workdir, chosen, optimization)) or {}).get("per_sample") or {}).items():
        volumes[item[0]] = item[1]
    ordered = sorted(chosen, key=lambda target: -float(volumes.get(target["hash"]) or 0))
    level_runs = []
    sizes = [float(level["size"]) for level in plan["levels"]]
    refused_before = None
    for index, level in enumerate(plan["levels"]):
        store = workdir / level["store"]
        run_mesh = {"size": float(level["size"]), "order": order}
        if refused_before is not None:
            # A coarser level was refused: a finer one never starts.
            text = ("not started: %s was refused before it started (memory)"
                    % refused_before)
            print("convergence: level %s %s" % (level["label"], text), flush=True)
            level_runs.append({"level": level, "store": store, "status": "refused",
                               "reason": text, "records": [], "signature": None})
            continue
        if index > 0 and _scoring_on() and level_runs:
            # T-247: the finer levels judge the coarsest level's zones (d in
            # mm), so M1 is the same quantity on every level.
            for target in chosen:
                ref = _row_stress_check(level_runs[0]["records"], target["values"])
                if ref is not None:
                    _SCORING["d_ref"][target["hash"]] = ref
        if index > 0 and level.get("status") != "reused" and not (
                (level.get("reuse") or {}).get("targets")
                and level["reuse"]["finished"] == level["reuse"]["targets"]):
            # T-245 (G-129) probe-and-re-plan: the levels solved so far are
            # measured now; this level is re-planned from those measurements
            # and refused with the measured numbers before it starts.
            replan = _converge_replan(study, workdir, chosen, optimization, sizes,
                                      order, index, workers, info)
            for line in replan.get("lines") or []:
                print("convergence: re-plan: %s" % line, flush=True)
            if not replan.get("ok"):
                refused_before = level["label"]
                text = replan["message"]
                print("convergence: level %s refused: %s" % (level["label"], text),
                      flush=True)
                level_runs.append({"level": dict(level, decision="refused (re-plan)"),
                                   "store": store, "status": "refused",
                                   "reason": text, "records": [], "signature": None,
                                   "replan": replan.get("summary")})
                continue
            level = dict(level, decision=replan["levels"][index]["decision"],
                         workers=max(1, int((replan["levels"][index].get("plan") or {})
                                            .get("workers") or 1)))
        print("convergence: level %s: %g mm order %d (%s)"
              % (level["label"], level["size"], order, level["decision"]), flush=True)
        status, reason, records = "done", None, []
        try:
            if level.get("probe_first") and len(ordered) > 1:
                # Probe first on the finest level: the largest target alone,
                # then the rest at the workers its measured peak allows.
                print("convergence: level %s: probe first (%s alone)"
                      % (level["label"], ordered[0]["name"]), flush=True)
                records = _run_fea(study, study_path, [ordered[0]["values"]], store, 1,
                                   mesh_override=run_mesh, kind="convergence")
                saved = _MEMORY.get("resume")
                _MEMORY["resume"] = True  # keep the probe's finished row
                try:
                    records = _run_fea(study, study_path,
                                       [target["values"] for target in ordered],
                                       store, max(1, int(workers)),
                                       mesh_override=run_mesh, kind="convergence")
                finally:
                    _MEMORY["resume"] = saved
            else:
                records = _run_fea(study, study_path,
                                   [target["values"] for target in ordered], store,
                                   max(1, min(int(workers), int(level["workers"] or 1))),
                                   mesh_override=run_mesh, kind="convergence")
        except SystemExit as exc:
            text = str(exc.code if exc.code is not None else "")
            if "stopped by user" in text.lower() or not (
                    "cannot continue (memory" in text or "cannot start" in text):
                raise
            status, reason = "refused", text
            print("convergence: level %s refused: %s" % (level["label"], text),
                  flush=True)
        level_runs.append({"level": level, "store": store, "status": status,
                           "reason": reason, "records": records,
                           "signature": ((_MEMORY.get("signatures") or {}).get(
                               "convergence") or {}).get("signature")})
        _MEMORY.get("signatures", {}).pop("convergence", None)
    payload = _convergence_payload(study, study_path, workdir, plan, chosen,
                                   level_runs, optimization, started)
    archived = archive_convergence(workdir)
    if archived:
        payload.setdefault("notes", []).append(
            "the earlier convergence.json is kept as %s" % archived.name)
        print("convergence: earlier convergence.json archived as %s" % archived.name,
              flush=True)
    (workdir / CONVERGE_FILE).write_text(json.dumps(payload, indent=2) + chr(10),
                                         encoding="utf-8")
    print("convergence: %s" % conv.results_line(payload), flush=True)
    for target in payload["targets"]:
        print("convergence: %s: %s" % (target["name"], target["verdict"]), flush=True)
        for item in target["quantities"]:
            print("convergence:   %s" % _quantity_line(item), flush=True)
    print("convergence: overall %s; %s" % (payload["overall"]["verdict"],
                                           payload["recommendation"]["text"]), flush=True)
    print("convergence: wrote %s" % (workdir / CONVERGE_FILE), flush=True)
    return 0


def archive_convergence(workdir, now=None):
    """T-250 (G-139): move workdir/convergence.json to
    convergence.<utc>.json (never overwriting an archive); returns the new
    path or None when there was none."""
    current = Path(workdir) / CONVERGE_FILE
    if not current.is_file():
        return None
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    target = current.with_name("convergence.%s.json" % stamp)
    index = 1
    while target.exists():
        index += 1
        target = current.with_name("convergence.%s-%d.json" % (stamp, index))
    os.replace(str(current), str(target))
    return target


def apply_converge_seed(seed, workdir, study_path=None):
    """T-245 (G-136): copy a converge seed (optimization.json, study stores,
    variant results and measurement records of a working folder) into
    workdir when it holds no optimization.json yet; existing files are
    never overwritten. 'auto' is <study dir>/../seed/work (the package
    layout). Returns the number of files copied (0 when nothing to do)."""
    import shutil
    if not seed:
        return 0
    if str(seed) == "auto":
        if not study_path:
            return 0
        seed = Path(study_path).resolve().parent.parent / "seed" / "work"
    seed = Path(seed)
    workdir = Path(workdir)
    if (workdir / "optimization.json").is_file():
        print("convergence: seed not applied (%s already holds optimization.json)"
              % workdir, flush=True)
        return 0
    if not (seed / "optimization.json").is_file():
        print("convergence: no seed at %s" % seed, flush=True)
        return 0
    copied = 0
    for path in sorted(seed.rglob("*")):
        if not path.is_file():
            continue
        target = workdir / path.relative_to(seed)
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(path), str(target))
        copied += 1
    print("convergence: seeded %s with %d file(s) from %s (optimization, study stores "
          "and measurement records of the local working folder)"
          % (workdir, copied, seed), flush=True)
    return copied


def _converge_replan(study, workdir, chosen, optimization, sizes, order, next_index,
                     workers, info=None):
    """T-245: re-plan the convergence levels from `next_index` on with the
    measurements taken so far (fresh calibration of the working folder, its
    convergence levels included). {ok, message, levels, lines, summary}."""
    from OptiFEM.core import mesh_advisor
    calib = _memory_calibration(workdir, study)
    volumes = _target_volumes(study, chosen, _target_results(workdir, chosen,
                                                             optimization), calib)
    out = mesh_advisor.convergence_replan(
        sizes, order, next_index, targets=len(chosen), workers=workers, calib=calib,
        info=info, contact=mesh_advisor.contact_kind(study), volume_info=volumes)
    lines = []
    for item in out["levels"]:
        if item["status"] == "done":
            lines.append("%s %g mm: %s" % (item["label"], item["size"], item["decision"]))
            continue
        lines.append("%s %g mm: ~%s elements, ~%s per run (%s): %s"
                     % (item["label"], item["size"],
                        "{:,}".format(int(item["elements"] or 0)),
                        item["memory_text"], item.get("basis_label"),
                        item["decision"]))
    out["lines"] = lines
    out["summary"] = [{key: item.get(key) for key in (
        "label", "size", "status", "elements", "per_run_bytes", "lower_bound_bytes",
        "budget_bytes", "basis_label", "decision")} for item in out["levels"]]
    return out


def _quantity_line(item):
    from OptiFEM.core import convergence as conv
    values = " / ".join("n/a" if value is None else "%.6g" % value
                        for value in item.get("values") or [])
    if item.get("status") == "singular":
        tail = conv.SINGULAR_TEXT
    elif item.get("extrapolated") is not None and item.get("delta_pct") is not None:
        tail = "extrapolated %.6g, delta %.2f%%, p %s, GCI %s, %s" % (
            item["extrapolated"], item["delta_pct"],
            "%.3g" % item["p"] if item.get("p") is not None else "n/a",
            "%.2f%%" % item["gci_pct"] if item.get("gci_pct") is not None else "n/a",
            item.get("status"))
    else:
        tail = "%s (%s)" % (item.get("status"), item.get("text"))
    flags = ("; " + "; ".join(item["flags"])) if item.get("flags") else ""
    return "%s [%s]: %s -> %s%s" % (item.get("label"), item.get("unit"), values,
                                     tail, flags)


def _convergence_payload(study, study_path, workdir, plan, targets, level_runs,
                         optimization, started):
    from OptiFEM.core import convergence as conv
    from OptiFEM.core import materials as materials_mod
    order = int(plan["order"])
    sizes = [float(run["level"]["size"]) for run in level_runs]
    yields = materials_mod.part_yields(study, Path(study_path).parent)
    disp_limit, stress_limit = _resolve_limits(study)
    required_fos = _required_fos(study, yields, stress_limit)
    limits = {"max_displacement_mm": disp_limit, "max_stress_mpa": stress_limit,
              "required_fos": required_fos}
    measure_kind = None
    if _scoring_on():
        # T-247: per-part limits of the study's stress limit.
        measure_kind = (_SCORING.get("measure") or {}).get("kind")
        if (_SCORING.get("limit") or {}).get("kind") == "per_part_fos":
            limits["required_fos"] = float(_SCORING["limit"]["fos"])
        for part, (value, _y, _why) in _part_limit_table().items():
            limits[conv.PART_LIMIT_PREFIX + part] = value
    parts = [item["part"] for item in yields.get("parts") or []
             if item.get("part") != "model"]
    has_yield = any(item.get("yield_mpa") for item in yields.get("parts") or [])
    levels_out = []
    rows_by_level = []
    for run in level_runs:
        rows_by_level.append(_store_rows(run["store"]))
    by_target = []
    for target in targets:
        level_values = []
        fos_fine = None
        location = None
        ok = True
        reference = None
        for index, run in enumerate(level_runs):
            record = next((item for item in run["records"]
                           if item.get("param_hash") == target["hash"]), None)
            values, fos, where = _level_values(record, yields,
                                               d_ref=reference if index else None)
            if index == 0 and _scoring_on():
                reference = _row_stress_check(run["records"], target["values"])
            if values is None:
                ok = False
            level_values.append(values)
            if values is not None:
                fos_fine, location = fos, where or location
        assessed = conv.assess_target(target["name"], level_values, sizes, order,
                                      limits, parts=parts, levels_ok=ok,
                                      fos=has_yield, measure=measure_kind)
        stress = next((item for item in assessed["quantities"]
                       if item["key"] == "max_stress_mpa"), {})
        note = None
        if location:
            note = ("max von Mises node lies %s (%s, node %s at %s)"
                    % (location.get("text"), location.get("part"), location.get("node"),
                       ", ".join("%.3g" % value for value in location.get("xyz") or [])))
            if stress.get("status") == "singular":
                note = "%s at the finest level: %s" % (conv.SINGULAR_TEXT, note)
        by_target.append(dict(target, verdict=assessed["verdict"],
                              quantities=assessed["quantities"],
                              location=location, singular_note=note,
                              fos=fos_fine, levels=[
                                  {"label": run["level"]["label"],
                                   "size": run["level"]["size"],
                                   "status": run["status"],
                                   "values": level_values[index]}
                                  for index, run in enumerate(level_runs)]))
    for index, run in enumerate(level_runs):
        rows = rows_by_level[index]
        elements, walls, peaks = {}, [], []
        for target in targets:
            record = next((item for item in run["records"]
                           if item.get("param_hash") == target["hash"]), None)
            result = (record or {}).get("result") or {}
            elements[target["name"]] = (result.get("mesh") or {}).get("elements")
            row = rows.get(target["hash"]) or {}
            wall = row.get("wall_time") or (record or {}).get("wall")
            if wall:
                walls.append(float(wall))
            peak = row.get("peak_rss_bytes") or (record or {}).get("peak_rss")
            if peak:
                peaks.append(int(peak))
        levels_out.append({"label": run["level"]["label"], "size": run["level"]["size"],
                           "order": order, "store": run["level"]["store"],
                           "status": run["status"], "reason": run["reason"],
                           "elements": elements,
                           "wall_s": round(sum(walls), 2) if walls else None,
                           "wall_per_run_s": (sorted(walls)[len(walls) // 2]
                                              if walls else None),
                           "peak_rss_bytes": max(peaks) if peaks else None,
                           "guard": run["level"].get("decision"),
                           "signature": run.get("signature")})
    finest = None
    for level in reversed(levels_out):
        if level["status"] == "done":
            finest = {"size": level["size"], "order": order,
                      "per_run_s": level.get("wall_per_run_s")}
            break
    feasible = (optimization or {}).get("feasible_count")
    if feasible is None:
        feasible = sum(1 for point in (optimization or {}).get("pareto") or []
                       if point.get("feasible"))
    optimum_location = (by_target[0].get("location") or {}).get("location") \
        if by_target else None
    advice = conv.recommendation(
        by_target, finest=finest, finalists=feasible or None,
        per_run_s=(finest or {}).get("per_run_s")
        or (plan["levels"][-1].get("time_per_run_s") if plan.get("levels") else None),
        workers=_MEMORY.get("stage_workers") or 1,
        location=("at the %s" % optimum_location) if optimum_location else None)
    overall = advice["verdict"]
    return {
        "schema": conv.SCHEMA, "created": _iso(), "study": str(study_path),
        "workdir": str(workdir),
        "mesh": {"size": plan["h0"], "order": order,
                 "source": plan.get("mesh_source")},
        "ratio_requested": plan["ratio_requested"], "ratio": plan["ratio"],
        "ratio_limited": bool(plan["ratio_limited"]), "note": plan.get("note"),
        "levels": levels_out, "targets": by_target,
        "optimum_hash": targets[0]["hash"] if targets else None,
        "limits": limits,
        "yields": {"source": yields.get("source"), "override": yields.get("override"),
                   "parts": yields.get("parts"), "governing": yields.get("governing")},
        "overall": {"verdict": overall,
                    "text": "%s (%s)" % (overall, ", ".join(
                        "%s %s" % (target["name"], target["verdict"])
                        for target in by_target))},
        "recommendation": advice,
        "verify_order_note": _verify_order_note(optimization, order),
        "plan": {key: plan.get(key) for key in ("levels", "total_s", "cost_line",
                                                "ratio", "ratio_requested",
                                                "ratio_limited", "note",
                                                "volume_basis", "calibration")},
        "notes": list(plan.get("notes") or []),
        "method": {"richardson": "observed p from three levels (general ratios), "
                                 "clamped to [%.1f, 2*order]" % conv.P_MIN,
                   "gci": "GCI_fine, Fs = %.2f (Roache)" % conv.FS,
                   "tolerance": "min(5%, 1/3 of the remaining margin)",
                   "stress": ("peak = raw nodal max (overall and per part ELSET)"
                              if not _scoring_on() else
                              "per part: %s; the finer levels keep the coarsest "
                              "level's singular zones (d in mm); raw peaks are "
                              "recorded, not assessed"
                              % _scoring_measure_text())},
        **({"stress_scoring": {"measure": _SCORING["measure"],
                               "limit": _SCORING["limit"]}} if _scoring_on() else {}),
        "wall_s": round(time.time() - started, 2),
    }


# ---------------------------------------------------------------------------
# T-247 (B-007): --rescore (new stress scoring of solved rows, no solving)
# ---------------------------------------------------------------------------

RESCORE_FILE = "rescore.json"


def _rescore_stores(workdir):
    """Study stores of a working folder in scoring order: DOE/pilot/infill
    first (auto zones), then verify (the DOE row's zones), then the
    convergence levels coarse -> fine (the coarsest level's zones)."""
    workdir = Path(workdir)
    stores = []
    for path in sorted(workdir.rglob("study.db")):
        relative = path.parent.relative_to(workdir).as_posix()
        parts = relative.split("/")
        if any(part in ("offload", "campaign", "seed") or part.endswith(".aside")
               or "aside" in part for part in parts):
            continue
        if "variants" in parts:
            continue
        stores.append(path.parent)

    def rank(store):
        name = store.relative_to(workdir).as_posix()
        if name.startswith("verify"):
            return (2, name)
        if name.startswith("convergence"):
            level = name.split("/")[-1]
            try:
                index = int(level.split("-")[0].lstrip("L"))
            except ValueError:
                index = 99
            return (3, "%03d" % index, name)
        return (1, name)
    return sorted(stores, key=rank)


def _rescore_signature(variant, study):
    """(new signature info, old signature) for a rescored row: the row's
    recorded solve components with the study's scoring component."""
    recorded = result_signature.recorded_info(variant)
    if not recorded or not isinstance(recorded.get("components"), dict):
        return None, None
    comps = result_signature.with_scoring(recorded["components"], study)
    return ({"signature": result_signature.signature_of(comps),
             "version": recorded.get("version", result_signature.VERSION),
             "components": dict(comps), "mesh": recorded.get("mesh"),
             "strategy": recorded.get("strategy")}, recorded.get("signature"))


def _resign_row(store_dir, variant, run_id, info, old):
    """Write the rescored signature into result.json, job.json and study.db."""
    for path in (variant / "run" / "result.json", variant / "job.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        recorded = data.get("result_signature")
        if not isinstance(recorded, dict):
            continue
        recorded.update({"signature": info["signature"],
                         "components": info["components"]})
        data["result_signature"] = recorded
        if path.name == "job.json":
            # job.json must stay older than result.json (T-235 freshness).
            stat = path.stat()
            _write_json_atomic(path, data)
            os.utime(str(path), ns=(stat.st_atime_ns, stat.st_mtime_ns))
        else:
            _write_json_atomic(path, data)
    connection = sqlite3.connect(str(Path(store_dir) / "study.db"), timeout=30)
    try:
        with connection:
            cursor = connection.execute(
                "UPDATE runs SET signature = ? WHERE run_id = ? AND "
                "IFNULL(signature, '') = IFNULL(?, '')", (info["signature"], run_id, old))
        return cursor.rowcount == 1
    except sqlite3.IntegrityError:
        return False
    finally:
        connection.close()


def _rescore_optimization(workdir, rows_out):
    """Keep optimization.json pointing at the rescored rows: each recorded
    store (and the recorded result signatures) moves to the scoring signature
    its rows got; the chosen point and the Pareto points get the rescored
    stress fields and feasibility (the solve-time value is kept as
    'feasible_at_solve'); a 'rescored' block says what changed."""
    path = Path(workdir) / "optimization.json"
    try:
        optimization = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    moved = {}
    for item in rows_out:
        if item.get("status") == "rescored" and item.get("signature"):
            moved.setdefault(item["store"], {})[item["param_hash"]] = item
    renamed = {}
    for store in optimization.get("stores") or []:
        rows = moved.get(Path(str(store.get("path") or "")).as_posix())
        if not rows:
            continue
        signatures = {item["signature"] for item in rows.values()}
        if len(signatures) == 1:
            new = signatures.pop()
            if store.get("signature") and store["signature"] != new:
                renamed[store["signature"]] = new
            store["signature"] = new
    for key in ("result_signature", "verify_result_signature"):
        recorded = optimization.get(key)
        if isinstance(recorded, dict) and recorded.get("signature") in renamed:
            recorded["signature"] = renamed[recorded["signature"]]
            if isinstance(recorded.get("components"), dict):
                recorded["components"] = dict(result_signature.with_scoring(
                    recorded["components"], {"optimization": {
                        "stress_measure": _SCORING["measure"],
                        "stress_limit": _SCORING["limit"]}}))
    verified = {}
    for name, rows in moved.items():
        if name.startswith("verify"):
            verified.update(rows)
    points = [optimization.get("chosen")] + list(optimization.get("pareto") or [])
    for point in points:
        if not isinstance(point, dict) or not isinstance(point.get("values"), dict):
            continue
        item = verified.get(study_db.canonical_hash(point["values"]))
        if item is None:
            continue
        point.setdefault("feasible_at_solve", point.get("feasible"))
        for key in ("stress_measure", "stress_mpa", "stress_limit_mpa",
                    "stress_utilisation", "governing_part", "stress_by_part",
                    "stress_scored", "stress_note"):
            point[key] = item.get(key)
        point["feasible"] = bool(item.get("feasible"))
        if item.get("stress_limit_mpa") is not None and item.get("stress_mpa") is not None:
            point["margin_stress_mpa"] = item["stress_limit_mpa"] - item["stress_mpa"]
    optimization["constraints_at_solve"] = optimization.get("constraints")
    optimization["constraints"] = _constraints_block()
    optimization["rescored"] = {
        "created": _iso(), "measure": _SCORING["measure"], "limit": _SCORING["limit"],
        "note": "rescored with run_study.py --rescore (no solving); the selection "
                "itself was made with the solve-time scoring (constraints_at_solve); "
                "feasible is the rescored value, feasible_at_solve the original"}
    _write_json_atomic(path, optimization)
    return optimization


def rescore_study(study_path, workdir, write=True):
    """T-247: recompute the stress measures and feasibility of every solved
    row of a working folder with the study's stress measure and limits, from
    each row's run/job.inp + job.frd; no solving. Rows whose raw files are not
    here are listed as 'needs re-solve' (rescore them where the files are,
    e.g. on the offload host), never given a default. Rescored rows get the
    study's scoring signature (their solve components are unchanged), so the
    optimizer, export and report treat them like rows scored at solve time.
    Writes <workdir>/rescore.json."""
    study_path = Path(study_path).resolve()
    workdir = Path(workdir).resolve()
    study = _study_load(study_path)
    global DISP_LIMIT_MM, STRESS_LIMIT_MPA
    DISP_LIMIT_MM, legacy = _resolve_limits(study)
    _scoring_setup(study, study_path, legacy_stress=legacy)
    if not _scoring_on():
        print("rescore: the study scores the raw peak against one limit (default); "
              "nothing to rescore", flush=True)
        return 0
    for line in _scoring_lines():
        print("rescore: %s" % line, flush=True)
    rows_out, refs = [], {}
    counts = {"rescored": 0, "needs_resolve": 0, "failed": 0, "not_done": 0,
              "resigned": 0}
    for store_dir in _rescore_stores(workdir):
        name = store_dir.relative_to(workdir).as_posix() or "."
        try:
            rows = study_db.read_rows(store_dir / "study.db")
        except sqlite3.Error as exc:
            print("rescore: %s: store unreadable (%s)" % (name, exc), flush=True)
            continue
        level = name.split("/")[-1] if name.startswith("convergence") else None
        for row in rows:
            if row.get("status") != "done":
                counts["not_done"] += 1
                continue
            variant = study_db.variant_dir(store_dir, row)
            result_path = variant / "run" / "result.json"
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                counts["failed"] += 1
                rows_out.append({"store": name, "param_hash": row["param_hash"],
                                 "status": "no result.json"})
                continue
            d_ref = None
            if name.startswith("verify"):
                d_ref = refs.get(("doe", row["param_hash"]))
            elif level and not level.startswith("L1-"):
                d_ref = refs.get(("L1", row["param_hash"]))
            try:
                check, note = _ensure_stress_check(result_path, payload, d_ref=d_ref,
                                                   write=write, force=True)
            except Exception as exc:
                check, note = None, "failed: %s: %s" % (type(exc).__name__, exc)
            values = json.loads(row.get("parameters") or "{}")
            item = {"store": name, "param_hash": row["param_hash"], "values": values,
                    "mass_kg": (payload.get("results") or {}).get("mass_kg"),
                    "max_displacement_mm": (payload.get("results") or {})
                    .get("max_displacement_mm"),
                    "raw_mpa": (payload.get("results") or {}).get("max_stress_mpa"),
                    "mesh": result_signature.describe_result(payload)}
            if check is None:
                key = "needs_resolve" if note and note.startswith("needs re-solve") \
                    else "failed"
                counts[key] += 1
                item.update(status="needs re-solve" if key == "needs_resolve"
                            else "failed", note=note)
                rows_out.append(item)
                continue
            counts["rescored"] += 1
            if name in ("doe", ".") or name.startswith("pilot"):
                refs.setdefault(("doe", row["param_hash"]), check)
            if level and level.startswith("L1-"):
                refs[("L1", row["param_hash"])] = check
            evaluation = _stress_eval(payload, None)
            disp = item["max_displacement_mm"]
            item.update(_stress_fields(evaluation))
            item["status"] = "rescored"
            item["feasible"] = bool(evaluation["scored"] and disp is not None
                                    and evaluation["utilisation"] <= 1.0
                                    and float(disp) <= DISP_LIMIT_MM)
            item["d_reference"] = bool(check.get("d_reference"))
            if write:
                info, old = _rescore_signature(variant, study)
                if info is not None and info["signature"] != old:
                    if _resign_row(store_dir, variant, row["run_id"], info, old):
                        counts["resigned"] += 1
                    else:
                        item["signature_note"] = ("signature not updated (a row of "
                                                  "the new signature exists)")
                item["signature"] = (info or {}).get("signature")
            rows_out.append(item)
    if write:
        _rescore_optimization(workdir, rows_out)
    doe = [item for item in rows_out if item.get("store") == "doe"
           and item.get("status") == "rescored"]
    feasible = [item for item in doe if item.get("feasible")]
    lightest = min(feasible, key=lambda item: (item.get("mass_kg") or 0.0)) \
        if feasible else None
    closest = sorted(doe, key=lambda item: max(
        item.get("stress_utilisation") or float("inf"),
        float(item.get("max_displacement_mm") or 0.0) / DISP_LIMIT_MM))[:3] \
        if not feasible else []
    payload = {"schema": "optifem/rescore/v1", "created": _iso(),
               "study": str(study_path), "workdir": str(workdir),
               "constraints": _constraints_block(), "counts": counts,
               "doe_feasible": len(feasible), "doe_rows": len(doe),
               "lightest_feasible_doe": lightest, "closest_doe": closest,
               "rows": rows_out,
               "note": "rows whose raw solver files are not here are 'needs re-solve' "
                       "(rescore them where job.inp/job.frd are); nothing is defaulted"}
    if write:
        (workdir / RESCORE_FILE).write_text(json.dumps(payload, indent=2, default=str)
                                            + chr(10), encoding="utf-8")
    print("rescore: %d row(s) rescored, %d need a re-solve (raw files not here), "
          "%d failed; DOE feasible %d of %d%s"
          % (counts["rescored"], counts["needs_resolve"], counts["failed"],
             len(feasible), len(doe),
             ("; lightest feasible DOE row %.4g kg (%s)"
              % (lightest["mass_kg"], _stress_text(lightest))) if lightest else ""),
          flush=True)
    for item in rows_out:
        if item.get("status") != "rescored":
            print("rescore: %s %s: %s" % (item["store"], item["param_hash"][:12],
                                          item.get("note") or item["status"]), flush=True)
    if write:
        print("rescore: wrote %s" % (workdir / RESCORE_FILE), flush=True)
    return 0


# ---------------------------------------------------------------------------
# Export: CSV, model_optimum.FCStd, VTU/PVD
# ---------------------------------------------------------------------------

class ExportError(RuntimeError):
    pass


def _export_batch_order(name):
    """doe, infill1..N, verify stores, then anything else (T-229)."""
    name = str(name)
    head = name.split("/")[0]
    if head == "doe":
        return 0
    if head.startswith("infill"):
        digits = head[len("infill"):]
        return 1 + (int(digits) if digits.isdigit() else 0)
    if head.startswith("verify"):
        return 1000 + (1 if "/" in name or head.endswith("_fallback") else 0)
    return 9000


# T-229 (G-110): export reads only the stores of the optimization it exports.
# history/<token>/ holds archived copies of earlier runs and pilot-*/ the
# pilots; neither is part of an optimization, so neither is ever read here.
# T-238: convergence/ holds the mesh convergence levels (their own store and
# signature per level); they are never optimization rows.
_EXCLUDED_STORE_PARTS = ("history", "convergence")


def _excluded_store(relative):
    parts = Path(relative).parts
    return (not parts or any(part in _EXCLUDED_STORE_PARTS for part in parts)
            or parts[0].startswith("pilot-") or ".." in parts
            or Path(relative).is_absolute())


def _mesh_dict(signature):
    return {"size": signature[0], "order": signature[1]} if signature else None


def _legacy_stores(workdir, optimization):
    """Stores of an optimization.json written before T-229 (no 'stores'):
    the known optimize layout directly under the workdir (doe/, infill*/,
    verify*/ with their fallback stores), each with the mesh it ran on."""
    workdir = Path(workdir)
    base = mesh_settings.signature(optimization.get("mesh") or {})
    fine = mesh_settings.signature(optimization.get("verify_mesh") or {})
    stores = []
    candidates = [workdir / "doe"]
    candidates += sorted((p for p in workdir.glob("infill*") if p.is_dir()),
                         key=lambda p: _export_batch_order(p.name))
    for verify in sorted(p for p in workdir.glob("verify*") if p.is_dir()):
        candidates.append(verify)
        if (verify / "fallback").is_dir():
            candidates.append(verify / "fallback")
    for directory in candidates:
        if not (directory / "study.db").is_file():
            continue
        relative = directory.relative_to(workdir).as_posix()
        phase = runner.phase_of(directory)
        fallback = relative.endswith("fallback")
        if phase == "verify" and not fallback:
            mesh = fine
        else:
            # DOE, infill and the verify fallback run at the study mesh.
            mesh = base
        stores.append({"path": relative, "phase": phase, "token": None,
                       "mesh": _mesh_dict(mesh), "hashes": None})
    return stores


def _scope_stores(workdir, optimization):
    """(stores, source): the stores export reads. 'recorded' when
    optimization.json names them (T-229 on), else 'derived' from the layout."""
    recorded = optimization.get("stores") if isinstance(optimization, dict) else None
    if isinstance(recorded, list) and recorded:
        stores = []
        for item in recorded:
            if not isinstance(item, dict) or not item.get("path"):
                continue
            relative = Path(str(item["path"])).as_posix()
            if _excluded_store(relative):
                print("export: ignoring recorded store %r (outside the optimize "
                      "layout)" % relative, file=sys.stderr)
                continue
            hashes = item.get("hashes")
            stores.append({"path": relative,
                           "phase": item.get("phase") or runner.phase_of(Path(workdir) / relative),
                           "token": item.get("token"),
                           "mesh": _mesh_dict(mesh_settings.signature(item.get("mesh") or {})),
                           "signature": item.get("signature"),
                           "hashes": set(hashes) if isinstance(hashes, list) else None})
        return stores, "recorded"
    return _legacy_stores(workdir, optimization or {}), "derived"


def _row_in_scope(row, variant, store):
    """(True, None) when an export row belongs to the store's results, else
    (False, 'other_mesh' | 'mesh_unknown'-counted reason) (T-233).

    A store recorded with a result signature (T-233 on) keeps exactly the
    rows of that signature; a legacy store (no signature recorded) falls
    back to the mesh of the variant's job.json (T-229)."""
    signature = store.get("signature")
    if signature:
        if row.get("signature") == signature:
            return True, None
        if row.get("signature") is None:
            recorded = result_signature.recorded_info(variant)
            if recorded and recorded.get("signature") == signature:
                return True, None
        return False, "other_mesh"
    mesh = mesh_settings.signature(store["mesh"]) if store.get("mesh") else None
    if mesh is None:
        return True, None
    ran = _job_mesh(variant)
    if ran is None:
        return True, "mesh_unknown"
    if ran != mesh:
        return False, "other_mesh"
    return True, None


def _job_mesh(variant):
    """Mesh signature a variant's job.json ran with, or None if unknown."""
    try:
        job = json.loads((Path(variant) / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return mesh_settings.signature(job.get("mesh") or {}) if isinstance(job, dict) else None


def _read_optimization(workdir):
    path = Path(workdir) / "optimization.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _result_file(workdir, store_dir, row):
    """The row's result.json: its own variant under the store (works on a
    moved or copied run folder), else the recorded path if it lies inside the
    workdir; never a file of another folder."""
    local = study_db.variant_dir(store_dir, row) / "run" / "result.json"
    if local.is_file() or not row.get("result_path"):
        return local
    recorded = Path(row["result_path"])
    try:
        recorded.resolve().relative_to(Path(workdir).resolve())
    except (OSError, ValueError):
        return local
    return recorded


def export_scope(workdir, optimization=None):
    """Rows of the optimization's own stores (T-229, G-110).

    Returns {"source", "stores": [...], "rows": [...]}; each row carries its
    store, variant dir and result path. A store entry counts what was read
    and why rows were left out (other run, other mesh, unreadable store).
    """
    workdir = Path(workdir)
    if optimization is None:
        optimization = _read_optimization(workdir)
    stores, source = _scope_stores(workdir, optimization)
    rows = []
    summaries = []
    for store in stores:
        store_dir = workdir / store["path"]
        summary = {"store": store["path"], "phase": store["phase"],
                   "token": store.get("token"),
                   "mesh": mesh_settings.text(store["mesh"]) if store["mesh"] else None,
                   "rows_in_store": 0, "read": 0, "other_run": 0, "other_mesh": 0,
                   "mesh_unknown": 0, "error": None}
        summaries.append(summary)
        try:
            store_rows = study_db.read_rows(store_dir / "study.db")
        except (sqlite3.Error, OSError) as exc:
            summary["error"] = "%s: %s" % (type(exc).__name__, exc)
            continue
        summary["rows_in_store"] = len(store_rows)
        if store.get("signature"):
            summary["signature"] = result_signature.short(store["signature"])
        for row in store_rows:
            if store["hashes"] is not None and row["param_hash"] not in store["hashes"]:
                summary["other_run"] += 1
                continue
            variant = study_db.variant_dir(store_dir, row)
            # T-233: the store's result signature (mesh and study inputs);
            # a legacy store without one falls back to the job.json mesh.
            inside, reason = _row_in_scope(row, variant, store)
            if reason:
                summary[reason] += 1
            if not inside:
                continue
            summary["read"] += 1
            rows.append({"store": store["path"], "phase": store["phase"],
                         "row": row, "variant": variant,
                         "result_path": _result_file(workdir, store_dir, row)})
    return {"source": source, "stores": summaries, "rows": rows,
            "excluded": _not_read(workdir, stores)}


def _not_read(workdir, stores):
    """Stores under the workdir that export leaves alone (history/, pilots,
    stores of other runs): listed so the log shows they were not read."""
    read = {store["path"] for store in stores}
    found = sorted(set(list(workdir.glob("*/study.db")) +
                       list(workdir.glob("*/*/study.db"))))
    return [path.parent.relative_to(workdir).as_posix() for path in found
            if path.parent.relative_to(workdir).as_posix() not in read]


def _critical_hashes(optimization):
    """(chosen hash, verify hashes the selection depends on)."""
    chosen = (optimization or {}).get("chosen") or {}
    chosen_hash = (study_db.canonical_hash(chosen["values"])
                   if isinstance(chosen.get("values"), dict) else None)
    pareto = set()
    for point in (optimization or {}).get("pareto") or []:
        if isinstance(point, dict) and isinstance(point.get("values"), dict):
            pareto.add(study_db.canonical_hash(point["values"]))
    if chosen_hash:
        pareto.add(chosen_hash)
    return chosen_hash, pareto


class _ScopedRows(list):
    """Export rows plus the scope summary they came from (T-229)."""
    scope = None


def _export_rows(study, workdir):
    """One export row per finished row of the optimization's own stores.

    A done row whose result.json is missing or unparsable is exported as
    status 'missing_result' with the reason, unless it is the chosen design
    or a verify row the selection depends on: then export fails, naming the
    run, store and path (T-229)."""
    optimization = _read_optimization(workdir)
    scope = export_scope(workdir, optimization)
    chosen_hash, selection = _critical_hashes(optimization)
    rows = _ScopedRows()
    per_store = {item["store"]: item for item in scope["stores"]}
    for item in per_store.values():
        item.update(exported=0, missing_result=0, not_finished=0)
    for entry in scope["rows"]:
        row = entry["row"]
        store = entry["store"]
        summary = per_store[store]
        param_hash = row["param_hash"]
        result_path = entry["result_path"]
        run_key = "%s:%s" % (store, row["run_id"])
        critical = param_hash == chosen_hash or (
            entry["phase"] == "verify" and param_hash in selection)
        status = row["status"]
        result = None
        reason = None
        if status == "done":
            problem = None
            if not result_path.is_file():
                problem = "result file missing: %s" % result_path
            else:
                try:
                    result = json.loads(result_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    problem = "result file unparsable: %s (%s)" % (result_path, exc)
            if problem is None and result_path == (
                    Path(entry["variant"]) / "run" / "result.json"):
                # T-235 (G-116): a 'done' row whose result is from an earlier
                # solve or whose job.frd was truncated is not exported as ok.
                check = result_signature.check_result(entry["variant"])
                if not check["ok"]:
                    problem = result_signature.incomplete_text(
                        check["reason"], param_hash,
                        action=result_signature.OPTIMIZE_ACTION)
            if problem:
                if critical:
                    raise ExportError(
                        "%s: run %s (store %s, hash %s): %s"
                        % ("missing result for the chosen design"
                           if param_hash == chosen_hash else
                           "missing result for a verify run the selection uses",
                           run_key, store, param_hash[:12], problem))
                status = "missing_result"
                reason = problem
                result = None
                summary["missing_result"] += 1
        elif status == "failed":
            reason = row["failure_code"] or "failed"
        else:
            if critical:
                raise ExportError("run %s (store %s, hash %s) of the chosen design "
                                  "is %s, not finished; %s"
                                  % (run_key, store, param_hash[:12], status,
                                     result_signature.OPTIMIZE_ACTION))
            summary["not_finished"] += 1
            continue
        try:
            values = json.loads(row["parameters"])
        except (TypeError, ValueError):
            values = {}
        summary["exported"] += 1
        rows.append({"batch": store, "run_id": row["run_id"], "run_key": run_key,
                     "status": status, "failure_code": row["failure_code"],
                     "reason": reason, "param_hash": param_hash,
                     "values": values, "variant": entry["variant"],
                     "result": result, "result_path": result_path,
                     "wall_time": row["wall_time"]})
    rows.sort(key=lambda item: (_export_batch_order(item["batch"]), item["batch"],
                                item["run_id"]))
    rows.scope = {"source": scope["source"], "stores": scope["stores"],
                  "excluded": scope["excluded"],
                  "rows": len(rows),
                  "missing_result": sum(s.get("missing_result", 0)
                                        for s in scope["stores"]),
                  "skipped": sum(s["other_run"] + s["other_mesh"] + s.get("not_finished", 0)
                                 for s in scope["stores"])}
    for item in scope["stores"]:
        print("export: store %s: %d row(s) exported (%d missing result), skipped "
              "%d of other runs, %d at another mesh or inputs, %d unfinished%s"
              % (item["store"], item.get("exported", 0), item.get("missing_result", 0),
                 item["other_run"], item["other_mesh"], item.get("not_finished", 0),
                 ("; unreadable: %s" % item["error"]) if item["error"] else ""),
              file=sys.stderr)
    print("export: %d row(s) from %d store(s) (%s); not read: %s"
          % (len(rows), len(scope["stores"]), scope["source"],
             ", ".join(scope["excluded"]) or "none"), file=sys.stderr)
    return rows


def _export_columns(study, dispatch, constraints):
    columns = [
        {"name": "run_key", "kind": "id", "unit": "", "source": "study.db"},
        {"name": "run_id", "kind": "int", "unit": "", "source": "study.db"},
        {"name": "batch", "kind": "string", "unit": "", "source": "study.db"},
        {"name": "status", "kind": "string", "unit": "", "source": "study.db"},
        {"name": "feasible", "kind": "bool", "unit": "", "source": "constraints"},
        {"name": "failure_code", "kind": "string", "unit": "", "source": "study.db"},
        {"name": "reason", "kind": "string", "unit": "", "source": "study.db"},
        {"name": "param_hash", "kind": "string", "unit": "", "source": "study.db"},
    ]
    for parameter in study.get("parameters") or []:
        unit = str(parameter.get("unit") or "")
        name = str(parameter.get("id") or parameter.get("name"))
        columns.append({"name": ("%s_%s" % (name, unit)).rstrip("_"),
                        "kind": "float", "unit": unit,
                        "source": "parameters:%s" % name})
    for objective in dispatch["objectives"]:
        columns.append({"name": objective["name"], "kind": "float",
                        "unit": objective["unit"], "source": "result.json"})
    for constraint in constraints:
        columns.extend([
            {"name": "%s_value" % constraint["name"], "kind": "float",
             "unit": constraint["unit"], "source": "result.json"},
            {"name": "%s_limit" % constraint["name"], "kind": "float",
             "unit": constraint["unit"], "source": "export config"},
            {"name": "%s_margin_norm" % constraint["name"], "kind": "float",
             "unit": "1", "source": "computed"},
            {"name": "%s_pass" % constraint["name"], "kind": "bool",
             "unit": "", "source": "computed"}])
    # T-238: per-part yield (materials table, study-level overrides) / per-part
    # peak von Mises; the lowest over the parts and the part that governs.
    columns.extend([
        {"name": "min_fos", "kind": "float", "unit": "1",
         "source": "computed: yield_part / peak von Mises of the part"},
        {"name": "fos_governing_part", "kind": "string", "unit": "",
         "source": "computed"}])
    if _scoring_on():
        # T-247: the scored stress (measure per part vs its limit).
        columns.extend([
            {"name": "stress_measure", "kind": "string", "unit": "",
             "source": "study optimization.stress_measure"},
            {"name": "stress_governing_part", "kind": "string", "unit": "",
             "source": "computed: part with the largest measure / limit"},
            {"name": "stress_utilisation", "kind": "float", "unit": "1",
             "source": "computed: max over parts of measure / part limit"},
            {"name": "stress_note", "kind": "string", "unit": "", "source": "computed"}])
        for part in _export_parts():
            for key, unit, source in (
                    ("raw_mpa", "MPa", "raw nodal peak von Mises"),
                    ("m1_mpa", "MPa", "peak away from singular edges (M1)"),
                    ("m2_mpa", "MPa", "99.5th volume-weighted percentile (M2)"),
                    ("limit_mpa", "MPa", "part limit"),
                    ("fos", "1", "yield / measure"),
                    ("excluded_fraction", "1", "nodes inside the singular zones")):
                columns.append({"name": "%s_%s" % (part, key), "kind": "float",
                                "unit": unit, "source": "result.json stress_check: %s"
                                % source})
    for metadata in ("mesh_nodes", "mesh_elements", "mesh_order_requested",
                     "mesh_order", "fallback_reason",
                     "solver", "wall_time", "result_path"):
        columns.append({"name": metadata, "kind": "metadata", "unit": "",
                        "source": "result.json"})
    return columns


def _export_parts():
    return sorted(part for part in _part_limit_table())


def _requested_order(result):
    """T-230: the order the sample asked for ('' when unknown)."""
    from OptiFEM.core import mesh_advisor
    orders = mesh_advisor.result_orders(result)
    return orders[0] if orders else ""


def _row_fos(row, yields):
    """(min FOS, governing part) of one export row ('' when not computable)."""
    from OptiFEM.core import materials as materials_mod
    if row["status"] != "done" or not row.get("result") or not yields:
        return "", ""
    metrics = row["result"].get("results") or {}
    peaks, _location = _part_peaks(row["result"], row.get("variant"))
    fos = materials_mod.fos_by_part(yields, peaks, overall=metrics.get("max_stress_mpa"))
    lowest = fos.get("min")
    if not lowest or lowest.get("fos") in (None, float("inf")):
        return "", ""
    return lowest["fos"], lowest["part"]


def _export_row(study, row, dispatch, constraints, materials=None, yields=None):
    values = row["values"]
    result = row["result"]
    metrics = (result or {}).get("results") or {}
    mesh = (result or {}).get("mesh") or {}
    stress = metrics.get("max_stress_mpa")
    disp = metrics.get("max_displacement_mm")
    # The worker's measured mass (per-part density, CAD/declared/mesh volume)
    # is what --optimize ranked; the study heuristic is only the fallback.
    mass = ""
    if row["status"] == "done":
        mass = metrics.get("mass_kg")
        if not isinstance(mass, (int, float)) or mass <= 0.0:
            mass = _mass_from_values(values, study, materials)
    limits = {constraint["name"]: constraint["limit"] for constraint in constraints}
    feasible = False
    if row["status"] == "done" and stress is not None and disp is not None \
            and limits["stress"] is not None:
        feasible = all(value <= limit for value, limit in
                       ((disp, limits["displacement"]), (stress, limits["stress"])))
    record = {
        "run_key": row["run_key"], "run_id": row["run_id"], "batch": row["batch"],
        "status": row["status"], "feasible": feasible,
        "failure_code": row["failure_code"] or "", "reason": row["reason"] or "",
        "param_hash": row["param_hash"],
        "mass_kg": mass,
        "max_stress_mpa": stress if row["status"] == "done" and stress is not None else "",
        "max_displacement_mm": disp if row["status"] == "done" and disp is not None else "",
        "mesh_nodes": mesh.get("nodes", ""), "mesh_elements": mesh.get("elements", ""),
        "mesh_order_requested": _requested_order(result),
        "mesh_order": mesh.get("mesh_order", ""),
        "fallback_reason": mesh.get("fallback_reason", ""),
        "solver": _solver_label(result),
        "wall_time": row["wall_time"] if row["wall_time"] is not None else "",
        "result_path": str(row["result_path"]) if row["status"] == "done" else "",
    }
    record["min_fos"], record["fos_governing_part"] = _row_fos(row, yields)
    scored = None
    if _scoring_on() and row["status"] == "done" and result:
        scored = _stress_eval(result, row.get("result_path"))
        record["stress_measure"] = (_SCORING.get("measure") or {}).get("kind")
        record["stress_note"] = scored["note"] or ""
        if scored["scored"]:
            record["stress_governing_part"] = scored["governing"]
            record["stress_utilisation"] = scored["utilisation"]
            fos_values = [(item["fos"], part) for part, item in scored["parts"].items()
                          if item.get("fos")]
            if fos_values:
                record["min_fos"], record["fos_governing_part"] = min(fos_values)
            for part, item in scored["parts"].items():
                for key in ("raw_mpa", "m1_mpa", "m2_mpa", "limit_mpa", "fos",
                            "excluded_fraction"):
                    value = item.get(key)
                    record["%s_%s" % (part, key)] = "" if value is None else value
        feasible = bool(scored["scored"] and disp is not None
                        and scored["utilisation"] <= 1.0
                        and disp <= limits["displacement"])
        record["feasible"] = feasible
    for parameter in study.get("parameters") or []:
        name = str(parameter.get("id") or parameter.get("name"))
        unit = str(parameter.get("unit") or "")
        record[("%s_%s" % (name, unit)).rstrip("_")] = values.get(name, "")
    for constraint in constraints:
        if constraint["name"] == "displacement":
            value = disp; limit = constraint["limit"]
        elif scored is not None:
            # T-247: the governing part's measure against its own limit.
            value = scored["value_mpa"]; limit = scored["limit_mpa"] or ""
        else:
            value = stress; limit = constraint["limit"]
        if row["status"] != "done" or value is None:
            record["%s_value" % constraint["name"]] = ""
            record["%s_limit" % constraint["name"]] = limit
            record["%s_margin_norm" % constraint["name"]] = ""
            record["%s_pass" % constraint["name"]] = False
        else:
            record["%s_value" % constraint["name"]] = value
            record["%s_limit" % constraint["name"]] = limit
            record["%s_margin_norm" % constraint["name"]] = (limit - value) / limit
            record["%s_pass" % constraint["name"]] = value <= limit
    return record


_EXPORT_CONTEXT = {}


def _export_csv(study, workdir, export_dir, materials=None, yields=None):
    import csv as csv_mod
    dispatch = {"objectives": [
        {"name": "mass_kg", "unit": "kg"},
        {"name": "max_stress_mpa", "unit": "MPa"},
        {"name": "max_displacement_mm", "unit": "mm"}]}
    # Same resolution as --optimize (G-066); local, so no module global leaks.
    disp_limit, stress_limit = _resolve_limits(study)
    constraints = [
        {"name": "displacement", "unit": "mm", "limit": disp_limit},
        {"name": "stress", "unit": "MPa", "limit": stress_limit}]
    if _scoring_on():
        # T-247: the stress limit is per part; the row value is the governing
        # part's measure and its limit (stress_limit says how it is built).
        constraints[1] = {"name": "stress", "unit": "MPa", "limit": None,
                          "measure": dict(_SCORING["measure"]),
                          "stress_limit": dict(_SCORING["limit"]),
                          "limits_by_part_mpa": {part: value for part, (value, _y, _w)
                                                 in sorted(_part_limit_table().items())}}
    rows = _export_rows(study, workdir)
    columns = _export_columns(study, dispatch, constraints)
    if yields is None:
        yields = _EXPORT_CONTEXT.get("yields")
    records = [_export_row(study, row, dispatch, constraints, materials, yields)
               for row in rows]
    export_dir = Path(export_dir); export_dir.mkdir(parents=True, exist_ok=True)
    csv_path = export_dir / "results.csv"
    fieldnames = [column["name"] for column in columns]
    with open(csv_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv_mod.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for record in records:
            writer.writerow({name: record.get(name, "") for name in fieldnames})
    schema = {"schema": "optifem/results-csv/v1", "columns": columns,
              "constraints": constraints, "objectives": dispatch["objectives"],
              "rows": len(records), "workdir": str(workdir),
              "note": "columns are derived from study parameters and export constraints; adding either adds a column"}
    scope = getattr(rows, "scope", None)
    if scope is not None:
        # T-229: which stores the rows came from and what was left out.
        schema["scope"] = scope
    (export_dir / "results.schema.json").write_text(json.dumps(schema, indent=2) + chr(10),
                                                    encoding="utf-8")
    return csv_path, records, schema


def _variant_for(workdir, values, prefer=("verify", "infill", "doe")):
    """(store dir, variant dir, row) of a finished in-scope run with these
    values (T-229: only the optimization's own stores, never history/ or a
    pilot). prefer orders the phases: the verified run first by default."""
    target = study_db.canonical_hash(values)
    rank = {phase: index for index, phase in enumerate(prefer)}
    matches = [entry for entry in export_scope(workdir)["rows"]
               if entry["row"]["param_hash"] == target
               and entry["row"]["status"] == "done"
               and Path(entry["result_path"]).is_file()]
    if not matches:
        return None, None, None
    matches.sort(key=lambda entry: (rank.get(entry["phase"], len(rank)),
                                    _export_batch_order(entry["store"])))
    entry = matches[0]
    return Path(workdir) / entry["store"], entry["variant"], entry["row"]


def _mesh_paths(variant):
    """The per-part meshes the deck merged, not one part file (G-020).

    Studies mesh each part separately and write both <part>.msh and
    <part>_order1.msh; the deck merges the plain files, so exporting only the
    first match (an _order1 file of one part) lost every FRD lookup.
    """
    run = Path(variant) / "run"
    by_part = {}
    for path in sorted(run.glob("*.msh")):
        stem = path.stem
        order1 = stem.endswith("_order1")
        part = stem[:-len("_order1")] if order1 else stem
        by_part.setdefault(part, {})["order1" if order1 else "base"] = path
    if not by_part:
        raise ExportError("no mesh for %s" % variant)
    paths = [entry.get("base") or entry.get("order1") for entry in by_part.values()]
    return [path for path in paths if path]


def _mesh_path(variant):
    """Backwards-compatible single path (used when a variant has one mesh)."""
    paths = _mesh_paths(variant)
    return paths[0] if len(paths) == 1 else paths


def _close(a, b, tolerance=1e-9):
    try:
        return abs(float(a) - float(b)) <= tolerance * max(1.0, abs(float(b)))
    except (TypeError, ValueError):
        return a == b


def _nominal_values(study):
    """Declared nominal design: study.nominal, else fixed parameters with a value."""
    nominal = study.get("nominal")
    if isinstance(nominal, dict) and nominal:
        return dict(nominal)
    values = {}
    for parameter in study.get("parameters") or []:
        if parameter.get("fixed") and "value" in parameter:
            values[parameter.get("id") or parameter.get("name")] = parameter["value"]
    return values or None


def _select_baseline(rows, optimum_hash, nominal=None):
    """Pick a reference run that is NOT the chosen candidate (T-144).

    Order: the nominal/base design when such a row exists, otherwise the first
    completed run whose hash differs from the optimum. Returns a dict with
    source/row/values/hash, or source None and a reason when no distinct run
    exists (a single-row study must never reuse the optimum as its baseline).
    """
    done = []
    for index, row in enumerate(rows):
        if row.get("status") != "done":
            continue
        try:
            values = json.loads(row.get("parameters") or "{}")
        except ValueError:
            continue
        done.append((index, row, values))
    if nominal:
        for index, row, values in done:
            digest = study_db.canonical_hash(values)
            if digest == optimum_hash:
                continue
            if all(_close(values.get(key), value) for key, value in nominal.items()):
                return {"source": "nominal model", "row": row, "values": values,
                        "hash": digest, "index": index}
    for index, row, values in done:
        digest = study_db.canonical_hash(values)
        if digest == optimum_hash:
            continue
        return {"source": "DOE row %d" % index, "row": row, "values": values,
                "hash": digest, "index": index}
    return {"source": None,
            "reason": "only the chosen candidate is present; no distinct reference run"}


def _vtu_source_problem(variant):
    """Why a variant cannot feed the VTU set (T-235), or None: its result
    must be complete (result_signature.check_result) and its job.frd present,
    whole and holding results."""
    variant = Path(variant)
    check = result_signature.check_result(variant)
    if not check["ok"]:
        return check["reason"]
    outputs = (check["result"] or {}).get("outputs") or {}
    return result_signature.frd_problem(variant / "run" / "job.frd",
                                        outputs.get("job.frd"))


def _export_vtu_collection(study, workdir, export_dir, chosen, pareto):
    from OptiFEM.core import vtk_export
    export_dir = Path(export_dir); vtu_dir = export_dir / "vtu"
    optimum_hash = study_db.canonical_hash(chosen["values"])
    optimum_batch, optimum_variant, _ = _variant_for(workdir, chosen["values"])
    if optimum_variant is None:
        raise ExportError("chosen optimum run not found in study database")
    # T-229: the baseline comes from this optimization's DOE rows only.
    scoped = export_scope(workdir)["rows"]
    usable = [entry for entry in scoped if entry["row"]["status"] != "done"
              or Path(entry["result_path"]).is_file()]
    baseline_rows = [entry["row"] for entry in usable if entry["phase"] == "doe"] or \
        [entry["row"] for entry in usable]
    if not baseline_rows:
        raise ExportError("no rows of this optimization for baseline selection")
    selection = _select_baseline(baseline_rows, optimum_hash,
                                 _nominal_values(study))
    baseline_batch = baseline_variant = None
    if selection.get("source"):
        baseline_batch, baseline_variant, _ = _variant_for(
            workdir, selection["values"], prefer=("doe", "infill", "verify"))
        if baseline_variant is None:
            raise ExportError("baseline run not found for %r" % selection["values"])
        if selection["hash"] == optimum_hash:
            raise ExportError("baseline equals the chosen optimum; refusing to "
                              "export a duplicate reference")
        print("export: baseline %s (hash %s)"
              % (selection["source"], selection["hash"][:12]))
    else:
        print("export: baseline none: %s" % selection.get("reason"))
    intermediates = []
    for point in pareto:
        values = point.get("values") or {}
        batch, variant, row = _variant_for(workdir, values)
        if variant is None:
            raise ExportError("Pareto run not found: %r" % values)
        if study_db.canonical_hash(values) == optimum_hash:
            continue
        intermediates.append({"point": point, "batch": batch, "variant": variant,
                              "hash": study_db.canonical_hash(values)})
    seen = set([optimum_hash] + ([selection["hash"]] if baseline_variant else []))
    unique = []
    for item in sorted(intermediates, key=lambda x: x["point"].get("mass_kg", 0.0)):
        if item["hash"] in seen:
            continue
        seen.add(item["hash"]); unique.append(item)
    # T-235 (G-116): every VTU source must be a complete result; the
    # baseline and the optimum fail export with an actionable message, a
    # broken Pareto intermediate is left out with a warning.
    if baseline_variant is not None:
        problem = _vtu_source_problem(baseline_variant)
        if problem:
            raise ExportError("baseline %s is incomplete: %s"
                              % (selection["source"], result_signature.incomplete_text(
                                  problem, selection["hash"],
                                  action=result_signature.OPTIMIZE_ACTION)))
    problem = _vtu_source_problem(optimum_variant)
    if problem:
        raise ExportError("chosen optimum is incomplete: %s"
                          % result_signature.incomplete_text(
                              problem, optimum_hash,
                              action=result_signature.OPTIMIZE_ACTION))
    kept_unique = []
    for item in unique:
        problem = _vtu_source_problem(item["variant"])
        if problem:
            print("export: warning: Pareto point left out of the VTU set: %s"
                  % result_signature.incomplete_text(
                      problem, item["hash"], action=result_signature.OPTIMIZE_ACTION),
                  file=sys.stderr)
            continue
        kept_unique.append(item)
    unique = kept_unique
    entries = [("baseline", baseline_variant, selection["hash"])] if baseline_variant else []
    for index, item in enumerate(unique, 1):
        entries.append(("intermediate_%02d" % index, item["variant"], item["hash"]))
    entries.append(("optimum", optimum_variant, optimum_hash))
    artifacts = []
    for label, variant, source_hash in entries:
        vtu_path = vtu_dir / ("%s.vtu" % label)
        metadata = vtk_export.write_vtu(_mesh_paths(variant),
                                        Path(variant) / "run" / "job.frd", vtu_path)
        metadata.update({"label": label, "run_hash": source_hash,
                         "vtu": str(vtu_path.relative_to(export_dir))})
        # T-238: per-part peak von Mises and the peak's location, for the
        # report's per-part FOS (result.json metadata, else the deck + frd).
        try:
            result = json.loads((Path(variant) / "run" / "result.json").read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            result = None
        peaks, location = _part_peaks(result, variant)
        if peaks:
            metadata["part_peaks_mpa"] = peaks
        if location:
            metadata["max_stress_location"] = location
        artifacts.append(metadata)
    problems = vtk_export.require_ranges(artifacts, ("baseline", "optimum"))
    if problems:
        sources = []
        for label, variant, source_hash in entries:
            if not any(problem.startswith(label + ".") for problem in problems):
                continue
            frd = Path(variant) / "run" / "job.frd"
            size = frd.stat().st_size if frd.is_file() else None
            sources.append("%s is sample %s (job.frd %s)"
                           % (label, str(source_hash)[:8],
                              "%d B" % size if size is not None else "missing"))
        raise ExportError("VTU scalar ranges missing: %s%s; the result is "
                          "incomplete or empty: %s"
                          % ("; ".join(problems),
                             (" (%s)" % "; ".join(sources)) if sources else "",
                             result_signature.OPTIMIZE_ACTION))
    relative = [item["vtu"] for item in artifacts]
    pvd_path = export_dir / "optimum.pvd"
    vtk_export.write_pvd(pvd_path, list(zip([item["label"] for item in artifacts], relative)))
    ok, problems = vtk_export.validate_pvd(pvd_path, relative)
    if not ok:
        raise ExportError("PVD validation failed: %s" % "; ".join(problems))
    manifest = {"schema": "optifem/vtu-pvd/v1",
                "order": [item["label"] for item in artifacts],
                "pvd": "optimum.pvd", "entries": artifacts,
                "scalar_range": vtk_export.scalar_range(artifacts),
                "arrays": list(vtk_export.ARRAYS),
                "baseline": ({"label": "baseline", "hash": selection["hash"],
                              "batch": str(baseline_batch), "source": selection["source"]}
                             if baseline_variant else
                             {"hash": None, "reason": selection.get("reason")}),
                "optimum": {"hash": optimum_hash, "batch": str(optimum_batch)}}
    (export_dir / "vtu_manifest.json").write_text(json.dumps(manifest, indent=2) + chr(10),
                                                  encoding="utf-8")
    return pvd_path, manifest


def _export_model_optimum(study, study_path, workdir, export_dir, chosen):
    import hashlib
    from OptiFEM.core import document
    source = _base_document(study, study_path)
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    batch, variant, row = _variant_for(workdir, chosen["values"])
    if variant is None:
        raise ExportError("chosen run variant not found for model export")
    job = json.loads((Path(variant) / "job.json").read_text(encoding="utf-8"))
    work = Path(export_dir) / "optimum_work"
    doc = document.open_base(source, work)
    try:
        for parameter in job.get("parameters") or []:
            document.write_parameter(doc, parameter["binding"], parameter["value"])
        if not document.recompute(doc):
            raise ExportError("recompute failed for optimum copy")
        copy_path = Path(export_dir) / "model_optimum.FCStd"
        document.save_as(doc, copy_path, source=source)
    finally:
        try:
            import FreeCAD
            FreeCAD.closeDocument(doc.Name)
        except Exception:
            pass
    after = hashlib.sha256(source.read_bytes()).hexdigest()
    if before != after:
        raise ExportError("source document changed during export")
    sidecar = {"schema": "optifem/optimum/v1", "run_batch": str(batch),
               "param_hash": study_db.canonical_hash(chosen["values"]),
               "values": chosen["values"], "source_sha256": before,
               "copy_sha256": hashlib.sha256(copy_path.read_bytes()).hexdigest(),
               "recompute": True}
    (Path(export_dir) / "optimum.json").write_text(json.dumps(sidecar, indent=2) + chr(10),
                                                   encoding="utf-8")
    # Reopen the copy and verify the bound values.
    FreeCAD = _require_freecad()
    check = FreeCAD.openDocument(str(copy_path))
    try:
        for parameter in job.get("parameters") or []:
            actual = document.read_parameter(check, parameter["binding"])
            if hasattr(actual, "Value"):
                actual = actual.Value
            expected = parameter["value"]
            if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
                scale = max(1.0, abs(float(expected)))
                if abs(float(actual) - float(expected)) / scale > 1e-9:
                    raise ExportError("reopened optimum value mismatch: %s" % parameter["binding"])
            elif str(actual) != str(expected):
                raise ExportError("reopened optimum value mismatch: %s" % parameter["binding"])
        if not document.recompute(check):
            raise ExportError("reopened optimum copy failed to recompute")
    finally:
        FreeCAD.closeDocument(check.Name)
    return copy_path, sidecar


def _require_freecad():
    try:
        import FreeCAD  # noqa: F401
    except ImportError:
        print("run_study: FreeCAD is not importable here; "
              "run this via ./runner/optifem-run", file=sys.stderr)
        raise SystemExit(3)
    return FreeCAD


def _has_fixed_condition(study):
    for entry in study.get("loads") or []:
        if entry.get("type") == "fixed" and (entry.get("dof") or entry.get("dofs")):
            return True
    for entry in study.get("fixtures") or []:
        if entry.get("dof") or entry.get("dofs"):
            return True
    for boundary in study.get("constraints") or []:
        if boundary.get("node_set") or boundary.get("set"):
            return True
        if boundary.get("type") in ("fixed", "fixture") and (
                boundary.get("dof") or boundary.get("dofs")):
            return True
    return False


def _warn_if_under_constrained(study_path):
    if not study_path:
        return
    try:
        study = json.loads(Path(study_path).read_text(encoding="utf-8"))
    except Exception:
        return
    if _has_fixed_condition(study):
        return
    print("optifem: WARNING: study %s has no fixed boundary condition; the model is "
          "under-constrained. Add a 'Fixed / Fixture' load (face/point/box + DOF) or a "
          "node-set constraint before running." % study_path, file=sys.stderr)


def _sampled_parameter_check(study_path):
    """Reject a study with zero sampled parameters before any worker starts."""
    try:
        study = json.loads(Path(study_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    from OptiFEM.core import parameters as parameters_mod
    space = parameters_mod.build_space(study)
    sampled = parameters_mod.sampled_names(space)
    if sampled:
        return None
    fixed = [(variable["name"], variable.get("fixed_reason") or "fixed")
             for variable in space.variables]
    detail = ", ".join("%s (%s)" % item for item in fixed) or "no parameters"
    return ("study %s has no sampled parameters: every parameter is fixed - %s. "
            "Add a min/max range to at least one parameter." % (study_path, detail))


def _parameter_id_check(study_path):
    """Duplicate parameter ids collide in the store/DOE; reject them (P011)."""
    try:
        study = json.loads(Path(study_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    seen = {}
    for item in study.get("parameters") or []:
        name = item.get("id") or item.get("name") or ""
        seen.setdefault(name, []).append(item)
    duplicates = {name: items for name, items in seen.items() if len(items) > 1}
    if not duplicates:
        return None
    detail = []
    for name, items in sorted(duplicates.items()):
        bindings = []
        for item in items:
            binding = item.get("binding") or {}
            bindings.append("%s.%s" % (binding.get("object") or binding.get("sketch") or "?",
                                       binding.get("property") or binding.get("alias")
                                       or binding.get("constraint_index", "?")))
        detail.append("%r (%s)" % (name, ", ".join(bindings)))
    return ("P011: duplicate parameter id(s) in %s: %s; ids must be unique "
            "(use Object.Property names such as Pad.Length)" % (study_path, "; ".join(detail)))


def _materials_in(path):
    """Material names from a materials CSV (first or 'name' column)."""
    try:
        import csv
        with open(path, newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            names = []
            for row in reader:
                name = row.get("name") or row.get("material") or ""
                if name:
                    names.append(name.strip())
            return names
    except Exception:
        return []


def _material_check(study_path):
    """Every referenced material must exist in materials_file (P012)."""
    try:
        study = json.loads(Path(study_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    referenced = []
    for part in study.get("parts") or []:
        if part.get("material"):
            referenced.append((str(part.get("name") or "?"), str(part["material"])))
    if not referenced:
        return None
    base = Path(study_path).resolve().parent
    filename = study.get("materials_file") or "materials.csv"
    path = base / filename
    if not path.is_file():
        # No CSV (or an inline study["material"]): the runner's resolver decides.
        return None
    from OptiFEM.core import materials as materials_mod
    try:
        rows = materials_mod.import_csv(path)
    except materials_mod.MaterialError as exc:
        return "P012: %s (%s)" % (filename, exc)
    available = materials_mod.lookup(rows)
    missing = [(part, name) for part, name in referenced if name not in available]
    if not missing:
        return None
    detail = "; ".join("%s uses %r" % item for item in missing)
    return ("P012: material not found (%s); available in %s: %s"
            % (detail, filename, ", ".join(sorted(available)) or "none"))


def _binding_check(study_path):
    """Validate every parameter binding before launch (actionable P010)."""
    try:
        study = json.loads(Path(study_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    from OptiFEM.core import document as document_mod
    problems = []
    for item in study.get("parameters") or []:
        name = item.get("id") or item.get("name") or "?"
        try:
            document_mod.binding_ref(item.get("binding") or {}, name)
        except ValueError as exc:
            problems.append(str(exc))
    if not problems:
        return None
    return "invalid parameter binding(s) in %s: %s" % (study_path, "; ".join(problems))


def _print_failure_summary(summary, study_path=None):
    """Compact failure list; includes the parameter id and binding kind."""
    bindings = {}
    if study_path:
        try:
            study = json.loads(Path(study_path).read_text(encoding="utf-8"))
            for item in study.get("parameters") or []:
                name = item.get("id") or item.get("name")
                bindings[name] = (item.get("binding") or {}).get("kind") or "missing"
        except Exception:
            bindings = {}
    """Compact, self-explaining failure list (id, code, message, result path)."""
    variants = summary.get("variants") or []
    failed = [item for item in variants if item.get("status") == "failed"]
    if not failed:
        return
    print("failures: %d" % len(failed))
    for item in failed:
        message = (item.get("message") or "").replace("\n", " ").strip()
        if len(message) > 300:
            message = message[:297] + "..."
        params = item.get("parameters") or {}
        detail = ", ".join("%s(%s)" % (name, bindings.get(name, "?"))
                           for name in sorted(params)) or "-"
        print("  id=%s code=%s params=%s message=%s result=%s"
              % (item.get("run_id", "?"), item.get("failure_code") or "UNKNOWN",
                 detail, message or "(no message recorded)",
                 item.get("result_path") or "-"))


def _solver_label(result):
    """CSV solver column: pinned toolchain recorded by the worker."""
    versions = (result or {}).get("versions") or {}
    parts = []
    for key in ("ccx", "gmsh", "freecad", "python", "optifem"):
        value = versions.get(key)
        if value:
            parts.append("%s %s" % (key, value))
    if parts:
        return "; ".join(parts)
    return (result or {}).get("solver", "")


NO_FEASIBLE_TEXT = ("no feasible design: no solved design meets every limit; the "
                    "closest designs are listed with their governing part and margin")


def closest_designs(optimization, count=3):
    """T-250 (G-127): the solved designs of an optimization without a
    feasible one, closest first: smallest worst utilisation = max(stress
    utilisation of the governing part (or stress / limit), displacement /
    limit). Each row gains worst_utilisation, governing (part or
    'displacement') and margin (1 - worst)."""
    constraints = (optimization or {}).get("constraints") or {}
    disp_limit = constraints.get("max_displacement_mm")
    stress_limit = constraints.get("max_stress_mpa")
    rows = []
    seen = set()
    for row in list((optimization or {}).get("closest") or []) + \
            list((optimization or {}).get("candidates_scored") or []):
        if not isinstance(row, dict) or not isinstance(row.get("values"), dict):
            continue
        key = study_db.canonical_hash(row["values"])
        if key in seen:
            continue
        seen.add(key)
        stress_u = row.get("stress_utilisation")
        if stress_u is None and stress_limit and row.get("max_stress_mpa") is not None:
            stress_u = float(row["max_stress_mpa"]) / float(stress_limit)
        disp_u = (float(row["max_displacement_mm"]) / float(disp_limit)
                  if disp_limit and row.get("max_displacement_mm") is not None else None)
        if stress_u is None and disp_u is None:
            continue
        if disp_u is not None and (stress_u is None or disp_u > stress_u):
            worst, governing = disp_u, "displacement"
        else:
            worst, governing = float(stress_u), (row.get("governing_part") or "stress")
        item = dict(row, worst_utilisation=worst, governing=governing,
                    margin=1.0 - worst, feasible=False, closest=True)
        if disp_limit and row.get("max_displacement_mm") is not None:
            item.setdefault("margin_disp_mm", float(disp_limit)
                            - float(row["max_displacement_mm"]))
        if row.get("stress_limit_mpa") is not None and row.get("stress_mpa") is not None:
            item.setdefault("margin_stress_mpa", float(row["stress_limit_mpa"])
                            - float(row["stress_mpa"]))
        elif stress_limit and row.get("max_stress_mpa") is not None:
            item.setdefault("margin_stress_mpa", float(stress_limit)
                            - float(row["max_stress_mpa"]))
        rows.append(item)
    rows.sort(key=lambda item: item["worst_utilisation"])
    return rows[:count]


def export_study(study_path, workdir, export_dir=None):
    import hashlib
    study_path = Path(study_path).resolve()
    workdir = Path(workdir).resolve()
    export_dir = Path(export_dir or (workdir / "export")).resolve()
    optimization_path = workdir / "optimization.json"
    if not optimization_path.is_file():
        raise ExportError(
            "no optimization.json in %s: --export needs the artifact written by "
            "--optimize, not a plain run batch; run --optimize in that workdir "
            "first" % workdir)
    try:
        optimization = json.loads(optimization_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ExportError("%s is not valid JSON (%s); re-run --optimize to "
                          "rewrite it" % (optimization_path, exc))
    status = optimization.get("status") or "unknown"
    chosen = optimization.get("chosen")
    selection = None
    if (not isinstance(chosen, dict) or not chosen) and status == "no_feasible_design":
        # T-250 (G-127): no feasible design. The baseline and the CLOSEST
        # design (smallest worst utilisation) are exported, labelled as such.
        closest = closest_designs(optimization)
        if closest:
            chosen = dict(closest[0])
            selection = {"kind": "closest", "feasible": False,
                         "label": "closest design (not feasible)",
                         "chosen": chosen, "closest": closest,
                         "note": NO_FEASIBLE_TEXT}
            print("export: %s; exporting the baseline and the closest design (worst "
                  "utilisation %.3g, governing %s)"
                  % (NO_FEASIBLE_TEXT, chosen["worst_utilisation"],
                     chosen.get("governing") or "n/a"), file=sys.stderr)
    if not isinstance(chosen, dict) or not chosen:
        reason = optimization.get("reason") or optimization.get("detail") or ""
        extra = (": %s" % reason) if reason else ""
        raise ExportError(
            "%s has no chosen optimum (status %r%s); --export only works on a "
            "passed artifact that selected a point. Re-run --optimize, or fix "
            "the reported reason, then export again"
            % (optimization_path, status, extra))
    export_dir.mkdir(parents=True, exist_ok=True)
    study = _study_load(study_path)
    source = _base_document(study, study_path)
    source_before = hashlib.sha256(source.read_bytes()).hexdigest()
    from OptiFEM.core import materials as materials_mod
    # T-238: per-part yields for the results.csv FOS columns.
    _EXPORT_CONTEXT["yields"] = materials_mod.part_yields(study, study_path.parent)
    _scoring_setup(study, study_path, legacy_stress=_resolve_limits(study)[1])
    csv_path, records, schema = _export_csv(study, workdir, export_dir,
                                            _study_material_table(study, study_path))
    pvd_path, vtu_manifest = _export_vtu_collection(
        study, workdir, export_dir, chosen, optimization.get("pareto") or [])
    copy_path, sidecar = _export_model_optimum(
        study, study_path, workdir, export_dir, chosen)
    if selection is not None:
        # The files keep their names; every manifest says what they hold.
        for path, payload in ((export_dir / "optimum.json", sidecar),
                              (export_dir / "vtu_manifest.json", vtu_manifest)):
            if path.name == "vtu_manifest.json":
                payload.setdefault("optimum", {}).update(kind="closest", feasible=False,
                                          label=selection["label"])
            else:
                payload.update(kind="closest", feasible=False,
                               label=selection["label"], note=NO_FEASIBLE_TEXT)
            path.write_text(json.dumps(payload, indent=2) + chr(10), encoding="utf-8")
    source_after = hashlib.sha256(source.read_bytes()).hexdigest()
    if source_before != source_after:
        raise ExportError("source document changed during export")
    artifacts = {}
    for path in [csv_path, export_dir / "results.schema.json", pvd_path,
                 export_dir / "vtu_manifest.json", copy_path,
                 export_dir / "optimum.json"]:
        artifacts[path.name] = {"path": str(path), "bytes": path.stat().st_size,
                                "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    for item in vtu_manifest["entries"]:
        path = export_dir / item["vtu"]
        artifacts[item["vtu"]] = {"path": str(path), "bytes": path.stat().st_size,
                                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    convergence = _export_convergence(workdir, export_dir, chosen)
    if convergence.get("path"):
        path = Path(convergence["path"])
        artifacts[path.name] = {"path": str(path), "bytes": path.stat().st_size,
                                "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    from OptiFEM.core.export_paths import relative_fields
    manifest = {"schema": "optifem/export/v1", "study": str(study_path),
                "workdir": str(workdir), "export_dir": str(export_dir),
                "csv": {"rows": len(records), "columns": len(schema["columns"]),
                        "path": str(csv_path)},
                "pvd_order": vtu_manifest["order"],
                "vtu": vtu_manifest["entries"],
                "scalar_range": vtu_manifest["scalar_range"],
                "model_optimum": sidecar,
                **({"selection": selection} if selection is not None else {}),
                "scope": schema.get("scope"),
                "convergence": convergence,
                "source_sha256_before": source_before,
                "source_sha256_after": source_after,
                "artifacts": artifacts,
                "environment": "freecadcmd" if "FreeCAD" in sys.modules else sys.executable}
    # T-219 (G-082): relative links so a moved/copied study still resolves.
    manifest.update(relative_fields(export_dir, workdir, study_path))
    (export_dir / "export_manifest.json").write_text(json.dumps(manifest, indent=2) + chr(10),
                                                     encoding="utf-8")
    scope = schema.get("scope") or {}
    print(json.dumps({"status": "done", "csv_rows": len(records),
                      "missing_result": scope.get("missing_result", 0),
                      "stores": {item["store"]: item.get("exported", 0)
                                 for item in scope.get("stores") or []},
                      "csv_columns": len(schema["columns"]),
                      "pvd_order": vtu_manifest["order"],
                      "source_unchanged": source_before == source_after,
                      "export_dir": str(export_dir)}, indent=2, sort_keys=True))
    return 0




def _export_convergence(workdir, export_dir, chosen):
    """T-238: copy workdir/convergence.json into the export when it belongs to
    the exported optimum; a stale copy in the export dir is removed."""
    source = Path(workdir) / CONVERGE_FILE
    target = Path(export_dir) / CONVERGE_FILE
    info = {"path": None, "status": "none"}
    if not source.is_file():
        if target.is_file():
            target.unlink()
        return info
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        info.update(status="unreadable", reason=str(exc))
        return info
    optimum = study_db.canonical_hash((chosen or {}).get("values") or {})
    if payload.get("optimum_hash") != optimum:
        if target.is_file():
            target.unlink()
        info.update(status="stale", reason="convergence.json is for another optimum "
                    "(%s); re-run Convergence" % str(payload.get("optimum_hash"))[:12])
        print("export: %s" % info["reason"], file=sys.stderr)
        return info
    shutil.copyfile(str(source), str(target))
    info.update(path=str(target), status="included",
                verdict=(payload.get("overall") or {}).get("verdict"))
    print("export: convergence.json included (%s)" % info["verdict"], file=sys.stderr)
    return info


def _summary_orders(summary):
    """T-230: order outcome of the variants a run_batch summary lists."""
    from OptiFEM.core import mesh_advisor
    results = []
    for item in (summary or {}).get("variants") or []:
        path = item.get("result_path") if isinstance(item, dict) else None
        if not path:
            continue
        try:
            results.append(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return mesh_advisor.order_outcome(results)


def _record_run_mesh(summary, study_path):
    """T-222: add the run's mesh (and its source) to summary.json."""
    try:
        study = _study_load(study_path)
    except Exception:
        return None
    info = _mesh_metadata(study)
    path = summary.get("summary_path")
    orders = _summary_orders(summary)
    if orders:
        info["mesh_orders"] = orders
        _warn_orders(orders)
    summary.update(info)
    if not path:
        return info
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        payload.update(info)
        Path(path).write_text(json.dumps(payload, indent=2, sort_keys=True) + chr(10),
                              encoding="utf-8")
    except (OSError, ValueError):
        pass
    return info


def _document_bbox(study, study_path):
    """Bounding box of the study parts in a temporary copy of the model.

    Returns (bbox or None, note). Needs FreeCAD; the source is never opened
    in place.
    """
    import tempfile
    from OptiFEM.core import mesh_advisor
    try:
        import FreeCAD  # noqa: F401
        from OptiFEM.core import document
    except Exception as exc:
        return None, "FreeCAD not importable here (%s); run via runner/optifem-run" % exc
    source = _base_document(study, study_path)
    if not source.is_file():
        return None, "model not found: %s" % source
    work = Path(tempfile.mkdtemp(prefix="optifem-mesh-advice-"))
    doc = None
    try:
        doc = document.open_base(source, work)
        try:
            doc.recompute()
        except Exception:
            pass
        bbox = mesh_advisor.document_bbox(doc, study)
        return bbox, "model %s" % source.name if bbox else "no solids with a box"
    except Exception as exc:
        return None, "cannot open the model: %s: %s" % (type(exc).__name__, exc)
    finally:
        if doc is not None:
            try:
                import FreeCAD
                FreeCAD.closeDocument(doc.Name)
            except Exception:
                pass
        shutil.rmtree(str(work), ignore_errors=True)


def _range_volumes(study, study_path, workdir, calib=None, bbox=None,
                   evaluator=None):
    """Volume basis of the parameter ranges for --mesh-advice (T-232).
    Reads the workdir's volume cache but never writes it."""
    from OptiFEM.core import mesh_advisor
    base = ((calib or {}).get("volume_mm3") or (bbox or {}).get("volume_mm3")
            or mesh_advisor.study_volume(study))
    try:
        return runner.design_volumes(
            study, _base_document(study, study_path), [], bounds=True,
            cache_dir=workdir if Path(workdir).is_dir() else None,
            evaluator=evaluator, base_volume=base, write=False)
    except Exception:
        return mesh_advisor.volume_basis(base, [], source="parameter bounds")


def mesh_advice(study_path, workdir=None, samples=10, workers=None, bbox=None,
                volume_info=None):
    """--mesh-advice payload: runs nothing, writes nothing (T-222)."""
    from OptiFEM.core import mesh_advisor
    study_path = Path(study_path).resolve()
    study = _study_load(study_path)
    if workdir is None:
        workdir = study_path.parent / "run"
    workdir = Path(workdir).resolve()
    note = "given"
    if bbox is None:
        bbox, note = _document_bbox(study, study_path)
    workers = int(workers or 1)
    effective = mesh_settings.effective_mesh(study)
    calib = mesh_advisor.calibration(workdir, study) if workdir.is_dir() else None
    if volume_info is None:
        # T-232: the base design and the largest design in the ranges.
        volume_info = _range_volumes(study, study_path, workdir, calib, bbox)
    payload = mesh_advisor.advice(study, size=effective["size"],
                                  order=effective["order"],
                                  workdir=workdir if workdir.is_dir() else None,
                                  bbox=bbox, samples=samples, workers=workers,
                                  effective=effective, calib=calib,
                                  source=mesh_settings.mesh_source(study),
                                  volume_info=volume_info)
    payload["bbox_note"] = note
    payload["study"] = str(study_path)
    payload["workdir"] = str(workdir)
    payload["study_mesh_key"] = mesh_settings.study_mesh(study)
    payload["staleness"] = {key: value for key, value in mesh_settings.staleness(
        study, workdir).items() if key != "artifacts"}
    if payload["recommended"]:
        # The recommendation's own estimate, for comparison with a pilot.
        payload["estimate_recommended"] = mesh_advisor.estimate(
            payload["recommended"], effective["order"], payload["calibration"],
            samples, workers,
            volume_mm3=((volume_info or {}).get("volume_mm3")
                        or (payload["calibration"] or {}).get("volume_mm3")
                        or (bbox or {}).get("volume_mm3")
                        or mesh_advisor.study_volume(study)),
            contact=mesh_advisor.contact_kind(study))
    return payload


def _advice_lines(payload):
    from OptiFEM.core import mesh_advisor
    lines = ["mesh: %s (%s)" % (mesh_settings.text(payload["effective"]),
                                payload["source"]),
             "verify: %s" % mesh_settings.text(payload["verify_mesh"])]
    basis = payload.get("basis") or {}
    if payload.get("recommended"):
        lines.append("recommended: %g mm (%s)" % (payload["recommended"],
                                                  basis.get("text", "")))
    else:
        lines.append("recommended: n/a (%s)" % (basis.get("note")
                                                or payload.get("bbox_note")))
    lines.extend(mesh_advisor.estimate_lines(payload.get("estimate")))
    plan = payload.get("memory_plan") or {}
    if plan.get("message"):
        # T-231: what the launch guard would do with these workers.
        lines.append("Launch guard (%d worker(s) requested): %s"
                     % (plan.get("workers_requested") or 1, plan["message"]))
    lines.append(payload["accuracy_band"]["text"])
    for row in payload.get("warnings") or []:
        lines.append("WARN %s" % row["text"])
    return lines


def _resolve_auto_args(args):
    """T-239: 'auto' workers start at cores - 2 (converge: at most 2, one per
    target); the memory guard lowers them per phase. 'auto' threads are set
    per phase/launch (_run_fea, core.runner.run_batch)."""
    from OptiFEM.core import hardware
    _AUTO["workers"] = any(hardware.is_auto(value) for value in
                           (args.workers, args.optimize_workers))
    _AUTO["threads"] = hardware.is_auto(args.threads_per_worker)
    cap = hardware.auto_workers_cap()
    if hardware.is_auto(args.optimize_workers):
        args.optimize_workers = cap
    if hardware.is_auto(args.workers):
        args.workers = min(2, cap) if args.converge else cap
    if _AUTO["threads"]:
        args.threads_per_worker = 1
    if _AUTO["workers"] or _AUTO["threads"]:
        print("run_study: resources: workers %s, threads %s (cores %d - %d)"
              % ("auto <= %d" % (min(2, cap) if args.converge else cap)
                 if _AUTO["workers"] else "as set",
                 "auto" if _AUTO["threads"] else args.threads_per_worker,
                 hardware.total_cores(), hardware.RESERVED_CORES),
              file=sys.stderr, flush=True)
    return args


def _offload_settings(args, argv):
    """Package settings from the stage options of a local run (T-239)."""
    explicit = set(item.split("=", 1)[0] for item in argv if item.startswith("--"))
    settings = {"workers": args.offload_workers,
                "threads_per_worker": args.offload_threads,
                "samples": args.optimize_samples, "seed": args.optimize_seed,
                "selection": args.selection, "timeout_s": args.timeout,
                "mesh": {"size": args.mesh_size, "order": args.mesh_order}}
    converge = {}
    if "--converge-levels" in explicit:
        converge["levels"] = args.converge_levels
    if "--converge-ratio" in explicit:
        converge["ratio"] = args.converge_ratio
    if "--converge-targets" in explicit:
        converge["targets"] = args.converge_targets
    if converge:
        settings["converge"] = converge
    if args.resume:
        # T-250 (G-139): --converge ... --resume against a folder that holds
        # convergence results keeps its finished levels.
        settings["converge_resume"] = True
    if args.allow_memory_overcommit:
        settings["allow_memory_overcommit"] = True
    return settings


def _offload_main(parser, args, argv):
    """--offload-export / --import-results (T-239): no solve here."""
    from OptiFEM.core import offload
    if args.offload_export and args.import_results:
        parser.error("--offload-export and --import-results are separate steps")
    if args.import_results:
        try:
            result = offload.import_results(args.import_results, study_path=args.study,
                                            into=args.into)
        except offload.OffloadError as exc:
            print("run_study: import refused: %s" % exc, file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({key: value for key, value in result.items()
                              if key != "manifest"}, indent=2, sort_keys=True))
        else:
            print(offload.import_text(result))
            print("folder: %s" % result["dest"])
        return 0
    if not args.study:
        parser.error("--offload-export needs --study")
    if args.offload_stages:
        stages = [item for item in args.offload_stages.split(",") if item.strip()]
    elif args.optimize:
        stages = ["optimize"]
    elif args.converge:
        stages = ["converge"]
    else:
        stages = ["pilot"]
    out = Path(args.offload_export)
    out_path = None if (out.is_dir() or str(args.offload_export).endswith("/")) else out
    try:
        result = offload.build_package(
            args.study, stages, _offload_settings(args, argv), out_path=out_path,
            out_dir=out if out_path is None else None,
            full_chain="pilot" in stages and "optimize" in stages,
            converge_source=args.converge_source)
    except offload.OffloadError as exc:
        print("run_study: package refused: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({key: value for key, value in result.items() if key != "job"},
                         indent=2, sort_keys=True))
    else:
        print("package: %s (%s, sha256 %s)" % (result["path"],
                                               offload.human_bytes(result["bytes"]),
                                               result["sha256"]))
        print("runs: %s" % result["line"])
    return 0


def _offload_slurm_main(parser, args, argv):
    """--offload slurm (T-254): write the Slurm package; nothing runs here."""
    from OptiFEM.core import offload, offload_slurm
    if not args.study:
        parser.error("--offload slurm needs --study")
    if not args.slurm_out:
        parser.error("--offload slurm needs --slurm-out <dir or zip>")
    stages = _offload_stages(args)
    try:
        result = offload_slurm.build_slurm_package(
            args.study, stages, _offload_settings(args, argv), out=args.slurm_out,
            mode=args.slurm_mode, partition=args.slurm_partition,
            account=args.slurm_account, time=args.slurm_time,
            max_array=args.slurm_max_array, calib_dir=args.workdir,
            full_chain="pilot" in stages and "optimize" in stages,
            converge_source=args.converge_source)
    except offload.OffloadError as exc:
        print("run_study: Slurm package refused: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({key: value for key, value in result.items() if key != "job"},
                         indent=2, sort_keys=True))
        return 0
    print("slurm package: %s (%s, sha256 %s)" % (result["path"],
                                                 offload.human_bytes(result["bytes"]),
                                                 result["sha256"]))
    print("runs: %s" % offload.plan_text(result["job"]))
    for name, item in result["plan"]["roles"].items():
        print("  %s" % item["line"])
    for line in result["plan"]["lines"]:
        print("  %s" % line)
    print("README: %s (also slurm/README.md in the zip)" % result["readme"])
    return 0


def _runner_version():
    try:
        from OptiFEM.core import offload
        return offload.RUNNER_IMAGE_VERSION
    except Exception:  # pragma: no cover - help text only
        return "?"


def _offload_stages(args):
    if args.offload_stages:
        return [item for item in args.offload_stages.split(",") if item.strip()]
    if args.optimize:
        return ["optimize"]
    if args.converge:
        return ["converge"]
    return ["pilot"]


def _inside_freecad():
    try:
        import FreeCAD  # noqa: F401
        return True
    except Exception:
        return False


def _offload_local_mesh_argv(args, record, dest):
    """T-244 (G-133): the mesh override for the local export/report steps:
    the flags given now, else the override the job's solving stages ran with
    (offload.json, or the imported job.json for older records)."""
    from OptiFEM.core import offload_ssh as ossh
    stored = ossh.record_mesh_override(record, dest) or {}
    size = getattr(args, "mesh_size", None)
    order = getattr(args, "mesh_order", None)
    size = size if isinstance(size, (int, float)) else None
    order = order if isinstance(order, int) else None
    override = ossh.mesh_override(size if size is not None else stored.get("size"),
                                  order if order is not None else stored.get("order"))
    return ossh.mesh_override_argv({"mesh_override": override})


def _offload_local_stages(study, dest, args, say, record=None):
    """T-240: export and report run LOCALLY on the imported folder (CLI
    --offload ssh with --export/--report). Inside FreeCADCmd they run in
    this process, else through the addon's cli/optifem-run launcher.
    T-244 (G-133): with the same --mesh-size/--mesh-order as the solving
    stages, so the report does not refuse results computed with them."""
    stages = [name for name, wanted in (("export", args.export),
                                        ("report", args.report)) if wanted]
    mesh_argv = _offload_local_mesh_argv(args, record, dest)
    if mesh_argv and stages:
        say("optifem-offload: local %s with the job's mesh override (%s)"
            % (" and ".join(stages), " ".join(mesh_argv)))
    for stage in stages:
        stage_argv = ["--study", str(study), "--workdir", str(dest), "--" + stage]
        stage_argv += mesh_argv
        if stage == "report" and args.report_backend:
            stage_argv += ["--report-backend", args.report_backend]
        say("optifem-offload: local %s on %s" % (stage, dest))
        if _inside_freecad():
            code = main(stage_argv)
        else:
            launcher = ROOT / "optifem-run"
            code = subprocess.call(["/bin/bash", str(launcher), "run_study.py"] + stage_argv,
                                   cwd=str(ROOT.parent))
        if code not in (0, None):
            say("optifem-offload: local %s failed (exit %s)" % (stage, code))
            return code
    return 0


def _offload_ssh_main(parser, args, argv):
    """T-240: --offload ssh and its attach/resume/stop/status/test/agent."""
    from OptiFEM.core import offload
    from OptiFEM.core import offload_ssh as ossh

    def say(text):
        print(text, flush=True)

    if args.offload_agent:
        try:
            ossh.agent_serve(on_line=say)
        except KeyboardInterrupt:
            return 0
        return 0
    if args.offload_install_artifacts:
        return _offload_install_artifacts(args.offload_install_artifacts, say)
    prefix = (args.offload_prefix or os.environ.get("OPTIFEM_OFFLOAD_PREFIX")
              or ossh.DEFAULT_PREFIX)
    tag = (args.offload_image or os.environ.get("OPTIFEM_OFFLOAD_IMAGE")
           or offload.runner_image())
    try:
        ossh.validate_name(prefix + "x")
        ossh.validate_tag(tag)
        if args.offload_test or args.offload_upload_image:
            if not args.host or not args.remote_dir:
                parser.error("--offload-test/--offload-upload-image need --host and "
                             "--remote-dir")
            ossh.validate_host(args.host)
            ossh.validate_remote_dir(args.remote_dir)
            transport = ossh.Transport(args.host)
            local = ossh.local_image(tag, args.offload_image_tar)
            toolchain = ossh.local_toolchain(tar=args.offload_toolchain_tar)
            pre = ossh.preflight(transport, args.remote_dir, tag, local,
                                 toolchain=toolchain,
                                 toolchain_dir=args.offload_toolchain_dir)
            if args.offload_upload_image:
                outcome = ossh.ensure_image(transport, pre, local, on_line=say,
                                            upload_only=True)
                say("image tar on %s: %s (%s)" % (args.host, outcome.get("remote_tar"),
                                                  (outcome.get("upload") or {})
                                                  .get("action")))
                if outcome.get("load_refused"):
                    say("load would be refused: %s" % outcome["load_refused"])
                return 0
            if args.json:
                print(json.dumps({key: value for key, value in pre.items()},
                                 indent=2, sort_keys=True, default=str))
            else:
                say(pre["line"])
                for text in pre["reasons"][1:] + pre["warnings"]:
                    say("  " + text)
            return 0 if pre["ok"] else 2
        if not args.workdir:
            parser.error("offload over SSH needs --workdir (the local offload folder)")
        folder = Path(args.workdir).resolve()
        if args.offload_status:
            return _offload_status(folder, args, say)
        if args.offload_attach or args.offload_resume or args.offload_stop:
            return _offload_follow(folder, args, say)
        return _offload_launch(parser, folder, args, argv, prefix, tag, say)
    except ossh.SSHError as exc:
        print("run_study: offload %s: %s" % ("refused" if exc.kind in (
            "input", "auth", "hostkey", "route", "disk", "image", "docker-missing",
            "docker-permission", "dir", "memory", "agent") else "failed", exc),
            file=sys.stderr, flush=True)
        if args.workdir:
            folder = Path(args.workdir)
            record = ossh.read_record(folder)
            if record is not None:
                if record.get("state") == "preparing":
                    record["state"] = "refused"
                record["reason"] = str(exc)
                ossh.event(record, "error", {"kind": exc.kind, "text": str(exc)})
                ossh.write_record(folder, record)
            _record_exit(folder, "offload: %s" % exc, state="refused"
                         if exc.kind not in ("remote", "docker") else "failed",
                         stage="offload", exit_code=2)
        return 2
    except offload.OffloadError as exc:
        print("run_study: offload refused: %s" % exc, file=sys.stderr, flush=True)
        if args.workdir:
            _record_exit(Path(args.workdir), "offload: %s" % exc, state="refused",
                         stage="offload", exit_code=2)
        return 2


def _offload_attacher(folder, record, args, say, stop_now=False):
    from OptiFEM.core import offload_ssh as ossh
    stage_argv = ["--offload-attach", "--workdir", str(folder)]

    def on_stage(stage):
        _record_stage(folder, stage, stage_argv, resume=bool(args.offload_resume))
        return _STAGE["token"]

    transport = ossh.Transport(record["host"])
    return ossh.Attacher(transport, folder, on_stage=on_stage, on_line=say,
                         study_path=record.get("study"), stop_now=stop_now)


def _offload_finish_code(folder, code, record, args, say):
    """Exit record for the Run tab and the CLI exit code of a follow."""
    if code == 0:
        _clear_exit(folder)
        dest = (record.get("imported") or {}).get("dest")
        if dest and (args.export or args.report):
            local = _offload_local_stages(record.get("study"), dest, args, say,
                                          record=record)
            if local not in (0, None):
                return 1
        return 0
    states = {3: "stopped", 2: "refused", 4: "failed", 5: "failed"}
    _record_exit(folder, "offload: %s" % (record.get("reason") or record.get("state")),
                 state=states.get(code, "failed"), stage="offload", exit_code=code)
    return code


def _offload_follow(folder, args, say):
    from OptiFEM.core import offload_ssh as ossh
    record = ossh.read_record(folder)
    if record is None:
        print("run_study: no offload record (offload.json) in %s" % folder,
              file=sys.stderr)
        return 2
    _clear_exit(folder)
    if args.offload_stop:
        stage = _read_stage(folder) or {}
        if stage.get("pid") and stage.get("pid") != os.getpid() and \
                _pid_alive(stage["pid"]) and record.get("state") in ossh.ACTIVE_STATES:
            ossh.request_stop(folder)
            say("optifem-offload: stop requested; the attached poller (pid %s) stops "
                "the remote job and fetches its results" % stage["pid"])
            return 0
        ossh.request_stop(folder)
    if args.offload_resume:
        transport = ossh.Transport(record["host"])
        ossh.resume_remote(transport, record, folder, on_line=lambda text: say(
            "optifem-offload: %s" % text))
        record = ossh.read_record(folder)
    _record_stage(folder, "offload", ["--workdir", str(folder)],
                  resume=bool(args.offload_resume))
    attacher = _offload_attacher(folder, record, args, say,
                                 stop_now=bool(args.offload_stop))
    code, record = attacher.run()
    ossh.clear_stop_request(folder)
    return _offload_finish_code(folder, code, record, args, say)


def _offload_status(folder, args, say):
    from OptiFEM.core import offload_ssh as ossh
    record = ossh.read_record(folder)
    if record is None:
        say("no offload record (offload.json) in %s" % folder)
        return 1
    live = None
    try:
        live = ossh.remote_status(ossh.Transport(record["host"]), record)
    except ossh.SSHError as exc:
        live = {"error": str(exc)}
    if args.json:
        print(json.dumps({"record": record, "remote": live}, indent=2, sort_keys=True,
                         default=str))
        return 0
    say(ossh.status_text(record))
    if live and not live.get("error"):
        state = live.get("state") or {}
        say("remote: container %s %s (exit %s); job %s" % (
            record.get("container"), live["container"]["status"],
            live["container"]["exit_code"], state.get("state")))
        for item in state.get("stages") or []:
            say("  %-9s %s" % (item.get("stage"), item.get("state")))
    elif live:
        say("remote not reachable: %s" % live["error"])
    return 0


def _offload_launch(parser, folder, args, argv, prefix, tag, say):
    from OptiFEM.core import offload
    from OptiFEM.core import offload_ssh as ossh
    if not args.study or not args.host or not args.remote_dir:
        parser.error("--offload ssh needs --study, --host and --remote-dir")
    host = ossh.validate_host(args.host)
    remote_dir = ossh.validate_remote_dir(args.remote_dir)
    existing = ossh.read_record(folder)
    if existing is not None and existing.get("state") not in ossh.FINAL_STATES + (
            "preparing", "planned"):
        print("run_study: %s already holds offload job %s (state %s); use "
              "--offload-attach or --offload-resume" % (folder, existing.get("token"),
                                                       existing.get("state")),
              file=sys.stderr)
        return 2
    stages = _offload_stages(args)
    token = args.offload_token or offload.new_token()
    folder.mkdir(parents=True, exist_ok=True)
    _clear_exit(folder)
    ossh.clear_stop_request(folder)
    _record_stage(folder, "offload", argv)
    built = offload.build_package(
        args.study, stages, _offload_settings(args, argv), out_dir=folder, token=token,
        full_chain="pilot" in stages and "optimize" in stages,
        converge_source=args.converge_source)
    if built["job"].get("seed"):
        seed = built["job"]["seed"]
        say("optifem-offload: convergence seeded from %s (%d file(s), %d store(s), %d "
            "measurement record(s)); results come back into that folder"
            % (seed["source_workdir"], seed["files"], len(seed["stores"]),
               seed["measurement_records"]))
    say("optifem-offload: package %s (%s, sha256 %s): %s" % (
        Path(built["path"]).name, offload.human_bytes(built["bytes"]), built["sha256"],
        built["line"]))
    transport = ossh.Transport(host)
    local = ossh.local_image(tag, args.offload_image_tar)
    toolchain = ossh.local_toolchain(tar=args.offload_toolchain_tar)
    record = ossh.new_record(host, remote_dir, token, Path(args.study).resolve(), folder,
                             prefix=prefix, tag=tag, local=local,
                             toolchain_id=toolchain["id"],
                             toolchain_dir=args.offload_toolchain_dir)
    record["job_id"] = built["job"]["id"]
    record["plan"] = built["line"]
    record["local_stages"] = [name for name, wanted in (("export", args.export),
                                                        ("report", args.report))
                              if wanted]
    # T-244 (G-133): kept for the local export/report and any re-attach/Resume.
    record["mesh_override"] = ossh.mesh_override(args.mesh_size, args.mesh_order)
    ossh.write_record(folder, record)
    pre = ossh.preflight(transport, remote_dir, tag, local, job=built["job"],
                         package_bytes=built["bytes"], toolchain=toolchain,
                         toolchain_dir=args.offload_toolchain_dir)
    record["preflight"] = {key: pre.get(key) for key in (
        "line", "cores", "mem_total_bytes", "mem_available_bytes", "dir_free_bytes",
        "docker", "docker_root", "docker_root_free_bytes", "image", "toolchain",
        "reasons", "warnings", "kinds")}
    ossh.write_record(folder, record)
    say("optifem-offload: %s" % pre["line"])
    for text in pre["warnings"]:
        say("optifem-offload: %s" % text)
    if not pre["ok"]:
        raise ossh.SSHError(pre["kinds"][0], pre["reasons"])
    if args.plan_only:
        return _offload_plan(transport, record, pre, built, folder, say)
    outcome = ossh.ensure_image(transport, pre, local, on_line=lambda text: say(
        "optifem-offload: %s" % text))
    record["image"]["remote_id"] = outcome.get("image_id")
    record["image"]["upload"] = outcome.get("upload")
    ossh.event(record, "image", {key: outcome.get(key) for key in
                                 ("decision", "loaded", "image_id")})
    ossh.write_record(folder, record)
    # T-241: the toolchain folder (set up once per remote; then only the job
    # zip moves).
    tc_outcome = ossh.ensure_toolchain(transport, pre, toolchain, prefix=prefix,
                                       on_line=lambda text: say("optifem-offload: %s"
                                                                % text))
    if record.get("toolchain") is not None:
        record["toolchain"].update(decision=(pre.get("toolchain") or {}).get("decision"),
                                   upload=tc_outcome.get("upload"),
                                   setup=tc_outcome.get("setup"))
    ossh.event(record, "toolchain", {key: tc_outcome.get(key) for key in
                                     ("decision", "id", "dir")})
    ossh.write_record(folder, record)
    ossh.launch(transport, record, built["path"], pre, folder,
                on_line=lambda text: say("optifem-offload: %s" % text))
    record = ossh.read_record(folder)
    attacher = _offload_attacher(folder, record, args, say)
    code, record = attacher.run()
    ossh.clear_stop_request(folder)
    return _offload_finish_code(folder, code, record, args, say)


def _offload_plan(transport, record, pre, built, folder, say):
    """--plan-only: preflight plus the remote resource plan (optifem-job plan
    in a short-lived --rm container; nothing is solved)."""
    from OptiFEM.core import offload_ssh as ossh
    if (pre.get("image") or {}).get("decision") != "present":
        say("optifem-offload: plan-only: %s; the remote plan needs the image on the "
            "remote (it is uploaded at Start)" % pre["image"]["text"])
        record["state"] = "planned"
        ossh.write_record(folder, record)
        return 0
    layout = ossh.remote_layout(record["remote_dir"], record["token"],
                                Path(built["path"]).name)
    ossh.put_verified(transport, built["path"], layout["package"], built["sha256"])
    name = ossh.validate_name("%splan-%s" % (record["prefix"], record["token"]))
    if (pre.get("toolchain") or {}).get("decision") not in ("ready", "none"):
        say("optifem-offload: plan-only: %s; the remote plan needs the toolchain on the "
            "remote (it is set up at Start)" % pre["toolchain"]["text"])
        record["state"] = "planned"
        ossh.write_record(folder, record)
        return 0
    # T-245: the plan runs the PACKAGE's addon (the code the stages will run;
    # the image's own entry point may be older): unpacked into the
    # container's /tmp, then its optifem_job.py plan (nothing is solved).
    script = ('set -e; d=$(mktemp -d); python3 -c "import sys, zipfile; '
              'zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$1" "$d"; '
              'exec python3 "$d/addon/Mod/OptiFEM/cli/optifem_job.py" plan "$1" --json')
    argv = ["docker", "run", "--rm", "--name", name, "--user",
            "%d:%d" % (pre["uid"], pre["gid"]), "--memory",
            ossh.memory_limit(pre["mem_available_bytes"]), "-v",
            "%s:%s" % (layout["root"], ossh.CONTAINER_WORK)] + \
        ossh.host_label_env(record) + ossh.toolchain_mount(record) + [
            "--entrypoint", "/bin/sh", record["image"]["tag"], "-c", script, "sh",
            layout["container_package"]]
    result = transport.run(argv, timeout=900)
    try:
        plan = json.loads(result.out)
    except ValueError:
        plan = None
    if plan is None:
        say("optifem-offload: remote plan failed (exit %s): %s"
            % (result.rc, (result.err or result.out).strip()[-400:]))
        return 1
    record["remote_plan"] = plan
    record["state"] = "planned"
    ossh.write_record(folder, record)
    say("optifem-offload: remote plan (%d cores, %s after the reserve):"
        % (plan.get("cores") or 0, offload_human(plan.get("budget_bytes"))))
    for item in plan.get("stages") or []:
        if item.get("lines"):
            # T-245: a seeded converge stage prints its whole level plan.
            say("  %-20s" % item.get("phase"))
            for line in item["lines"]:
                say("    %s" % line)
            continue
        say("  %-20s %s" % (item.get("phase"), item.get("line")))
    return 0 if not any(item.get("refuse") for item in plan.get("stages") or []) else 2


def _offload_install_artifacts(source, say):
    """G-123: copy the verified slim image tar and toolchain tar (with their
    .sha256 and facts files) from source into <app data>/OptiFEM/offload/,
    where the CLI and the offload agent find them without OPTIFEM_RUNNER_DIR
    (a real copy, so a later rebuild in source never changes them)."""
    import shutil
    from OptiFEM.core import offload
    from OptiFEM.core import offload_ssh as ossh
    source = Path(source).expanduser().resolve()
    dest = ossh.artifacts_dir()
    image = "optifem-runner-%s" % offload.RUNNER_IMAGE_VERSION
    toolchain = offload.toolchain_name()
    groups = [(image + ".tar.gz", [image + ".tar.gz.sha256", image + ".versions.txt"]),
              (toolchain + ".tar.gz", [toolchain + ".tar.gz.sha256", toolchain + ".json"])]
    problems = []
    for tar, extras in groups:
        for name in [tar] + extras:
            if not (source / name).is_file():
                problems.append("%s is missing in %s" % (name, source))
    if problems:
        for text in problems:
            say("offload artifacts: %s" % text)
        return 2
    for tar, extras in groups:
        want = ossh._sha_file_value(source / (tar + ".sha256"))
        got = offload.sha256_file(source / tar)
        if want != got:
            say("offload artifacts: %s does not verify (sha256 %s, expected %s)"
                % (tar, got, want))
            return 2
    dest.mkdir(parents=True, exist_ok=True)
    for tar, extras in groups:
        for name in [tar] + extras:
            target = dest / name
            if target.exists() and target.stat().st_size == (source / name).stat().st_size \
                    and offload.sha256_file(target) == offload.sha256_file(source / name):
                continue
            temp = dest / (".%s.%d.tmp" % (name, os.getpid()))
            if temp.exists():
                temp.unlink()
            shutil.copyfile(str(source / name), str(temp))
            how = "copied"
            os.replace(str(temp), str(target))
            say("offload artifacts: %s %s" % (how, target))
        got = offload.sha256_file(dest / tar)
        if got != ossh._sha_file_value(dest / (tar + ".sha256")):
            say("offload artifacts: installed %s does not verify" % (dest / tar))
            return 2
        say("offload artifacts: %s ok (sha256 %s)" % (dest / tar, got))
    return 0


def offload_human(value):
    from OptiFEM.core import offload
    return offload.human_bytes(value or 0)


def _study_or_none(path):
    try:
        return _study_load(path) if path else None
    except Exception:
        return None


def _run_stage(stage, root, argv, resume, timeout, call):
    """T-225: run one optimize/export stage and leave an explicit exit record
    for a refusal (memory guard, inputs), a stop, or a failure."""
    if root is not None:
        _clear_exit(root)
    _record_stage(root, stage, argv, timeout=timeout, resume=resume)
    try:
        code = call()
    except SystemExit as exc:
        text = str(exc.code if exc.code is not None else "")
        if isinstance(exc.code, int) or not text:
            if exc.code not in (0, None):
                _record_exit(root, "%s exited with code %s" % (stage, exc.code),
                             stage=stage, exit_code=exc.code)
            raise
        low = text.lower()
        if "stopped by user" in low:
            state = "stopped"
        elif "cannot start" in low or "no active parameters" in low:
            state = "refused"
        else:
            state = "failed"
        _record_exit(root, text, state=state, stage=stage, exit_code=1)
        raise
    except Exception as exc:
        _record_exit(root, "%s: %s" % (type(exc).__name__, exc), stage=stage,
                     exit_code=1)
        raise
    if code not in (0, None):
        _record_exit(root, _stage_failure_text(stage, root, code), stage=stage,
                     exit_code=code)
    return code


def _stage_failure_text(stage, root, code):
    if stage == "optimize":
        payload = None
        try:
            payload = json.loads((Path(root) / "optimization.json").read_text(
                encoding="utf-8"))
        except Exception:
            payload = None
        if isinstance(payload, dict):
            for key in ("reason", "message", "status"):
                if payload.get(key):
                    return "optimize: %s" % payload[key]
    return "%s exited with code %s" % (stage, code)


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
    if os.environ.get("OPTIFEM_TEST_BANNER") == "1":
        # Test hook: reproduce the FreeCAD snap wrapper line that precedes Python.
        snap_lib = os.path.join(os.sep, "snap", "freecad", "common", ".local", "lib")
        print("Adding snap-specific PYTHONPATH to sys.path: %s"
              % os.path.join(snap_lib, "python3.12", "site-packages"), flush=True)
    parser = argparse.ArgumentParser(description="Run an OptiFEM S4 variant batch")
    parser.add_argument("--study")
    parser.add_argument("--samples", "--n", dest="samples", type=int, default=10)
    parser.add_argument("--workers", type=_int_or_auto, default=None)
    parser.add_argument("--threads-per-worker", type=_int_or_auto, default=1,
                        metavar="N|auto",
                        help="ccx threads per worker (default 1); threads x "
                             "workers must not exceed the usable cores, and "
                             "should leave 2 cores free")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--store", default=None)
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--timeout", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--keep-bulk", type=int, default=None)
    parser.add_argument("--disk-mode", choices=("refuse", "warn"), default="refuse")
    parser.add_argument("--per-run-mib", type=float, default=None)
    parser.add_argument("--detach", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--json-out", default=None,
                        help="write the status payload as one JSON document to PATH")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--retries", type=int, default=1,
                        help="bounded retries for transient ccx/gmsh/FreeCAD failures")
    parser.add_argument("--retry-backoff", type=float, default=0.5,
                        help="seconds before the first retry (doubles each retry)")
    parser.add_argument("--stub-script", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--optimize", action="store_true")
    parser.add_argument("--optimize-samples", type=int, default=96)
    parser.add_argument("--optimize-seed", type=int, default=0)
    parser.add_argument("--optimize-workers", type=_int_or_auto, default=3)
    parser.add_argument("--doe-index", default=None, metavar="I[,J...]",
                        help="with --optimize: solve only these DOE rows (0-based; "
                             "the same rows as the full DOE) and stop after the DOE "
                             "(T-254: one Slurm array task)")
    parser.add_argument("--selection", choices=SELECTION_MODES, default=None,
                        help="optimize selection; wins over study.json and the Run "
                             "tab's study-ui-settings.json (default surrogate)")
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--rescore", action="store_true",
                        help="T-247: recompute the stress measures and feasibility "
                             "of every solved row of --workdir with the study's "
                             "stress measure and limits from the saved job.inp/"
                             "job.frd (no solving); rows without those files are "
                             "listed as needing a re-solve; writes rescore.json")
    parser.add_argument("--export-dir", default=None)
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--report-dir", default=None)
    parser.add_argument("--report-backend", choices=("auto", "latex", "html", "qt"),
                        default="auto")
    parser.add_argument("--paraview", choices=("auto", "on", "off"), default="auto",
                        help="headless ParaView figures in the report: auto probes, "
                             "on requires them, off skips")
    parser.add_argument("--paraview-bin", default=None, metavar="PATH",
                        help="explicit pvbatch/pvpython executable; wins over "
                             "PARAVIEW_BIN and discovery")
    parser.add_argument("--report-pdflatex", default=None,
                        help="pdflatex executable; defaults to the installer's "
                             "~/.config/OptiFEM/tex.json, then PATH")
    parser.add_argument("--mesh-size", type=float, default=None, metavar="MM",
                        help="override the study mesh size for this invocation "
                             "only (never written to study.json)")
    parser.add_argument("--mesh-order", type=int, choices=(1, 2), default=None,
                        help="override the study mesh order for this invocation "
                             "only (never written to study.json)")
    parser.add_argument("--mesh-advice", action="store_true",
                        help="print the mesh recommendation, estimate, accuracy "
                             "band and warnings for --study/--workdir; runs nothing")
    parser.add_argument("--allow-memory-overcommit", action="store_true",
                        help="launch even when the projected memory exceeds "
                             "MemAvailable minus the reserve (the machine may "
                             "swap or hang); never used by the Run tab")
    parser.add_argument("--plan-only", action="store_true",
                        help="with --optimize: show which DOE samples would be "
                             "reused (same mesh and study inputs), ignored and "
                             "run, then exit; solves and writes nothing")
    parser.add_argument("--converge", action="store_true",
                        help="mesh convergence check (F-03): re-solve the chosen "
                             "optimum and the baseline at h0, h0/r, h0/r^2 (study "
                             "order), Richardson/GCI, verdicts, convergence.json")
    parser.add_argument("--converge-levels", type=int, default=3, metavar="N",
                        help="number of mesh levels (default 3, at least 3)")
    parser.add_argument("--converge-ratio", type=float, default=1.5, metavar="R",
                        help="refinement ratio between levels (default 1.5); "
                             "lowered automatically (not below 1.15) when the "
                             "finest level does not fit in memory")
    parser.add_argument("--converge-targets", default="optimum,baseline",
                        help="comma list of optimum, baseline (default both)")
    parser.add_argument("--converge-source", default=None, metavar="DIR",
                        help="with --offload/--offload-export and the converge "
                             "stage alone: the local working folder whose "
                             "optimization.json, study stores and measurement "
                             "records the package carries (T-245); its results "
                             "are imported back into this folder")
    parser.add_argument("--converge-seed", default=None, metavar="DIR",
                        help="with --converge: copy this seed (a packaged working "
                             "folder; 'auto' = <study dir>/../seed/work) into an "
                             "empty --workdir first (offload runner, T-245)")
    parser.add_argument("--allow-stale-mesh", action="store_true",
                        help="report results computed with another mesh than "
                             "the study's (refused by default)")
    # T-239 (F-04): offload to the Docker runner (core/offload.py).
    parser.add_argument("--offload-export", default=None, metavar="ZIP",
                        help="write a job package for the offload runner (the "
                             "solving stages only) and exit; with --study and "
                             "the stage options of a local run")
    parser.add_argument("--offload-stages", default=None, metavar="LIST",
                        help="comma list of pilot, optimize, converge (default: "
                             "optimize with --optimize, converge with --converge, "
                             "else pilot)")
    parser.add_argument("--offload-workers", default="auto", metavar="N|auto",
                        help="workers on the remote (default auto: cores - 2, "
                             "then the memory guard)")
    parser.add_argument("--offload-threads", default="auto", metavar="N|auto",
                        help="ccx threads per worker on the remote (default auto)")
    parser.add_argument("--import-results", default=None, metavar="ZIP",
                        help="check an offload result zip and extract it into a "
                             "new folder <study folder>/run-offload-<token>")
    parser.add_argument("--into", default=None, metavar="DIR",
                        help="with --import-results: the new folder to create "
                             "instead of <study folder>/run-offload-<token>")
    # T-240 (F-04): offload over SSH (core/offload_ssh.py; docs/CLI.md).
    parser.add_argument("--offload", choices=("ssh", "slurm"), default=None,
                        help="run the solving stages on a remote Docker host over "
                             "SSH: package, upload, launch, follow, fetch and "
                             "import (needs --host, --remote-dir, --study, "
                             "--workdir = the local offload folder)")
    # T-254 (F-04 part 4): Slurm package (core/offload_slurm.py).
    parser.add_argument("--slurm-out", default=None, metavar="DIR|ZIP",
                        help="with --offload slurm: folder (or .zip path) for "
                             "optifem-slurm-<study>-<token>.zip and its README")
    parser.add_argument("--slurm-mode", choices=("single", "array"), default="single",
                        help="single: the whole chain in one job; array: pilot job, "
                             "one array task per DOE sample, gather job")
    parser.add_argument("--slurm-partition", default=None, metavar="P")
    parser.add_argument("--slurm-account", default=None, metavar="A")
    parser.add_argument("--slurm-time", default=None, metavar="HH:MM:SS",
                        help="--time of every job (default: the plan's estimate x "
                             "1.5, at least 30 min)")
    parser.add_argument("--slurm-max-array", type=int, default=None, metavar="N",
                        help="array tasks running at once (--array=0-(N-1)%%max; "
                             "default 8)")
    parser.add_argument("--host", default=None, metavar="HOST",
                        help="ssh-config alias or user@host (key login; a "
                             "password is never asked for)")
    parser.add_argument("--remote-dir", default=None, metavar="ABS",
                        help="absolute folder on a large drive of the remote "
                             "(images/, jobs/, runs/<token>/ go there)")
    parser.add_argument("--offload-attach", action="store_true",
                        help="re-attach to the offload job of --workdir "
                             "(offload.json) and follow it to the end")
    parser.add_argument("--offload-resume", action="store_true",
                        help="re-attach when the remote job still runs, else "
                             "resume it in the same remote folder, then follow it")
    parser.add_argument("--offload-stop", action="store_true",
                        help="stop the remote job of --workdir and fetch its "
                             "stopped result zip")
    parser.add_argument("--offload-status", action="store_true",
                        help="one status line of the offload job of --workdir "
                             "(live from the remote when reachable)")
    parser.add_argument("--offload-test", action="store_true",
                        help="preflight only: ssh, Docker, remote folder, cores, "
                             "RAM, free space, image (with --host, --remote-dir)")
    parser.add_argument("--offload-upload-image", action="store_true",
                        help="upload the runner image tar to <remote-dir>/images "
                             "(resumable, sha256 checked) without loading it")
    parser.add_argument("--offload-agent", action="store_true",
                        help="serve the Run tab's SSH offload requests (run with "
                             "the system python3 outside the FreeCAD snap)")
    parser.add_argument("--offload-token", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--offload-prefix", default=None, metavar="NAME-",
                        help="container name prefix (default optifem-, or "
                             "OPTIFEM_OFFLOAD_PREFIX)")
    parser.add_argument("--offload-image", default=None, metavar="TAG",
                        help="runner image tag (default optifem-runner:%s, or "
                             "OPTIFEM_OFFLOAD_IMAGE)" % _runner_version())
    parser.add_argument("--offload-toolchain-dir", default=None, metavar="ABS",
                        help="remote toolchain folder to mount read-only instead of "
                             "<remote-dir>/toolchain/<id> (never set up "
                             "automatically)")
    parser.add_argument("--offload-toolchain-tar", default=None, metavar="TAR",
                        help="toolchain tar to upload when the remote lacks the "
                             "toolchain (default: OPTIFEM_RUNNER_DIR, then "
                             "<app data>/OptiFEM/offload, then dist/offload)")
    parser.add_argument("--offload-install-artifacts", default=None, metavar="DIR",
                        help="copy the verified image and toolchain tars from DIR "
                             "into <app data>/OptiFEM/offload (where the CLI and the "
                             "offload agent find them)")
    parser.add_argument("--offload-image-tar", default=None, metavar="TAR",
                        help="runner image tar to upload when the remote lacks "
                             "the image (default: OPTIFEM_RUNNER_DIR, then "
                             "<app data>/OptiFEM/offload, then dist/offload)")
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(argv)
    if args.offload_export or args.import_results:
        return _offload_main(parser, args, argv)
    if args.offload == "slurm":
        return _offload_slurm_main(parser, args, argv)
    if (args.offload or args.offload_attach or args.offload_resume or args.offload_stop
            or args.offload_status or args.offload_test or args.offload_upload_image
            or args.offload_agent or args.offload_install_artifacts):
        return _offload_ssh_main(parser, args, argv)
    _resolve_auto_args(args)
    converge_targets_list = tuple(item.strip() for item in
                                  str(args.converge_targets or "").split(",")
                                  if item.strip())
    if args.converge:
        unknown = [item for item in converge_targets_list
                   if item not in CONVERGE_TARGETS]
        if unknown or "optimum" not in converge_targets_list:
            parser.error("--converge-targets takes optimum[,baseline] (got %s)"
                         % args.converge_targets)
        if args.converge_levels < 3:
            parser.error("--converge-levels must be at least 3")
        if not (1.0 < args.converge_ratio <= 3.0):
            parser.error("--converge-ratio must be in (1, 3]")
        if args.allow_memory_overcommit:
            parser.error("--converge never bypasses the memory guard; drop "
                         "--allow-memory-overcommit")
    for name in ("study", "workdir"):
        value = getattr(args, name)
        if value is not None and not str(value).strip():
            parser.error("--%s must not be empty" % name)
    if args.mesh_size is not None and not (0 < args.mesh_size <= 1000):
        parser.error("--mesh-size must be a positive size in mm")
    mesh_settings.clear_override()
    if args.mesh_size is not None or args.mesh_order is not None:
        if not args.study:
            parser.error("--mesh-size/--mesh-order need --study")
        base = mesh_settings.effective_mesh(_study_load(args.study),
                                            use_override=False)
        override = dict(base)
        if args.mesh_size is not None:
            override["size"] = float(args.mesh_size)
        if args.mesh_order is not None:
            override["order"] = int(args.mesh_order)
        mesh_settings.set_override(override)
        print("mesh: override %s for this run (study.json unchanged)"
              % mesh_settings.text(override), file=sys.stderr)
    if args.mesh_advice:
        if not args.study:
            parser.error("--mesh-advice needs --study")
        payload = mesh_advice(args.study, args.workdir, samples=args.samples,
                              workers=args.workers)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            for line in _advice_lines(payload):
                print(line)
        return 0

    if args.converge and args.converge_seed:
        if not (args.study and args.workdir):
            parser.error("--converge-seed needs --study and --workdir")
        Path(args.workdir).mkdir(parents=True, exist_ok=True)
        apply_converge_seed(args.converge_seed, args.workdir, args.study)
    if args.plan_only and args.converge:
        if not (args.study and args.workdir):
            parser.error("--converge --plan-only needs --study and --workdir")
        try:
            payload = converge_plan(args.study, args.workdir,
                                    levels=args.converge_levels,
                                    ratio=args.converge_ratio,
                                    targets=converge_targets_list,
                                    workers=args.workers or 1)
        except SystemExit as exc:
            print("run_study: %s" % exc, file=sys.stderr)
            return 2
        from OptiFEM.core import mesh_advisor as _advisor
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            for line in _advisor.convergence_plan_lines(payload):
                print(line)
        return 2 if payload.get("refuse") else 0

    if args.plan_only:
        if not (args.optimize and args.study):
            parser.error("--plan-only needs --optimize and --study")
        payload = optimize_reuse_plan(
            args.study, args.workdir, samples=args.optimize_samples,
            seed=args.optimize_seed, resume=args.resume)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    if args.rescore:
        if not args.study or not args.workdir:
            parser.error("--rescore needs --study and --workdir")
        return rescore_study(args.study, args.workdir)

    if not (args.report or args.export or args.status or args.stop
            or args.mesh_advice):
        # T-227: --threads-per-worker against the cores, before anything runs.
        stage_workers = args.optimize_workers if args.optimize else args.workers
        error, warning = threads_check(args.threads_per_worker, stage_workers)
        if error:
            parser.error(error)
        if warning:
            print("run_study: WARNING %s" % warning, file=sys.stderr, flush=True)
        _THREADS.clear()
        _THREADS.update(_threads_metadata(args.threads_per_worker,
                                          stage_workers or 1))
        _THREADS["workers_source"] = ("requested" if stage_workers is not None
                                      else "formula (see summary.json)")
    if not (args.report or args.export or args.status or args.stop):
        # Announce the resolved FreeCAD launcher once, before any run starts.
        try:
            from OptiFEM.core import runner as _core_runner
            print("freecad: %s" % _core_runner.cli_path(), file=sys.stderr)
        except Exception as exc:
            print("run_study: freecad CLI unresolved: %s" % exc, file=sys.stderr)
            return 3

    if args.report:
        export_dir = args.export_dir or (Path(args.workdir) / "export" if args.workdir else None)
        if not export_dir:
            parser.error("--report needs --export-dir or --workdir")
        from OptiFEM.core import report
        pdflatex = report.resolve_pdflatex(args.report_pdflatex)
        report_dir = args.report_dir or (Path(export_dir) / "report")
        if args.paraview_bin and args.paraview != "off":
            from OptiFEM.core import paraview as paraview_mod
            try:
                paraview_mod.validate_binary(args.paraview_bin)
            except ValueError as exc:
                parser.error(str(exc))
        from OptiFEM.core import report_job
        report_root = Path(args.workdir) if args.workdir else None
        if report_root is not None:
            _clear_exit(report_root)
        if report_root is not None and not args.allow_stale_mesh and args.study:
            stale = report_job.mesh_stale(args.study, report_root)
            if stale.get("stale"):
                # T-225: refused before anything starts: explicit record, and
                # the stop flag of a stopped stage is left alone.
                message = ("report refused: %s (re-run optimize, or pass "
                           "--allow-stale-mesh to report the old results)"
                           % stale.get("message"))
                _record_exit(report_root, message, state="refused",
                             stage="report", code="X002", exit_code=2)
                print("run_study: %s" % message, file=sys.stderr)
                return 2
        if report_root is not None:
            _record_stage(report_root, "report", argv, resume=args.resume)
            _clear_stop_flag(report_root)
        try:
            result = report_job.run_report(
                args.study, args.workdir, export_dir=export_dir,
                report_dir=report_dir, backend=args.report_backend,
                paraview=args.paraview, paraview_bin=args.paraview_bin,
                pdflatex=pdflatex, allow_stale_mesh=args.allow_stale_mesh)
        except report_job.JobError as exc:
            if not str(exc).startswith("report refused:"):
                _record_exit(report_root, "report failed: %s" % exc,
                             stage="report", exit_code=1)
                raise
            _record_exit(report_root, str(exc), state="refused", stage="report",
                         exit_code=2)
            print("run_study: %s" % exc, file=sys.stderr)
            return 2
        except RuntimeError as exc:
            message = str(exc)
            if args.report_backend == "qt" and not message.startswith("qt backend unavailable"):
                message = "qt backend unavailable: %s" % message
            print("run_study: report failed (%s): %s" % (args.report_backend, message),
                  file=sys.stderr)
            _record_exit(report_root, "report failed (%s): %s"
                         % (args.report_backend, message), stage="report",
                         exit_code=2)
            return 2
        if not result or not result.get("path"):
            _record_exit(report_root, "report failed: no report was written",
                         stage="report", exit_code=1)
            return 1
        for warning in result.get("warnings") or []:
            print("report: warning: %s" % warning, file=sys.stderr)
        if result.get("latex_reason"):
            print("report: pdflatex fallback: %s"
                  % " | ".join(str(result["latex_reason"]).splitlines()[-3:]),
                  file=sys.stderr)
        print("report: %s (backend %s, %d figures)"
              % (result["path"], result["backend"], result["figure_count"]))
        return 0
    if args.export:
        if not args.study or not args.workdir:
            parser.error("--export needs --study and --workdir")
        export_root = Path(args.workdir)
        return _run_stage("export", export_root, argv, args.resume, None,
                          lambda: export_study(args.study, args.workdir,
                                               args.export_dir))
    if args.converge:
        if not args.study or not args.workdir:
            parser.error("--converge needs --study and --workdir")
        converge_root = Path(args.workdir)
        timeout = runner.effective_timeout(_study_or_none(args.study), args.timeout)
        return _run_stage("convergence", converge_root, argv, args.resume, timeout,
                          lambda: converge_study(
                              args.study, args.workdir, levels=args.converge_levels,
                              ratio=args.converge_ratio,
                              targets=converge_targets_list,
                              workers=args.workers or 1,
                              threads_per_worker=args.threads_per_worker,
                              timeout=args.timeout, resume=args.resume))
    doe_indices = None
    if args.doe_index is not None:
        if not args.optimize:
            parser.error("--doe-index needs --optimize")
        try:
            doe_indices = [int(item) for item in str(args.doe_index).split(",")
                           if item.strip()]
        except ValueError:
            parser.error("--doe-index takes 0-based row numbers (got %s)"
                         % args.doe_index)
        if not doe_indices or min(doe_indices) < 0:
            parser.error("--doe-index takes 0-based row numbers (got %s)"
                         % args.doe_index)
    if args.optimize:
        if not args.study:
            parser.error("--optimize needs --study")
        if args.allow_memory_overcommit:
            print("run_study: WARNING --allow-memory-overcommit: the memory guard "
                  "will not reduce workers or refuse; the machine may swap or hang",
                  file=sys.stderr)
        opt_root = Path(args.workdir) if args.workdir else None
        timeout = runner.effective_timeout(_study_or_none(args.study), args.timeout)
        return _run_stage("optimize", opt_root, argv, args.resume, timeout,
                          lambda: optimize_study(
                              args.study, args.workdir, args.optimize_seed,
                              args.optimize_samples, args.optimize_workers,
                              selection=args.selection,
                              allow_memory_overcommit=args.allow_memory_overcommit,
                              timeout=args.timeout, resume=args.resume,
                              threads_per_worker=args.threads_per_worker,
                              doe_indices=doe_indices))
    if args.status or args.stop:
        if not args.workdir:
            parser.error("--status/--stop need --workdir")
        workdir = Path(args.workdir).resolve()
        if args.stop:
            outcome = _stop(workdir)
            print("stopped campaign; killed pids %s; remaining %s; stop flag %s"
                  % (outcome["killed"], outcome["remaining"] or "none",
                     outcome["stop_flag"]))
            if args.json:
                print(json.dumps(outcome, sort_keys=True))
            return 0 if not outcome["remaining"] else 1
        try:
            payload = _status_payload(workdir)
        except Exception as exc:
            payload = {"state": "error", "error": "%s: %s" % (type(exc).__name__, exc),
                       "workdir": str(workdir)}
        if args.json_out:
            target = Path(args.json_out)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload, indent=2, sort_keys=True) + chr(10),
                              encoding="utf-8")
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif (payload.get("state") != "error" and not payload.get("total")
              and not payload.get("progress") and payload.get("stores")):
            print("%s: no live progress for the current stage (none recorded); "
                  "per-store counts:" % payload.get("state"))
            for entry in payload["stores"]:
                counts = entry["counts"]
                print("store %s: %d done, %d failed, %d pending of %d rows%s"
                      % (entry["store"], counts["done"], counts["failed"],
                         counts["pending"] + counts["running"], counts["total"],
                         "" if entry.get("progress") else " (no progress file; "
                         "may hold rows of several runs)"))
        elif payload.get("state") == "error":
            print("error: %s" % payload["error"])
        else:
            for key in ("done", "total", "failed", "running", "pending",
                        "elapsed_s", "disk_free"):
                payload.setdefault(key, 0)
            payload.setdefault("eta_s", None)
            print("%(state)s %(done)d/%(total)d done, %(failed)d failed, %(running)d running,"
                  " %(pending)d pending, elapsed %(elapsed_s).0fs, eta %(eta_s)s, disk %(disk_free)d"
                  % payload)
            progress = payload.get("progress") or {}
            if progress:
                eta = progress.get("eta_s")
                print("progress: %s %s/%s (workers %s, reused %s), overall %.0f%%, "
                      "eta %s [%s..%s] (%s)%s"
                      % (progress.get("phase"), progress.get("done"),
                         progress.get("total"), progress.get("workers"),
                         progress.get("reused"),
                         100.0 * float(progress.get("overall") or 0.0),
                         "%.0fs" % eta if eta is not None else "n/a",
                         progress.get("eta_low_s"), progress.get("eta_high_s"),
                         progress.get("eta_basis") or progress.get("eta_reason"),
                         "" if progress.get("mesh") is None
                         else ", mesh %s" % progress["mesh"]))
                if progress.get("reuse_text"):
                    # T-233: what was reused and what was ignored, and why.
                    print("reuse: %s" % progress["reuse_text"])
            if (payload.get("mesh_orders") or {}).get("text"):
                # T-230: the order the samples actually ran.
                print("mesh order: %s" % payload["mesh_orders"]["text"])
            for entry in payload.get("stores") or []:
                counts = entry["counts"]
                print("store %s: %d done, %d failed, %d pending of %d rows%s"
                      % (entry["store"], counts["done"], counts["failed"],
                         counts["pending"] + counts["running"], counts["total"],
                         (" (this run %d, other runs %d)"
                          % (entry.get("this_run_total", 0), entry.get("other_rows", 0)))
                         if entry.get("progress") else " (no progress file)"))
        return 0
    if args.detach:
        if not args.study:
            parser.error("--detach needs --study")
        return _detach(args)

    workdir = Path(args.workdir or (Path(args.study).parent / "s4-run")).resolve()
    try:
        lock = _acquire_lock(workdir, workdir / "study.db", resume=args.resume,
                             force=args.force,
                             adopt=os.environ.get("OPTIFEM_LOCK_TOKEN"))
    except SystemExit as exc:
        # T-225: a lock refusal is an explicit 'refused' record.
        _record_exit(workdir, "cannot start: %s" % exc, state="refused",
                     stage="campaign", code="X004", exit_code=2)
        raise
    _clear_exit(workdir)
    timeout = runner.effective_timeout(_study_or_none(args.study), args.timeout)
    _record_stage(workdir, "campaign", argv, timeout=timeout, resume=args.resume)
    if args.allow_memory_overcommit:
        print("run_study: WARNING --allow-memory-overcommit: the memory guard will "
              "not reduce workers or refuse; the machine may swap or hang",
              file=sys.stderr)

    def refuse(problem, state="refused"):
        _record_exit(workdir, "cannot start: %s" % problem, state=state,
                     stage="campaign", exit_code=2)
        _release_lock(workdir, lock["token"])
        print("run_study: cannot start: %s" % problem, file=sys.stderr)
        return 2

    # T-205: any exit before run_batch returns (exception, SystemExit) must
    # release the lock and leave a failed record, never a stale lock.
    try:
        command = None
        stub = False
        if args.stub_script:
            command = python_child(args.stub_script)
            stub = True
        for check in (_sampled_parameter_check, _binding_check,
                      _parameter_id_check, _material_check):
            problem = check(args.study)
            if problem:
                return refuse(problem)
        try:
            _warn_if_under_constrained(args.study)
            summary = runner.run_batch(
                args.study, samples=args.samples, workers=args.workers,
                seed=args.seed, resume=args.resume, store_path=args.store,
                workdir=args.workdir, timeout=timeout[0],
                timeout_s_source=timeout[1], clear_stop=True,
                progress_token=_STAGE.get("token"),
                command=command, stub=stub, keep_bulk=args.keep_bulk,
                disk_mode=args.disk_mode,
                per_run_bytes=(int(args.per_run_mib * 1048576)
                               if args.per_run_mib else None),
                retries=args.retries, retry_backoff=args.retry_backoff,
                allow_memory_overcommit=args.allow_memory_overcommit,
                threads_per_worker=("auto" if _AUTO["threads"]
                                    else args.threads_per_worker))
        except Exception as exc:
            # Memory guard and disk check are refusals; anything else failed.
            refused = isinstance(exc, (runner.RunnerMemoryError,
                                       runner.RunnerDiskError, ValueError))
            return refuse(exc, state="refused" if refused else "failed")
    except BaseException as exc:
        _record_exit(workdir, "%s: %s" % (type(exc).__name__, exc),
                     stage="campaign")
        _release_lock(workdir, lock["token"])
        raise
    _release_lock(workdir, lock["token"])
    _record_run_mesh(summary, args.study)
    if summary.get("stopped"):
        print("run_study: stopped by user; %d done, %d pending (resumable)"
              % (summary.get("completed", 0), summary.get("pending", 0)),
              file=sys.stderr)
        _record_exit(workdir, "stopped by user; %d done, %d pending (resumable)"
                     % (summary.get("completed", 0), summary.get("pending", 0)),
                     state="stopped", stage="campaign", exit_code=0)
        return 0
    if (summary.get("memory_probe") or {}).get("stopped"):
        text = ("memory probe: the first sample's measured peak shows that no "
                "further run fits; %d row(s) pending (resumable): %s"
                % (summary.get("pending", 0),
                   ((summary["memory_probe"].get("events") or [""])[-1])))
        print("run_study: %s" % text, file=sys.stderr)
        _record_exit(workdir, text, stage="campaign", code="R001", exit_code=3)
        return 3
    if (summary.get("watchdog") or {}).get("memory_stopped"):
        print("run_study: memory watchdog stopped launching: MemAvailable stayed "
              "below the reserve; %d row(s) pending (resumable)"
              % summary.get("pending", 0), file=sys.stderr)
        _record_exit(workdir, "memory watchdog stopped launching: MemAvailable "
                     "stayed below the reserve; %d row(s) pending (resumable)"
                     % summary.get("pending", 0), stage="campaign", code="R001",
                     exit_code=3)
        return 3
    if summary.get("pending", 0):
        print("run_study: %d row(s) left non-terminal; refusing to report success"
              % summary["pending"], file=sys.stderr)
        _record_exit(workdir, "%d row(s) left non-terminal" % summary["pending"],
                     stage="campaign", exit_code=3)
        return 3
    if args.json:
        summary["workdir"] = str(workdir)
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print("workdir=%s" % workdir)
        print("completed=%(completed)d failed=%(failed)d skipped=%(skipped)d "
              "pending=%(pending)d workers=%(workers)d wall=%(wall_time).1fs" % summary)
        _print_failure_summary(summary, args.study)
        print("source_unchanged=%s peak_rss=%.1f MB"
              % (summary["source_unchanged"], summary["peak_rss_bytes"] / 1048576.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
