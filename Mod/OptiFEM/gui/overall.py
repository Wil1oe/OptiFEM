"""Overall progress of one Run-tab action (T-252, F-09).

One bar over the whole run: the stages actually planned (pilot, the
optimize phases DOE / infill / verify, convergence when chosen, export,
report; an SSH offload adds 'upload/setup' before the remote stages and
'fetch/import' after them). Every segment is weighted by its estimated time
from the existing plan data (the pilot wall time or the mesh advisor's
per-run estimate, the optimize phase plan of run_study, the convergence
plan); without a time basis the weights fall back to sample counts.

T-253: the sample-less stages (export, report, offload setup/fetch) take
measured times from core.stage_times (median of this study's last 5, else of
this machine's last 10, else the fixed T-252 defaults below), passed in as
build_plan(stage_s=...); the plan records each stage's source.

The plan is fixed when the action starts and saved with the run (run_ui.json
and the stop record), so the bar continues across Stop/Resume and a reopen.
Pure Python: no Qt, no FreeCAD.
"""

import time

PLAN_VERSION = 1
# Fixed time weights (s) of the stages without samples (time basis only);
# T-253: only the last fallback after measured times (core.stage_times).
SETUP_S = 180.0
FETCH_S = 60.0
EXPORT_S = 60.0
REPORT_S = 180.0
# A sample-less stage never shows more than this fraction while it runs.
BUSY_CAP = 0.95
REMOTE_STAGES = ("pilot", "campaign", "optimize", "convergence")
STAGE_LABELS = {"setup": "upload/setup", "pilot": "pilot", "campaign": "campaign",
                "optimize": "optimize", "convergence": "convergence",
                "fetch": "fetch/import", "export": "export", "report": "report"}
PHASE_LABELS = {"doe": "DOE", "infill": "infill", "verify": "verify",
                "convergence": "level", "campaign": "samples"}
DOT = " · "


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def plan_stages(stages, offload=False):
    """The planned stage list: offload wraps the remote stages in
    'setup' (before) and 'fetch' (after)."""
    stages = [str(stage) for stage in stages or () if stage]
    if not offload:
        return stages
    remote = [stage for stage in stages if stage in REMOTE_STAGES]
    if not remote:
        return stages
    first = stages.index(remote[0])
    last = stages.index(remote[-1])
    return stages[:first] + ["setup"] + stages[first:last + 1] + ["fetch"] \
        + stages[last + 1:]


def optimize_phases(phases, samples, workers):
    """Optimize segments from the run_study phase plan
    ([{id, phase, total, workers, scale}]); infill rounds merge into one
    'infill' segment. Without a plan: DOE (samples) + verify (1)."""
    rows = []
    for row in phases or ():
        phase = str(row.get("phase") or row.get("id") or "")
        if phase.startswith("infill"):
            phase = "infill"
        total = _int(row.get("total"))
        if total <= 0 or not phase:
            continue
        lane = max(1, min(_int(row.get("workers"), 1) or 1, total))
        scale = float(row.get("scale") or 1.0)
        for item in rows:
            if item["phase"] == phase:
                item["total"] += total
                item["lanes"] += total * scale / lane
                break
        else:
            rows.append({"phase": phase, "total": total, "lanes": total * scale / lane})
    if not rows:
        samples = max(1, _int(samples, 1))
        lane = max(1, min(_int(workers, 1) or 1, samples))
        rows = [{"phase": "doe", "total": samples, "lanes": samples / float(lane)},
                {"phase": "verify", "total": 1, "lanes": 1.0}]
    return rows


FIXED_S = {"setup": SETUP_S, "fetch": FETCH_S, "export": EXPORT_S, "report": REPORT_S}


def fixed_weights(stage_s=None):
    """({stage: seconds}, {stage: source}) of the sample-less stages:
    stage_s entries ({stage: seconds} or {stage: {seconds, source}}) win,
    the T-252 fixed values fill the rest."""
    seconds = dict(FIXED_S)
    sources = {stage: "default" for stage in FIXED_S}
    for stage, value in (stage_s or {}).items():
        if stage not in FIXED_S:
            continue
        source = "measured"
        if isinstance(value, dict):
            source = value.get("source") or source
            value = value.get("seconds")
        value = _float(value)
        if value:
            seconds[stage] = value
            sources[stage] = source
    return seconds, sources


