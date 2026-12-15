# OptiFEM

Parametric FEA optimization workbench for FreeCAD. OptiFEM turns a FreeCAD model
into a study: it varies parameters, solves each variant with CalculiX (ccx),
meshes with gmsh, evaluates constraints, fits surrogate models, and drives an
NSGA-II optimizer. Results are exported as CSV, a copy of the optimum model,
VTU/PVD for ParaView, and a PDF report.

## How it works

- **Study** - a JSON document (schema optifem/study/v1) describing the base
  .FCStd, parameters, materials, loads, constraints, contacts, solver settings,
  DOE size and optimizer settings.
- **Parameters** - continuous, integer, or categorical values bound to FreeCAD
  properties or sketch constraints, with min/max and optional fixed values.
- **Materials** - a material block or a materials CSV with E, nu, density.
- **Loads and constraints** - node sets selected by box, face, or explicit ids,
  each with DOF and magnitude; supports total or per-node loads.
- **Contacts** - automatic proximity detection between parts, confidence
  scoring, face/list resolution, and CalculiX surface/contact injection.
- **DOE / campaign** - Latin-hypercube sampling, a worker pool, a SQLite store
  with one row per attempt (including failures), resume, and disk guards.
- **Optimizer** - Gaussian-process surrogates with infill, plus a bounded
  NSGA-II (SBX, polynomial mutation, non-dominated sort, crowding distance).
- **Outputs** - results.csv (one row per attempt, with units and margins),
  model_optimum.FCStd, optimum.json, VTU files plus a PVD collection, and a PDF
  report (LaTeX when available, otherwise Qt).

## Dependencies

### Required

**FreeCAD 0.21.2 or 1.1.1** - purpose: hosts the workbench, its embedded Python,
and the document/mesh API. Either the snap (console command freecad.cmd) or a
regular install (freecadcmd / FreeCADCmd) works.
Verify: freecadcmd --version -> first line "FreeCAD 0.21.2" (snap:
freecad.cmd --version -> "FreeCAD 1.1.1").
Embedded Python: freecadcmd -c "import sys; print(sys.version.split()[0])"
-> 3.11.x or 3.12.x.
Linux hint: sudo snap install freecad (snap), or the distribution package /
AppImage that provides freecadcmd.
If missing: the workbench cannot load and no document, meshing, or solve step
can run.

**CalculiX ccx 2.21** - purpose: the FEA solver used for every variant.
Verify: ccx -v -> "CalculiX Version 2.21, ...".
Linux hint: sudo apt install calculix-ccx.
If missing: campaigns fail at the solve stage (ccx not found / S00x class);
meshing and export can still run.

**gmsh 4.12.1** - purpose: mesher for generated and parametric models.
Verify: gmsh --version -> "4.12.1".
Linux hint: sudo apt install gmsh.
If missing: meshing fails with code M001; only pre-meshed inputs work.

**Python 3.11 or 3.12 (headless runner)** - purpose: runs run_study.py, worker.py,
the DOE/campaign code, and the surrogate/optimizer stack. numpy is required by
the array/GP/NSGA-II paths.
Verify: python3 -V -> "Python 3.12.x";
python3 -c "import numpy; print(numpy.__version__)" -> e.g. "1.26.4".
Linux hint: sudo apt install python3 python3-numpy, or use FreeCAD's embedded
Python.
If missing: headless campaigns and the optimizer fail on import; the GUI
workbench still loads under FreeCAD's own Python.

**OS, disk, and RAM** - tested on Linux x86_64. Verify: uname -sm -> "Linux x86_64".
Disk: about 34 MiB per run at 134k C3D4 elements (measured 34.1 MiB); budget
several GB per campaign plus exports (keep-bulk bounds retained variant files).
RAM: about 2 GB for a 3-worker campaign on medium models; a 16 GB desktop can
OOM at 977k elements, so reduce the mesh or workers there.
Verify: df -h . and free -g.

### Optional (with fallback)

