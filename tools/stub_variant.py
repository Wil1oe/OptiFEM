#!/usr/bin/env python3
"""Cheap variant stub for runner tests: writes a result without FreeCAD."""

import json
import os
import sys
import time
from pathlib import Path


def main():
    job_path = Path(sys.argv[1])
    job = json.loads(job_path.read_text(encoding="utf-8"))
    time.sleep(float(os.environ.get("STUB_SLEEP", "0.05")))
    if os.environ.get("STUB_FAIL"):
        print(os.environ["STUB_FAIL"])
        return 1
    run_dir = job_path.parent / job.get("workdir", "run")
    run_dir.mkdir(parents=True, exist_ok=True)
    values = {item["binding"].get("property", "x"): item["value"]
              for item in job.get("parameters", [])}
    payload = {"job_id": job.get("id"), "status": "ok",
               "mesh": {"nodes": 27, "elements": 8},
               "results": {"values": values, "max_stress_mpa": 1.0}}
    (run_dir / job.get("result", "result.json")).write_text(
        json.dumps(payload, indent=2) + chr(10), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