def build_plan(stages, samples=24, workers=1, per_sample_s=None, phases=None,
               convergence_s=None, convergence_runs=None, offload=False,
               source=None, stage_s=None):
    """The overall plan: {version, basis, stages, segments, total_s, source}.

    basis 'time' when a per-sample time (or the convergence plan's total)
    is known, else 'count' (weights are sample counts). stage_s (T-253):
    measured seconds of export/report/setup/fetch (see fixed_weights)."""
    per = _float(per_sample_s)
    fixed, fixed_sources = fixed_weights(stage_s)
    basis = "time" if per else "count"
    workers = max(1, _int(workers, 1) or 1)
    samples = max(1, _int(samples, 1) or 1)
    segments = []

    def add(stage, key, weight, count=None):
        segments.append({"id": "%s:%s" % (stage, key), "stage": stage,
                         "phase": key, "weight": round(max(float(weight), 1e-6), 3),
                         "count": count})

    for stage in plan_stages(stages, offload):
        if stage in fixed:
            add(stage, stage, fixed[stage] if per else 1)
        elif stage == "pilot":
            add(stage, "pilot", per if per else 1, 1)
        elif stage == "campaign":
            lane = max(1, min(workers, samples))
            add(stage, "campaign", (samples * per / lane) if per else samples, samples)
        elif stage == "optimize":
            for row in optimize_phases(phases, samples, workers):
                add(stage, row["phase"], (row["lanes"] * per) if per else row["total"],
                    row["total"])
        elif stage == "convergence":
            runs = max(1, _int(convergence_runs, 2) or 2)
            seconds = _float(convergence_s)
            if seconds and per is None:
                basis = "time"
            weight = seconds or ((runs * per) if per else runs)
            add(stage, "convergence", weight, runs)
        else:
            add(stage, stage, per if per else 1)
    if basis == "time" and per is None:
        # Only the convergence total is timed: the others stay counts, so the
        # plan is not a time basis for the ETA.
        basis = "count" if len({row["stage"] for row in segments}) > 1 else "time"
    order = []
    for row in segments:
        if row["stage"] not in order:
            order.append(row["stage"])
    return {"version": PLAN_VERSION, "basis": basis, "stages": order,
            "segments": segments,
            "total_s": round(sum(row["weight"] for row in segments), 1)
            if basis == "time" else None,
            "per_sample_s": round(per, 3) if per else None,
            "source": source, "offload": bool(offload),
            "stage_sources": {stage: fixed_sources[stage] for stage in order
                              if stage in fixed_sources},
            "stage_s": {stage: round(fixed[stage], 2) for stage in order
                        if stage in fixed},
            "created_epoch": round(time.time(), 1)}


def valid_plan(plan):
    return (isinstance(plan, dict) and plan.get("version") == PLAN_VERSION
            and isinstance(plan.get("segments"), list) and plan.get("segments")
            and isinstance(plan.get("stages"), list))


def _finished(row):
    if row.get("finished") is not None:
        return _int(row.get("finished"))
    return _int(row.get("done")) + _int(row.get("failed")) + _int(row.get("skipped"))


def phase_counts(payload):
    """{phase: {finished, total, state}} of a --status payload's progress:
    optimize/convergence phase rows (infill rounds merged), else the stage's
    own counts under its phase name."""
    progress = (payload or {}).get("progress") or {}
    counts = {}
    rows = progress.get("phases") or []
    for row in rows:
        phase = str(row.get("phase") or row.get("id") or "")
        if phase.startswith("infill"):
            phase = "infill"
        item = counts.setdefault(phase, {"finished": 0, "total": 0, "state": "planned"})
        item["finished"] += _finished(row)
        item["total"] += _int(row.get("total"))
        state = row.get("state") or "planned"
        if state != "planned":
            item["state"] = "running" if state == "running" or item["state"] == "running" \
                else state
    if not rows and progress:
        phase = str(progress.get("phase") or "")
        if phase.startswith("infill"):
            phase = "infill"
        total = _int(progress.get("total"))
        if total:
            counts[phase or "campaign"] = {
                "finished": _finished(progress), "total": total,
                "state": "running" if progress.get("state") != "finished" else "finished"}
    return counts


