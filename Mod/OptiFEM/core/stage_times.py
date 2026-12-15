"""Measured wall times of the sample-less stages (T-253, F-09 follow-up).

The overall bar (gui/overall.py) weights export, report and the SSH offload
'upload/setup' and 'fetch/import' stages by time. T-252 used fixed guesses
(export 60 s, report 180 s, setup 180 s, fetch 60 s), which dominated small
runs. Every finished stage now records its actual wall time here, and the
plan takes, per stage:

1. the median of this study's last 5 measured times, else
2. the median of this machine's last 10 measured times of any study, else
3. T-252's fixed default.

File: <OptiFEM app data>/OptiFEM/config/stage_times.json (machine-wide;
OPTIFEM_STAGE_TIMES_FILE overrides it; tests point OPTIFEM_APPDATA at a temp
folder). It never touches settings.json. Pure Python: no Qt, no FreeCAD.
"""

import json
import os
import socket
import time
from pathlib import Path

SCHEMA = 1
STAGES = ("setup", "fetch", "export", "report")
DEFAULTS = {"setup": 180.0, "fetch": 60.0, "export": 60.0, "report": 180.0}
STUDY_LAST = 5
MACHINE_LAST = 10
KEEP = 400            # records kept in the file (newest)
MAX_SECONDS = 7 * 24 * 3600.0


def store_path(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("OPTIFEM_STAGE_TIMES_FILE"):
        return Path(os.path.expanduser(environ["OPTIFEM_STAGE_TIMES_FILE"]))
    from OptiFEM.core import paraview
    return paraview.appdata_dir() / "OptiFEM" / "config" / "stage_times.json"


def study_key(study):
    """The study's identity: its resolved study.json path ('' if unknown)."""
    if not study:
        return ""
    try:
        return str(Path(str(study)).expanduser().resolve())
    except (OSError, RuntimeError):
        return str(study)


def host_name():
    try:
        return socket.gethostname() or ""
    except OSError:
        return ""


def _seconds(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0 or value > MAX_SECONDS:
        return None
    return value


def load(path=None):
    """All records (oldest first); a missing or broken file is empty."""
    try:
        data = json.loads(Path(path or store_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("records") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)
            and row.get("stage") in STAGES and _seconds(row.get("seconds"))]


def record(stage, seconds, study=None, run_dir=None, token=None, path=None,
           host=None, now=None):
    """Append one measured stage time; returns the record or None when the
    value is not a usable measurement. Writes atomically."""
    seconds = _seconds(seconds)
    if stage not in STAGES or seconds is None:
        return None
    now = time.time() if now is None else float(now)
    row = {"stage": stage, "seconds": round(seconds, 2), "study": study_key(study),
           "host": host if host is not None else host_name(),
           "run_dir": str(run_dir) if run_dir else None, "token": token,
           "epoch": round(now, 1),
           "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
    target = Path(path or store_path())
    rows = (load(target) + [row])[-KEEP:]
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(".%s.%d.tmp" % (target.name, os.getpid()))
    temp.write_text(json.dumps({"schema": SCHEMA, "records": rows}, indent=1) + "\n",
                    encoding="utf-8")
    os.replace(str(temp), str(target))
    return row


def median(values):
    values = sorted(float(value) for value in values)
    if not values:
        return None
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) / 2.0


def estimate(stage, study=None, records=None, host=None):
    """(seconds, source) for one stage by the fallback order above.

    source: 'study median of N', 'machine median of N' or 'default'."""
    rows = [row for row in (records if records is not None else load())
            if row.get("stage") == stage and _seconds(row.get("seconds"))]
    rows.sort(key=lambda row: float(row.get("epoch") or 0.0))
    key = study_key(study)
    if key:
        mine = [row for row in rows if row.get("study") == key][-STUDY_LAST:]
        if mine:
            return (round(median(row["seconds"] for row in mine), 2),
                    "study median of %d" % len(mine))
    machine = host if host is not None else host_name()
    here = [row for row in rows if not machine or not row.get("host")
            or row.get("host") == machine][-MACHINE_LAST:]
    if here:
        return (round(median(row["seconds"] for row in here), 2),
                "machine median of %d" % len(here))
    return DEFAULTS.get(stage), "default"


def estimates(study=None, records=None, host=None, stages=STAGES):
    """{stage: {'seconds': s, 'source': text}} for the sample-less stages."""
    rows = records if records is not None else load()
    out = {}
    for stage in stages:
        seconds, source = estimate(stage, study, rows, host)
        out[stage] = {"seconds": seconds, "source": source}
    return out


def _utc_epoch(text):
    try:
        import calendar
        return float(calendar.timegm(time.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


def offload_times(record):
    """{'setup': s, 'fetch': s} measured from an imported offload.json.

    setup: record created -> container launched (first attempt only; a
    resumed job's setup is not comparable). fetch: remote job finished ->
    results imported. Missing timestamps leave a stage out."""
    record = record or {}
    out = {}
    events = {}
    for item in record.get("events") or []:
        if isinstance(item, dict) and item.get("event") and item.get("utc"):
            events.setdefault(item["event"], item["utc"])
    created = _utc_epoch(record.get("created_utc"))
    launched = _utc_epoch(events.get("launched") or record.get("started_utc"))
    if int(record.get("attempts") or 0) <= 1 and created is not None \
            and launched is not None and "resumed" not in events:
        seconds = _seconds(max(1.0, launched - created))
        if seconds:
            out["setup"] = seconds
    finished = _utc_epoch(record.get("finished_utc"))
    imported = _utc_epoch(events.get("imported")
                          or (record.get("imported") or {}).get("utc"))
    if finished is not None and imported is not None and imported >= finished:
        seconds = _seconds(max(1.0, imported - finished))
        if seconds:
            out["fetch"] = seconds
    return out


__all__ = ["STAGES", "DEFAULTS", "STUDY_LAST", "MACHINE_LAST", "store_path", "study_key",
           "load", "record", "median", "estimate", "estimates", "offload_times"]
