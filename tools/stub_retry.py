"""Stub worker for retry tests: controlled transient/deterministic failures."""

import json
import os
import sys
from pathlib import Path

mode = os.environ.get("STUB_RETRY_MODE", "transient")
counter = Path(os.environ.get("STUB_RETRY_COUNTER", "/tmp/optifem-stub-retry.count"))
try:
    seen = int(counter.read_text().strip() or 0)
except Exception:
    seen = 0
counter.write_text(str(seen + 1))

job_path = Path(sys.argv[1]).resolve()
job = json.loads(job_path.read_text())
out = Path(job.get("result", "result.json"))
if not out.is_absolute():
    out = job_path.parent / "run" / out
out.parent.mkdir(parents=True, exist_ok=True)

if mode == "transient" and seen < int(os.environ.get("STUB_FAIL_TIMES", "1")):
    print("gmsh: transient mesh failure (simulated)", flush=True)
    sys.exit(1)
if mode == "always":
    print("gmsh: mesh failure (simulated)", flush=True)
    sys.exit(1)
if mode == "deterministic":
    print("recompute failed (simulated)", flush=True)
    sys.exit(1)
out.write_text(json.dumps({"status": "ok",
                           "results": {"max_stress_mpa": 1.0,
                                       "max_displacement_mm": 1e-5}}) + "\n")