def _stage_fractions(plan, stage, payload, stage_elapsed=None):
    """{segment id: 0..1} for the segments of the running stage."""
    rows = [row for row in plan["segments"] if row["stage"] == stage]
    counts = phase_counts(payload)
    fractions = {}
    if stage in ("pilot", "campaign"):
        merged = {"finished": 0, "total": 0}
        for item in counts.values():
            merged["finished"] += item["finished"]
            merged["total"] += item["total"]
        for row in rows:
            fractions[row["id"]] = (min(1.0, merged["finished"] / float(merged["total"]))
                                    if merged["total"] else 0.0)
        return fractions
    if stage in ("optimize", "convergence"):
        items = []
        for row in rows:
            item = counts.get(row["phase"])
            if stage == "convergence" and item is None and counts:
                item = {"finished": sum(value["finished"] for value in counts.values()),
                        "total": sum(value["total"] for value in counts.values()),
                        "state": "running"}
            items.append(item)
        started = [bool(item and (item["state"] != "planned" or item["finished"]))
                   for item in items]
        for index, row in enumerate(rows):
            item = items[index]
            fraction = (min(1.0, item["finished"] / float(item["total"]))
                        if item and item["total"] else 0.0)
            if any(started[index + 1:]):
                # A later phase already started: this one is over (e.g. an
                # infill round that ended early, or none with direct).
                fraction = 1.0
            fractions[row["id"]] = fraction
        return fractions
    # export, report, setup, fetch: no counts; time basis moves by elapsed.
    for row in rows:
        fraction = 0.0
        if plan.get("basis") == "time" and stage_elapsed:
            fraction = min(BUSY_CAP, float(stage_elapsed) / max(1.0, row["weight"]))
        fractions[row["id"]] = fraction
    return fractions


def stage_detail(stage, payload):
    """'DOE 12/24' (optimize), '3/24' (pilot/campaign), '' otherwise."""
    counts = phase_counts(payload)
    if not counts:
        return ""
    if stage in ("optimize", "convergence"):
        current = None
        for phase, item in reversed(list(counts.items())):
            # the latest phase that runs (a later phase closes earlier ones)
            if item["state"] == "running":
                current = (phase, item)
                break
        if current is None:
            started = [(phase, item) for phase, item in counts.items()
                       if item["state"] != "planned"]
            current = started[-1] if started else None
        if current is None:
            return ""
        phase, item = current
        return "%s %d/%d" % (PHASE_LABELS.get(phase, phase), item["finished"],
                             item["total"])
    if stage in ("pilot", "campaign"):
        finished = sum(item["finished"] for item in counts.values())
        total = sum(item["total"] for item in counts.values())
        return "%d/%d" % (finished, total) if total else ""
    return ""


def position(plan, stage, payload=None, stage_elapsed=None, finished=False):
    """Where the run is: {fraction, stage, index, count, detail,
    current_left_s, later_s}. Stages before `stage` count as done, later
    ones as not started; finished=True means the whole plan is done."""
    stages = list(plan.get("stages") or [])
    total = sum(row["weight"] for row in plan["segments"]) or 1.0
    if finished:
        return {"fraction": 1.0, "stage": stages[-1] if stages else None,
                "index": len(stages), "count": len(stages), "detail": "",
                "current_left_s": 0.0, "later_s": 0.0}
    index = stages.index(stage) if stage in stages else None
    if index is None:
        return {"fraction": None, "stage": stage, "index": None, "count": len(stages),
                "detail": "", "current_left_s": None, "later_s": None}
    fractions = _stage_fractions(plan, stage, payload, stage_elapsed)
    done = 0.0
    current_left = 0.0
    later = 0.0
    for row in plan["segments"]:
        position_of = stages.index(row["stage"])
        if position_of < index:
            done += row["weight"]
        elif position_of == index:
            fraction = fractions.get(row["id"], 0.0)
            done += row["weight"] * fraction
            current_left += row["weight"] * (1.0 - fraction)
        else:
            later += row["weight"]
    return {"fraction": max(0.0, min(1.0, done / total)), "stage": stage,
            "index": index + 1, "count": len(stages),
            "detail": stage_detail(stage, payload),
            "current_left_s": current_left, "later_s": later}


