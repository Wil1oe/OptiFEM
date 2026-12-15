# Quickstart

From a clean machine, with FreeCAD installed:

    bash ./uninstall-s7.sh --dry-run
    bash ./uninstall-s7.sh --yes
    bash ./install-s7.sh
    bash ./run-s7.sh

run-s7.sh generates its own fixture, runs a 4-variant campaign, exports CSV/
VTU/PVD, builds a report (LaTeX when available, otherwise Qt) and writes
S7-REPORT.md with every command and exit code. A correct run ends with:

    RESULT: PASS

## Run the sample study yourself

    bash ./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json \
        --samples 4 --workers 2 --workdir runs/sample
    bash ./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json \
        --export --workdir runs/sample --export-dir runs/sample/export
    bash ./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json \
        --report --export-dir runs/sample/export --report-dir runs/sample/report

Headless ParaView figures (optional; the GUI is never needed):

    which pvpython pvbatch && pvbatch --version && pvpython --version
    bash ./runner/optifem-run run_study.py --study study.json \
        --report --export-dir runs/sample/export --paraview auto|on|off

`auto` (default) probes PATH, /usr/bin, /usr/local/bin, /opt/*/bin and the snap
locations, renders report/figures/paraview_displacement.png and
paraview_von_mises.png (1200x800) from the optimum VTU, and embeds them in the
HTML/LaTeX report. When nothing is found the report still builds and
report_manifest.json records `paraview: {available: false, reason, probed}`.
`on` makes a missing ParaView an error; `off` skips the probe entirely.

Status:

    bash ./runner/optifem-run run_study.py --status \
        --json-out runs/status.json --workdir runs/sample

## Run tab

The Run tab is the GUI front end for everything above (details in RUN-TAB.md):

1. **Preflight** must be free of `FIX` rows. Each row names the fix and the tab
   that owns it; warnings (coarse mesh for a thin wall, low disk, unknown tool
   versions) never block.
2. **Pilot first.** Campaign and Optimize stay disabled until a pilot result with
   `status: ok` exists for the work directory; the pilot wall time seeds the ETA
   shown under Settings.
3. **Joint strategy.** Detailed (contact) uses the master study. Tie and clamp
   write `study-ui-tie.json` / `study-ui-clamp.json` next to it and leave the
   master untouched; both are sizing idealisations that must be verified with
   Detailed.
4. **Start** launches `runner/optifem-run run_study.py ...` detached and writes
   `<workdir>/run_ui.json` (pid, mode, settings). The tab polls
   `--status --json-out` once per second, so reopening the document reconnects
   instead of starting a second run. Stop and Resume map to `--stop` and
   `--resume`.
5. **Results** shows gate R2 per objective, the chosen design with margins, the
   front count and a degenerate-front warning. Export, Report and Apply optimum
   stay disabled until a passed `optimization.json` with a chosen point exists.

## Fixed / Fixture boundary conditions

Every study needs at least one fixed condition or the model is under-constrained
(rigid-body motion). OptiFEM warns before the run and never silently solves a
floating model:

    optifem: WARNING: study ... has no fixed boundary condition; the model is
    under-constrained. Add a 'Fixed / Fixture' load (face/point/box + DOF) or a
    node-set constraint before running.

### In the GUI

1. Open the study, go to the **Loads** panel and click **Pick face/point**.
2. Pick the face (or vertex) that is clamped, e.g. `Pad.Face6`.
3. Click **Add fixed / fixture**, name it, keep the target face, tick the DOFs to
   restrain (`ux`, `uy`, `uz` are ticked by default; `rx`/`ry`/`rz` are
   optional) and leave the value at 0.
4. Add force/weight loads as usual, then run. Edit a row by double-clicking it
   and use **Remove** to delete; both are saved into `study.json` immediately.

### JSON form

Fixed conditions live in `loads` with `"type": "fixed"` (deviation D-002: no
separate `fixtures` array, so old studies keep loading). The target is a
`face`, `point` or `box` reference that is resolved to a node set per variant:

    {
      "id": "FIX1",
      "name": "wall",
      "type": "fixed",
      "target": {"kind": "face", "part": "Block", "plane": {"axis": "x", "value": 0.0}},
      "dof": ["ux", "uy", "uz"],
      "value": 0.0
    }

`dof` accepts `ux/uy/uz/rx/ry/rz` or 1-6. Legacy node-set constraints still
work:

    "constraints": [{"node_set": "FIXED", "dof": [1, 2, 3]}]

Target references:

    {"kind": "face", "part": "Pad", "sub": "Face6"}          # FreeCAD sub-element
    {"kind": "face", "part": "Pad", "plane": {"axis": "x", "value": 0.0}}
    {"kind": "point", "part": "Pad", "point": [0.0, 0.0, 0.0], "tolerance": 1e-3}
    {"kind": "box", "part": "Pad", "box": {"x": [0, 10], "y": [0, 10], "z": [0, 10]}}

A `face` with `sub` needs the open FreeCAD document; a `plane` reference works
headless and selects every node of that part lying on the plane (the tolerance is
recorded in the result). Every resolution is reported per variant in
`result.json`:

    "target_resolution": [
      {"load": 1, "kind": "face", "node_set": "TGT_61d908a1", "count": 68,
       "detail": {"axis": "x", "value": 0.0, "tolerance": 0.0001}}
    ]

An unresolvable target stops the variant with an actionable message that names
the part/face and the closest candidates instead of `unknown load node set`.

## Parameters: ranges, auto-fix, and failures

The Parameters table has no Fixed control. Fixed status is derived: a parameter
is held at its model value and left out of sampling when it has no usable range.

| condition | reason shown in the Type cell |
| --- | --- |
| continuous/integer without min or max | `continuous (fixed: no range)` |
| step <= 0 | `continuous (fixed: invalid step)` |
| discrete/categorical with no values | `discrete (fixed: no values)` |
| derived parameter | `derived (fixed: derived)` |

`Active` stays the user control: it still excludes a parameter the operator does
not want. Fill in the missing min/max (or step/values) to free the row again; the
reason is written to `study.json` as `fixed_reason`.

Rows are discovered once per document: opening or importing a study populates the
table, and later refreshes/reloads never re-add rows, so deletions and edits
stick. A study whose parameters are all fixed is rejected before launch:

    run_study: cannot start: study ... has no sampled parameters: every parameter
    is fixed - Length (no range). Add a min/max range to at least one parameter.

Constraint bindings accept `constraint_index` plus the legacy `index`/`constraint`
keys. A binding that lacks the key fails before any worker starts:

    run_study: cannot start: invalid parameter binding(s) in study.json:
    P010: parameter 'Bamboo_OD' binding kind 'constraint' lacks constraint_index
    (keys: kind, sketch)

A campaign with failures prints a self-explaining list; a 1-variant pilot never
ends with only `failed=1`:

    failures: 1
      id=1 code=SOLVER_ERROR params=Bamboo_OD(constraint) message=...
      result=/work/run/variants/ab12/run/result.json

## Uninstall

    bash ./uninstall-s7.sh --dry-run
    bash ./uninstall-s7.sh --yes

The uninstaller removes only Mod/OptiFEM, extracted optifem-s7* trees and
OptiFEM config/cache paths; a foreign addon in the same Mod directory is kept.
