# bamboo_joint fixture (T-220)

A small two-body test study for the acceptance journey
(`tests/acceptance/test_bamboo_journey.py`) and the golden pins
(`tests/golden/test_bamboo_pins.py`). It is **not** an S-phase fixture. It
replaces the S3/S6 fixtures deleted by operator decision in T-206.

## Where it came from

Copied on 2026-11-10 from the operator's bamboo-joint test study
(`optifem-test-study/` beside `optifem-dev/`). The originals were only read.

| file | source | change |
|---|---|---|
| `test-1.FCStd` | `test-1.FCStd` (30724 B, sha256 a945ee75…6e) | byte copy |
| `materials.csv` | `materials.csv` (sha256 dc4400d8…ae) | byte copy |
| `study.json` | `study.json` | see below |

`study.json` keeps the operator's parts and per-part materials (Body =
Bamboo_Moso, Body001 = Hardwood Ash or Iroko (Plug)), the load LC1 (+1000 N
along the set direction [-1, 0, 0] on Body Face3), the fixed BC LC2 on Body001
Face3, the frictional contact (μ 0.35), the parameters (Bamboo_OD 45–90,
Bamboo_Wall_Thickness 5–15; the four fixed Pad parameters unchanged),
`optimization.selection: "direct"` and the limits 3.75 mm / 22.5 MPa.

Changes from the operator copy:

- `base_document` is the relative `test-1.FCStd`. The CLI resolves it against
  the study folder, so the loader is unchanged.
- `ui.working_dir` (a machine path) was removed; `ui.seed` stays.
- `mesh` is `{"size": 8, "order": 1}`. That is the runner's default made
  explicit. One solve takes about 3–6 s.
- `name` is `bamboo-joint`.

## Known model note

The study's own nominal values (OD 50, wall 10) do not solve. The bore
(OD − 2 × wall = 30 mm) coincides with the 30 mm circle in `Sketch002`, so
`Pad001` is invalid in the CAD model itself (RUN.md section 6, "Model notes").
The golden pins therefore use fixed valid designs (`make.py`
`BASELINE_DESIGN` / `REFERENCE_DESIGN`).

## Helpers

- `make.py --out DIR` copies the fixture into DIR. `copy_fixture(dest)` returns
  the paths. `measure()` solves the golden pair and exports through the CLI
  (needs FreeCAD).
- `make_golden.py --workdir DIR` regenerates `golden.json`. Run it through
  `runner/optifem-run`, and only on purpose.