def eta_seconds(plan, pos, payload=None, elapsed=None):
    """Time left for the whole plan, or None.

    Time basis: the live stage ETA from --status (it already covers the
    stage's later phases) or the stage's remaining weight, plus the planned
    time of the later stages. Count basis: extrapolated from the elapsed
    time once 2 % is done."""
    if not pos or pos.get("fraction") is None:
        return None
    if pos["fraction"] >= 1.0:
        return 0.0
    if plan.get("basis") == "time":
        live = ((payload or {}).get("progress") or {}).get("eta_s")
        if live is None:
            live = (payload or {}).get("eta_s")
        current = float(live) if live is not None else pos["current_left_s"]
        return max(0.0, current + pos["later_s"])
    fraction = pos["fraction"]
    if elapsed and elapsed >= 20 and fraction >= 0.02:
        return max(0.0, float(elapsed) * (1.0 - fraction) / fraction)
    return None


def hms(seconds):
    """H:MM:SS (the Run tab's format)."""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return "0:00:00"
    total = max(0, total)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return "%d:%02d:%02d" % (hours, minutes, secs)


def percent(fraction):
    return int(max(0.0, min(1.0, float(fraction or 0.0))) * 100)


def stage_text(pos):
    label = STAGE_LABELS.get(pos.get("stage"), str(pos.get("stage") or "run"))
    text = "stage %d of %d: %s" % (pos.get("index") or 0, pos.get("count") or 0, label)
    if pos.get("detail"):
        text += " (%s)" % pos["detail"]
    return text


def overall_text(pos, eta=None, state="running"):
    """'Overall 47 % · stage 3 of 5: optimize (DOE 12/24) · ETA 0:18:40'.

    state 'finished' / 'stopped' / 'failed' / 'paused' end the line with what
    happened instead of an ETA."""
    head = "Overall %d %%" % percent(pos.get("fraction"))
    if state == "finished":
        return "%s%sfinished%sall %d stages" % (head, DOT, DOT, pos.get("count") or 0)
    if state in ("stopped", "failed", "paused", "refused"):
        tail = {"stopped": "stopped at", "failed": "failed at", "paused": "paused at",
                "refused": "refused at"}[state]
        line = "%s%s%s %s" % (head, DOT, tail, stage_text(pos))
        if state in ("stopped", "paused"):
            line += "%sResume continues" % DOT
        return line
    eta_text = "ETA %s" % hms(eta) if eta is not None else "ETA n/a"
    return "%s%s%s%s%s" % (head, DOT, stage_text(pos), DOT, eta_text)


def stage_of_record(record):
    """The overall stage named by an offload record: 'setup' before the
    first remote stage reports, the remote stage while it runs, 'fetch'
    once the remote job ended (fetching / importing)."""
    record = record or {}
    state = record.get("state")
    remote = (record.get("progress") or {}).get("stage")
    remote = {"converge": "convergence"}.get(remote, remote)
    if state in ("fetched", "imported"):
        return "fetch"
    if remote in REMOTE_STAGES:
        return remote
    return "setup"


__all__ = ["PLAN_VERSION", "SETUP_S", "FETCH_S", "EXPORT_S", "REPORT_S", "FIXED_S",
           "fixed_weights",
           "plan_stages", "optimize_phases", "build_plan", "valid_plan",
           "phase_counts", "stage_detail", "position", "eta_seconds", "hms",
           "percent", "overall_text", "stage_of_record", "stage_text"]
