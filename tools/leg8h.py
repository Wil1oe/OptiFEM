#!/usr/bin/env python3
"""Chained 50-variant soak supervisor with a userspace 8 GiB watchdog.

The 8 GiB bound is enforced by leg8h_watchdog.py in userspace, not by the
kernel; RSS overshoot between the 5 s samples is possible.
"""

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import leg8h_watchdog as wd  # noqa: E402

GiB = 1024 ** 3
SLOPE_LIMIT_B_PER_H = 32 * 1024 * 1024  # stated pass threshold: 32 MiB/hour


def iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts or time.time()))


def free_bytes(path):
    return shutil.disk_usage(path).free


def write_json(path, payload):
    temp = path + ".tmp"
    with open(temp, "w") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.replace(temp, path)


def guarded(label, fn, errors, logger):
    """Run fn; on failure record and log it, returning (None, exc) instead of raising."""
    try:
        return fn(), None
    except Exception as exc:
        errors.append({"ts": iso(), "where": label,
                       "error": "%s: %s" % (type(exc).__name__, exc)})
        logger("ERROR %s: %s: %s" % (label, type(exc).__name__, exc))
        return None, exc


def read_pid(path):
    try:
        return int(open(path).read().strip() or 0)
    except Exception:
        return 0


def slope(points):
    if len(points) < 2:
        return None
    n = len(points)
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    mx = sum(xs) / n
    my = sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--study", required=True)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--hours", type=float, default=8.0)
    parser.add_argument("--samples", type=int, default=50)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--keep-bulk", type=int, default=10)
    parser.add_argument("--limit-gib", type=float, default=8.0)
    parser.add_argument("--disk-stop-gib", type=float, default=1.0)
    parser.add_argument("--max-campaigns", type=int, default=0,
                        help="stop after N campaigns (0 = run until the time limit)")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    campaign = os.path.join(root, "campaign")
    records = os.path.join(root, "records")
    os.makedirs(campaign, exist_ok=True)
    os.makedirs(records, exist_ok=True)
    pidfile = os.path.join(campaign, "current_pid")
    breach_path = os.path.join(campaign, "breach.json")
    watchdog_csv = os.path.join(campaign, "watchdog.csv")
    mem_csv = os.path.join(campaign, "mem.csv")
    state_path = os.path.join(root, "state.json")
    log_path = os.path.join(root, "supervisor.log")
    try:
        open(log_path, "a").close()
    except Exception:
        pass

    def log(message):
        try:
            with open(log_path, "a") as handle:
                handle.write("%s %s\n" % (iso(), message))
        except Exception:
            pass

    with open(pidfile, "w") as handle:
        handle.write("0\n")
    with open(mem_csv, "w") as handle:
        handle.write("ts_epoch,ts_iso,campaign,campaign_pid,rss_bytes,parent_rss_bytes,"
                     "worker_rss_bytes,process_count,disk_free_bytes,rows_done,"
                     "campaign_state\n")

    limit_bytes = int(args.limit_gib * GiB)
    disk_stop = int(args.disk_stop_gib * GiB)
    watchdog = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "leg8h_watchdog.py"),
         "--root", root, "--pidfile", pidfile, "--csv", watchdog_csv,
         "--breach", breach_path, "--limit-bytes", str(limit_bytes)],
        start_new_session=True)

    points = []
    state = {
        "task": "T-074", "status": "running", "started_at": iso(),
        "deadline_at": iso(time.time() + args.hours * 3600),
        "hours": args.hours, "workers": args.workers, "samples": args.samples,
        "cap_bytes": limit_bytes, "cap_enforcement": "userspace_watchdog",
        "cap_note": "RSS overshoot between 5 s samples is possible; not a kernel cap",
        "campaigns_completed": 0, "campaigns_started": 0, "variants_completed": 0,
        "failures": 0, "cap_exceeded": False, "watchdog_pid": watchdog.pid,
        "reporting_errors": [],
        "slope_bytes_per_hour": None, "slope_threshold_bytes_per_hour": SLOPE_LIMIT_B_PER_H,
        "determinism": {"hash": None, "start": None, "end": None, "match": None},
    }
    write_json(state_path, state)
    stop = threading.Event()
    last = {"status": {}, "campaign": None, "pid": 0}

    def sample():
        procs = wd.proc_map()
        pid = read_pid(pidfile)
        exclude = {os.getpid(), os.getppid(), watchdog.pid}
        tree = wd.campaign_tree(root, pid, procs, exclude)
        rss = sum(procs[p]["rss"] for p in tree)
        parent = procs.get(pid, {}).get("rss", 0)
        workers = sum(procs[p]["rss"] for p in tree
                      if procs[p]["cmd"].find("freecad.cmd") >= 0
                      or procs[p]["cmd"].find("ccx") >= 0
                      or procs[p]["cmd"].find("worker.py") >= 0)
        count = sum(1 for p in tree
                    if procs[p]["cmd"].find("run_study.py") >= 0
                    or procs[p]["cmd"].find("freecad.cmd") >= 0)
        rows = last["status"].get("done", 0)
        now = time.time()
        with open(mem_csv, "a") as handle:
            handle.write("%d,%s,%s,%d,%d,%d,%d,%d,%d,%d,%s\n" % (
                int(now), iso(now), last["campaign"] or "", pid, rss, parent,
                workers, count, free_bytes("/work"), rows,
                last["status"].get("state", "")))
        if rss > 0:
            points.append((now / 3600.0, rss))
        state["last_sample"] = {"ts": iso(now), "rss_bytes": rss,
                                "parent_rss_bytes": parent, "worker_rss_bytes": workers,
                                "process_count": count, "disk_free_bytes": free_bytes("/work"),
                                "rows_done": rows}
        state["slope_bytes_per_hour"] = slope(points)
        write_json(state_path, state)

    def sampler():
        while not stop.wait(60):
            try:
                sample()
            except Exception as exc:
                state["sampler_error"] = str(exc)

    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()

    started = time.time()
    deadline = started + args.hours * 3600
    index = 0
    status = "running"
    det_hash = None
    det_start = os.path.join(records, "determinism-start.json")
    det_end = os.path.join(records, "determinism-end.json")

    def campaign_status(cdir):
        result = subprocess.run(
            [sys.executable, args.cli, "--status", "--json", "--workdir", cdir],
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return {"state": "error", "stderr": result.stderr.strip()[:300]}
        try:
            return json.loads(result.stdout)
        except ValueError:
            return {"state": "error", "stderr": result.stdout[:300]}

    def kill_campaign(pid):
        if not pid:
            return
        try:
            pgid = os.getpgid(pid)
        except OSError:
            pgid = 0
        procs = wd.proc_map()
        tree = wd.campaign_tree(root, pid, procs, {os.getpid(), os.getppid(), watchdog.pid})
        if pgid == pid:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
        for p in tree:
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(5)
        procs = wd.proc_map()
        tree = wd.campaign_tree(root, pid, procs, {os.getpid(), os.getppid(), watchdog.pid})
        if pgid == pid:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        for p in tree:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass

    try:
        while time.time() < deadline:
            if os.path.isfile(breach_path):
                state["cap_exceeded"] = True
                status = "cap_exceeded"
                break
            if free_bytes("/work") < disk_stop:
                status = "disk_low"
                break
            index += 1
            cdir = os.path.join(root, "c%03d" % index)
            shutil.rmtree(cdir, ignore_errors=True)
            state["campaigns_started"] = index
            log("event=campaign_start campaign=c%03d samples=%d workers=%d"
                % (index, args.samples, args.workers))
            state["current_campaign"] = os.path.basename(cdir)
            write_json(state_path, state)
            launch = subprocess.run(
                [sys.executable, args.cli, "--study", args.study,
                 "--samples", str(args.samples), "--workers", str(args.workers),
                 "--seed", "0", "--keep-bulk", str(args.keep_bulk),
                 "--workdir", cdir, "--detach"],
                cwd=os.path.dirname(args.cli), capture_output=True, text=True, timeout=120)
            if launch.returncode != 0:
                state["failures"] += 1
                state["last_error"] = "detach failed: " + (launch.stderr or launch.stdout)[:400]
                status = "failed"
                break
            manifest_path = os.path.join(cdir, "campaign", "manifest.json")
            pid = 0
            for _ in range(50):
                try:
                    pid = int(json.load(open(manifest_path)).get("pid", 0))
                    break
                except Exception:
                    time.sleep(0.2)
            if not pid:
                state["failures"] += 1
                state["last_error"] = "manifest did not appear"
                status = "failed"
                break
            with open(pidfile, "w") as handle:
                handle.write("%d\n" % pid)
            state["current_pid"] = pid
            write_json(state_path, state)

            status_errors = 0
            campaign_failed = False
            while True:
                payload, _exc = guarded("campaign_status", lambda: campaign_status(cdir),
                                        state["reporting_errors"], log)
                if payload is not None and payload.get("state") == "error":
                    detail = payload.get("error") or payload.get("stderr") or "status error"
                    state["reporting_errors"].append(
                        {"ts": iso(), "where": "status_payload", "error": str(detail)[:400]})
                    log("ERROR status_payload: %s" % str(detail)[:400])
                    payload = None
                if payload is not None:
                    status_errors = 0
                    last["status"] = payload
                    last["campaign"] = os.path.basename(cdir)
                    last["pid"] = pid
                    write_json(state_path, state)
                    if os.path.isfile(breach_path):
                        state["cap_exceeded"] = True
                        status = "cap_exceeded"
                        break
                    if payload.get("state") == "done" and payload.get("pending", 0) == 0:
                        break
                    if payload.get("state") == "stalled":
                        state["failures"] += 1
                        state["last_error"] = "campaign stalled: " + json.dumps(payload)[:400]
                        status = "failed"
                        break
                    if time.time() >= deadline:
                        status = "time_limit"
                        break
                else:
                    status_errors += 1
                if status_errors >= 3:
                    log("ERROR campaign c%03d abandoned after 3 status failures" % index)
                    kill_campaign(pid)
                    campaign_failed = True
                    break
                time.sleep(15)
            if status != "running":
                kill_campaign(pid)
                break
            if campaign_failed:
                shutil.rmtree(cdir, ignore_errors=True)
                continue

            summary_path = os.path.join(cdir, "summary.json")
            try:
                summary = json.load(open(summary_path))
            except Exception as exc:
                state["reporting_errors"].append(
                    {"ts": iso(), "where": "summary", "error": str(exc)[:400]})
                log("ERROR summary c%03d: %s" % (index, exc))
                kill_campaign(pid)
                shutil.rmtree(cdir, ignore_errors=True)
                continue
            state["variants_completed"] += int(summary.get("completed", 0))
            if int(summary.get("failed", 0)) > 0:
                state["failures"] += int(summary.get("failed", 0))
                status = "failed"
            shutil.copyfile(summary_path, os.path.join(records, "c%03d-summary.json" % index))

            db_path = os.path.join(cdir, "study.db")
            hashes = []
            try:
                con = sqlite3.connect(db_path)
                hashes = [row[0] for row in con.execute(
                    "select param_hash from runs where status='done'")]
                con.close()
            except Exception:
                hashes = []
            if det_hash is None and hashes:
                det_hash = sorted(hashes)[0]
                state["determinism"]["hash"] = det_hash
                src = os.path.join(cdir, "variants", det_hash[:16], "run", "result.json")
                if os.path.isfile(src):
                    shutil.copyfile(src, det_start)
                    state["determinism"]["start"] = det_start
            elif det_hash in hashes:
                src = os.path.join(cdir, "variants", det_hash[:16], "run", "result.json")
                if os.path.isfile(src):
                    shutil.copyfile(src, det_end)
                    state["determinism"]["end"] = det_end
            if os.path.isfile(det_start) and os.path.isfile(det_end):
                try:
                    state["determinism"]["match"] = (
                        json.load(open(det_start)) == json.load(open(det_end)))
                except Exception:
                    state["determinism"]["match"] = False
            shutil.rmtree(cdir, ignore_errors=True)
            state["campaigns_completed"] = index
            log("event=campaign_end campaign=c%03d completed=%s failed=%s wall_time=%s"
                % (index, summary.get("completed"), summary.get("failed"),
                   summary.get("wall_time")))
            state["last_campaign_summary"] = {
                "index": index, "completed": summary.get("completed"),
                "failed": summary.get("failed"), "wall_time": summary.get("wall_time"),
                "disk_source": summary.get("disk", {}).get("per_run_source")}
            write_json(state_path, state)
            if args.max_campaigns and index >= args.max_campaigns:
                status = "complete"
                log("event=stop reason=max_campaigns count=%d" % index)
                break
            if status != "running":
                break
    finally:
        stop.set()
        try:
            sample()
        except Exception:
            pass
        time.sleep(1)
        try:
            watchdog.terminate()
            watchdog.wait(timeout=10)
        except Exception:
            try:
                watchdog.kill()
            except Exception:
                pass
        state["finished_at"] = iso()
        state["status"] = status if status != "running" else "time_limit"
        if state["slope_bytes_per_hour"] is not None:
            state["slope_bounded"] = (
                state["slope_bytes_per_hour"] <= SLOPE_LIMIT_B_PER_H)
        write_json(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
