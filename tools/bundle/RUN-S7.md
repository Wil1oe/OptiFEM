# OptiFEM S7 acceptance bundle

This bundle is self-contained: addon code, tests, fixture generators, the S7
runner scripts and a submit-ready report. It needs no file outside the zip.

## 1. Uninstall previous test files first

    bash ./uninstall-s7.sh --dry-run
    bash ./uninstall-s7.sh --yes

Removes only Mod/OptiFEM addon copies, extracted optifem-s7* directories under
HOME, and OptiFEM config/log/DB/cache paths. Dangerous paths (/, HOME, Mod
root) are refused.

## 2. Prerequisites

- FreeCAD 0.21 or newer (validated on 0.21.2; 1.1.1 expected).
- CalculiX (ccx) and gmsh for the integration/acceptance categories.
- Python 3; optionally pdflatex for the LaTeX report (Qt fallback otherwise).
- No network access required.

## 3. Install the addon

    bash ./install-s7.sh --dry-run
    bash ./install-s7.sh

Honours APPDATA=... and removes only Mod/OptiFEM. Restart FreeCAD afterwards.

## 4. Self-test (fixture -> 4-variant campaign -> export -> report)

    bash ./run-s7.sh

Writes S7-REPORT.md with every command, full output, exit code, artefact
hashes and PASS/FAIL. A correct run ends with RESULT: PASS.

## 5. Full acceptance suite

    bash ./runner/optifem-run tests/run_tests.py --all

Expected on a fully supported host: unit 243 (0 fail/0 err), integration,
golden and acceptance all non-empty and passing; exit 0. Categories whose
tools are missing report SKIP with the reason (never EMPTY on a supported
host). A category with zero discovered tests is EMPTY and exits non-zero.

## 6. What to send back

- S7-REPORT.md (bundle includes the generated one),
- the optifem-run output block with per-category totals and exit code,
- any SKIP line with its reason,
- the bundle sha256 shown below.

## 7. Known gaps

- 8-hour soak is a separate task and is not part of this bundle.
- zdt1 convergence is bounded by --timeout-per-test (600 s); its slowness under
  system python3 is not root-caused.
- Integration/acceptance need ccx and gmsh; without them they SKIP by design.