**pdflatex (TeX Live 2025 tested)** - purpose: LaTeX PDF report, the
higher-fidelity backend. Verify: pdflatex --version ->
"pdfTeX 3.141592653-2.6-1.40.28". Linux hint:
sudo apt install texlive-latex-recommended.
Compile manually with the bundled pipeline (temp dir, 2-3 passes, final-pass
check, atomic PDF move):

    python3 tools/compile_latex.py report.tex -o report.pdf
    python3 tools/compile_latex.py report.tex -o report.pdf --engine lualatex

If missing: OptiFEM falls back to the Qt PDF when the Qt libraries load; if
neither works the report step reports a named SKIP with the reason.

**biber** - purpose: bibliography processing, needed ONLY when the document has
a bibliography (\addbibresource or \printbibliography, or a shipped .bib).
Verify: biber --version -> "biber version: 2.19".
Linux hint: sudo apt install biber.
If missing: documents with a bibliography fail with "biber unavailable" (the
compiler does not silently produce a PDF with unresolved citations); documents
without one are unaffected.

**latexmk (optional)** - purpose: alternative engine that drives its own passes.
Verify: latexmk -v -> "Latexmk, John Collins, ...".
Linux hint: sudo apt install latexmk.
If missing: use the default pdflatex engine; no effect on OptiFEM itself.

**Qt / PySide2 5.15 or PySide6** - purpose: Qt PDF fallback. Verify:
python3 -c "import PySide2; print(PySide2.__version__)" -> "5.15.x" (or the
PySide6 equivalent). If missing: no Qt PDF; LaTeX is used when available,
otherwise the report step SKIPs by name.

**ParaView** - purpose: optional viewing of the PVD/VTU exports. Verify:
paraview --version -> "5.x". If missing: the files stay readable by any VTK
tool; solving and export are unaffected.

### Tested matrix

| component | container | operator desktop |
|---|---|---|
| FreeCAD | 0.21.2 | 1.1.1 (snap, freecad.cmd) |
| CalculiX ccx | 2.21 | 2.21 |
| gmsh | 4.12.1 | 4.12.1 |
| Python | 3.12.3 | 3.12 / 3.14 (embedded) |
| TeX | none | TeX Live 2025 |
| Qt | PySide2 5.15 | snap PySide2 (may lack Qt libs) |

FreeCAD must provide a console binary (freecadcmd, freecad.cmd, or FreeCADCmd).
OptiFEM warns, and still records the run, when a tool version differs from the
tested matrix.

Snap limitation: the FreeCAD snap runs in its own confinement, so host binaries
such as pdflatex are not reachable from inside it. The LaTeX backend is skipped
there even when TeX is installed on the desktop; use the Qt fallback or run the
report step from a non-snap FreeCAD/Python where TeX is visible.

## Host venv vs FreeCAD Python

The workbench cannot use a venv. Init.py, InitGui.py, commands/, core/ and
worker.py import FreeCAD and must run in FreeCAD's embedded interpreter, which is
what FreeCAD loads the addon with. Loading the addon from a venv would fail or
silently detach it from FreeCAD's document API.

A venv is used only for host-side tooling: the release compiler, analysis
helpers, and the test suite. install.sh creates <appdata>/OptiFEM/venv, installs
the pinned host dependencies from requirements.lock (numpy for the host paths),
and records python/venv/pip/numpy versions in
<appdata>/OptiFEM/host-versions.json. The venv never imports FreeCAD and never
loads the addon.

    bash ./install.sh                 # addon + host venv (default)
    bash ./install.sh --venv          # explicit
    bash ./install.sh --no-venv       # addon only
    bash ./install.sh --require-venv  # fatal if the venv cannot be created/filled

Offline or without python3-venv/ensurepip, the installer warns and continues
(addon still installed; host tools fall back to system python3). With
--require-venv it exits nonzero and prints the exact command that failed.

Run host tools through the wrapper (it picks the venv interpreter when present
and falls back to system python3):

    bash ./runner/optifem-host tools/compile_latex.py report.tex -o report.pdf
    bash ./runner/optifem-host tools/optifem-doctor.py

