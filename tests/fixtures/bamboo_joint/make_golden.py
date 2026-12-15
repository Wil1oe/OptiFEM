#!/usr/bin/env python3
"""Generate tests/fixtures/bamboo_joint/golden.json (run once, on purpose).

    ./runner/optifem-run tests/fixtures/bamboo_joint/make_golden.py --workdir <scratch dir>

Copies the fixture into <scratch dir>/fixture, solves the fixed baseline design and
the fixed reference design at the fixture mesh (study.mesh), exports through the
real CLI, and writes the measured values plus their tolerances. Re-run only when
a change to the pinned quantities is intended, and record why in the evidence
(golden-provenance.md). The committed fixture files are only read.
"""

import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Tolerances (relative unless named *_abs). Rationale: evidence T-220 design.md.
TOLERANCES = {
    "mass_rel": 0.005,           # CAD volume x density; geometry-only quantity
    "reaction_rel": 0.01,        # equilibrium: reaction X = +1000 N
    "max_displacement_rel": 0.03,
    "max_stress_rel": 0.03,      # nodal peak von Mises on a coarse tet mesh
    "scalar_range_rel": 0.03,
    "scalar_range_abs": 1e-6,
}


def _helper():
    spec = importlib.util.spec_from_file_location("bamboo_make", HERE / "make.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--out", default=str(HERE / "golden.json"))
    args = parser.parse_args(argv)
    make = _helper()
    base = Path(args.workdir)
    paths = make.copy_fixture(base / "fixture")
    started = time.time()
    measured = make.measure(paths, base / "run", base / "export")
    payload = {
        "schema": "optifem/golden/bamboo-joint/v1",
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "generator": "tests/fixtures/bamboo_joint/make_golden.py",
        "wall_s": round(time.time() - started, 1),
        "applied_load_N": 1000.0,
        "baseline_design": make.BASELINE_DESIGN,
        "reference_design": make.REFERENCE_DESIGN,
        "tolerances": TOLERANCES,
        "values": measured,
    }
    Path(args.out).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n",
                              encoding="utf-8")
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
