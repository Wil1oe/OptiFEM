# OptiFEM test plan

Automated tests run first. Manual tests are only for things that need a GUI, a display, user hardware, or a physical part.

## Automated

| Category | Command | Requires | Pass criteria |
|---|---|---|---|
| Unit | python3 tests/run_tests.py --unit | python3 | All pass; < 30 s |
| Integration | freecadcmd tests/run_tests.py --integration | FreeCAD + CalculiX | Cantilever within 2%; joint within 10% of hand calc |
| Golden | freecadcmd tests/run_tests.py --golden | FreeCAD + CalculiX | Fixed-seed results within 2% of stored values |
| Acceptance | freecadcmd tests/run_tests.py --acceptance | FreeCAD + CalculiX + LaTeX | Full campaign and report complete |

The harness writes test_report.json with per-category status, counts, duration, prerequisites, and manual_required items. A missing prerequisite marks the category blocked; it is never reported as passed.

## Manual

| ID | Test | Why manual | Section |
|---|---|---|---|
| M1 | Load the OptiFEM workbench | GUI toolbar and workbench registration | MANUAL-TESTS.md#m1 |
| M2 | Author a study by mouse | 3D picking, parameter table, material assignment | MANUAL-TESTS.md#m2 |
| M3 | Run one variant and compare to hand calc | End-to-end GUI run and result sanity | MANUAL-TESTS.md#m3 |
| M4 | Contact review dialog | Visual face highlighting and override | MANUAL-TESTS.md#m4 |
| M5 | Open results in ParaView | External viewer and .pvd ordering | MANUAL-TESTS.md#m5 |
| M6 | Compile the PDF report | LaTeX or Qt fallback on the user machine | MANUAL-TESTS.md#m6 |
| M7 | Performance on user hardware | Core/RAM-based worker recommendation | MANUAL-TESTS.md#m7 |

Physical tests (bend trial, proof test) are outside the software test plan; they are listed in SPECIFICATION.md section 11 and the joint report.

## Gate rule

A build segment passes only when:

1. Its required automated categories are pass.
2. Its required manual items are pass, or the user explicitly waives them.
3. The hub has recorded the results in STATUS.json.

A blocked category is not a pass. A skipped manual item is not a pass.

## Result protocol

The hub presents a numbered checklist with exact instructions and links. The user replies with one line per item:

    M1 pass
    M2 fail: toolbar missing after install

The hub records status and notes in STATUS.json, updates the dashboard, and only then advances the phase.