Rebuild the venv at any time by rerunning install.sh; remove it with
uninstall.sh (it keeps <appdata>/OptiFEM/backups unless --remove-backups=yes).

    bash ./tools/optifem-doctor.py            # host vs FreeCAD, pinned vs installed
    bash ./tools/optifem-doctor.py --require-venv

## Install

    bash ./install.sh --dry-run
    bash ./install.sh

The installer finds FreeCAD's app data directory (snap and non-snap layouts, or
APPDATA=...), replaces only Mod/OptiFEM, verifies package.xml, and prints the
resolved path. Other addons in the same Mod directory are never touched.
Restart FreeCAD afterwards.

## Uninstall

    bash ./uninstall.sh --dry-run
    bash ./uninstall.sh --yes

Removes only Mod/OptiFEM, OptiFEM config/log/database paths, and previously
extracted optifem-v*/optifem-s7* trees under HOME. FreeCAD, preferences, the Mod
directory, and foreign addons are left intact.

<appdata>/OptiFEM/backups (Apply-optimum and study-save backups, install
backups) is kept by default, also with --yes; it prints
"kept <path> (N files); pass --remove-backups=yes to delete". Pass
--remove-backups=yes to delete it. --remove-paraview=yes --remove-tex=yes remove
the vendored tools but still keep backups unless --remove-backups=yes. --dry-run
lists "would keep" and "would remove"; --help lists every flag.

## GUI quickstart

1. Restart FreeCAD and pick the OptiFEM workbench.
2. Create or open a study: parameters, parts/materials, loads, constraints, and
   optional contacts.
3. Choose DOE samples and optimizer settings, then run the campaign.
4. Inspect results, pick a Pareto point, and apply the optimum back to the model.
5. Export CSV/VTU/PVD and build the PDF report from the export directory.

## CLI quickstart

Run scripts through the bundled launcher; FreeCAD parses trailing options, so do
not call freecadcmd with script flags directly.

    bash ./runner/optifem-run run_study.py --study study.json --samples 16 --workers 4 --workdir runs/a
    bash ./runner/optifem-run run_study.py --study study.json --export --workdir runs/a --export-dir runs/a/export
    bash ./runner/optifem-run run_study.py --study study.json --report --export-dir runs/a/export --report-dir runs/a/report

## Status, resume, stop

    bash ./runner/optifem-run run_study.py --status --json-out runs/status.json --workdir runs/a
    bash ./runner/optifem-run run_study.py --study study.json --resume --workdir runs/a
    bash ./runner/optifem-run run_study.py --stop --workdir runs/a

Status reads the manifest and database (WAL aware) and reports state, counts,
elapsed time, progress age, and free disk. Exit code 1 with
"no campaign manifest" means the directory has no campaign yet.

## Outputs

- results.csv - one row per attempt (failed and infeasible included), parameter
  values with units, objectives, constraint value/limit/normalized margin/pass,
  mesh metadata, parameter hash, and the recorded toolchain in the solver column.
- model_optimum.FCStd and optimum.json - the chosen point and its parameters.
- vtu/ plus optimum.pvd - baseline, intermediate points, and optimum for ParaView.
- report.pdf or report_qt.pdf plus report_manifest.json - figures, tables, and
  the environment used.

## Troubleshooting

- "unrecognised option '--study'" - call the launcher (runner/optifem-run)
  instead of freecadcmd with script flags.
- "no campaign manifest" - the workdir has no campaign; pass the campaign
  workdir or start one first.
- Disk guard refuses a campaign - free space is below the projected need; move
  the workdir or reduce samples.
- Meshing or solver failures - the failure code (M001, S001, S002, ...) maps to
  an actionable message with the command, path, and exit code; worker.log holds
  the raw output.
- Report step "SKIP" on the FreeCAD snap - the snap cannot execute the host
  pdflatex; OptiFEM falls back to the Qt PDF when the Qt libraries load, and
  otherwise reports a named SKIP. This is an environment limitation, not a test
  failure.
