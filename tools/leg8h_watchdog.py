#!/usr/bin/env python3
"""Userspace 8 GiB watchdog for the OptiFEM soak.

Samples summed VmRSS of the current campaign tree every 5 s, appends to CSV,
and on breach SIGTERMs then SIGKILLs only members of that campaign tree.
There is no kernel cgroup cap here; overshoot between samples is possible.
"""

import argparse
import json
import os
import signal
import time

GiB = 1024 ** 3


def proc_map():
    procs = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open("/proc/%d/stat" % pid) as handle:
                stat = handle.read()
            fields = stat[stat.rfind(")") + 2:].split()
            ppid = int(fields[1])
        except Exception:
            continue
        try:
            cwd = os.readlink("/proc/%d/cwd" % pid)
        except OSError:
            cwd = ""
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as handle:
                cmd = handle.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            cmd = ""
        rss = 0
        try:
            with open("/proc/%d/status" % pid) as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1]) * 1024
                        break
        except OSError:
            pass
        procs[pid] = {"ppid": ppid, "cwd": cwd, "cmd": cmd, "rss": rss}
    return procs


def campaign_tree(root, campaign_pid, procs, exclude):
    """PIDs that are descendants of the campaign or whose cwd is under root."""
    root = os.path.abspath(root)
    tree = set()
    if campaign_pid and campaign_pid in procs:
        stack = [campaign_pid]
        while stack:
            pid = stack.pop()
            if pid in tree:
                continue
            tree.add(pid)
            for other, info in procs.items():
                if info["ppid"] == pid:
                    stack.append(other)
    for pid, info in procs.items():
        cwd = info["cwd"]
        if cwd == root or cwd.startswith(root + os.sep):
            tree.add(pid)
    return {pid for pid in tree if pid in procs and pid not in exclude}


def summed_rss(tree, procs):
    return sum(procs[pid]["rss"] for pid in tree)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--pidfile", required=True)
    parser.add_argument("--csv", required=True)
    parser.add_argument("--breach", required=True)
    parser.add_argument("--limit-bytes", type=int, default=8 * GiB)
    args = parser.parse_args()

    os.makedirs(os.path.dirname(args.csv), exist_ok=True)
    if not os.path.isfile(args.csv):
        with open(args.csv, "w") as handle:
            handle.write("ts_epoch,ts_iso,campaign_pid,rss_bytes,nprocs,breach\n")
    limit = args.limit_bytes
    while True:
        campaign_pid = 0
        try:
            campaign_pid = int(open(args.pidfile).read().strip() or 0)
        except Exception:
            campaign_pid = 0
        procs = proc_map()
        exclude = {os.getpid(), os.getppid()}
        tree = campaign_tree(args.root, campaign_pid, procs, exclude)
        rss = summed_rss(tree, procs)
        now = time.time()
        breach = rss > limit
        with open(args.csv, "a") as handle:
            handle.write("%d,%s,%d,%d,%d,%d\n" % (
                int(now), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                campaign_pid, rss, len(tree), 1 if breach else 0))
        if breach:
            record = {"ts_epoch": now,
                      "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                      "rss_bytes": rss, "limit_bytes": limit,
                      "campaign_pid": campaign_pid, "pids": sorted(tree),
                      "kind": "userspace_watchdog"}
            temp = args.breach + ".tmp"
            with open(temp, "w") as handle:
                handle.write(json.dumps(record, indent=2) + "\n")
            os.replace(temp, args.breach)
            if campaign_pid:
                try:
                    pgid = os.getpgid(campaign_pid)
                except OSError:
                    pgid = 0
                if pgid == campaign_pid:
                    try:
                        os.killpg(pgid, signal.SIGTERM)
                    except OSError:
                        pass
            for pid in sorted(tree):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            time.sleep(5)
            procs = proc_map()
            survivors = campaign_tree(args.root, campaign_pid, procs, exclude)
            if campaign_pid:
                try:
                    pgid = os.getpgid(campaign_pid)
                except OSError:
                    pgid = 0
                if pgid == campaign_pid:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except OSError:
                        pass
            for pid in sorted(survivors):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            return 0
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
