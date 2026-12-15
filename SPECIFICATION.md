# OptiFEM - FreeCAD Parametric FEA Optimizer

**Specification v1.0** - 2026-10-24
**Status:** build-ready
**Target:** FreeCAD 1.0.x (Linux, Windows, macOS), CalculiX, Python 3.11 (FreeCAD bundled)
**Scope:** general-purpose, model-agnostic optimization workbench. Not specific to the aQuafoil joint.

---

## 1. Purpose

A FreeCAD workbench that turns any parametric solid model into an optimization study:

1. The user selects which model parameters may vary, and their ranges.
2. The user assigns parts, materials, loads, contacts, and constraints using the mouse.
3. The plugin runs a design-of-experiments campaign with CalculiX FEA.
4. A surrogate model is fitted, NSGA-II optimizes it, and the best candidates are re-run with full FEA.
5. The optimum is written into a copy of the model, and results are exported as CSV, LaTeX-generated PDF, and ParaView .vtu/.pvd.

### Non-goals for v1
- Topology optimization (shape/size only).
- Plasticity, creep, fatigue, fracture.
- CFD, thermal, modal beyond linear buckling.
- Multi-body dynamics or mechanism simulation.
- Cloud/HPC execution (local worker pool only).

---

## 2. Design principles

1. **Model-agnostic.** No part names, dimensions, materials, or units hardcoded. Everything is discovered from the document or entered by the user.
2. **UI-first.** Every selection that can be made with the mouse is made with the mouse. JSON is an internal format, not the user interface.
3. **Zero-config install.** Use FreeCAD's bundled Python, numpy, CalculiX, and mesher. Vendor small pure-Python components inside the addon. No pip, no PATH dialogs.
4. **Never mutate the source.** All runs operate on a temporary copy; the optimum is saved as a new file.
5. **Deterministic.** Fixed seeds, recorded versions, content hashes. A study can be re-run and reproduced.
6. **Fail loudly, continue quietly.** Invalid variants are logged and skipped; they never silently produce results.

---

## 3. Architecture

### 3.1 Processes

    +---------------------------------------------------------+
    | FreeCAD GUI process                                     |
    |  Workbench UI - Study object - QProcess pool manager    |
    |  SQLite writer - Results viewer - Report generator      |
    +----------------------------+----------------------------+
                                 | job.json (one per variant)
                                 v
    +---------------------------------------------------------+
    | Worker: freecadcmd worker.py job.json                   |
    |  open copy -> set params -> recompute -> validate       |
    |  -> mesh -> write .inp -> run ccx -> parse .frd/.dat    |
    |  -> write result.json                                   |
    +----------------------------+----------------------------+
                                 | result.json
                                 v
                        SQLite run database

- One worker process per concurrent run. Crashes are isolated.
- The GUI never solves; it only schedules and displays.
- Worker count is user-configurable; default from hardware probe.

### 3.2 Addon layout

    Mod/OptiFEM/
    +-- package.xml
    +-- Init.py
    +-- InitGui.py
    +-- commands/
    |   +-- new_study.py
    |   +-- edit_parameters.py
    |   +-- edit_parts.py
    |   +-- edit_loads.py
    |   +-- edit_contacts.py
    |   +-- edit_constraints.py
    |   +-- run_study.py
    |   +-- apply_optimum.py
    +-- core/
    |   +-- document.py
    |   +-- parameters.py
    |   +-- parts.py
    |   +-- materials.py
    |   +-- contacts.py
    |   +-- mesh.py
    |   +-- deck.py
    |   +-- solve.py
    |   +-- extract.py
    |   +-- constraints.py
    |   +-- mass.py
    |   +-- doe.py
    |   +-- surrogate.py
    |   +-- optimize.py
    |   +-- report.py
    |   +-- vtk_export.py
    |   +-- hardware.py
    |   +-- db.py
    +-- ui/
    |   +-- study_panel.py
    |   +-- parameter_table.py
    |   +-- parts_panel.py
    |   +-- material_dialog.py
    |   +-- load_dialog.py
    |   +-- contact_dialog.py
    |   +-- constraint_dialog.py
    |   +-- run_dialog.py
    |   +-- results_panel.py
    +-- libs/                  # vendored, pure Python
    |   +-- lhs.py
    |   +-- kriging.py
    |   +-- nsga2.py
    |   +-- frd.py
    |   +-- vtu.py
    +-- templates/
    |   +-- report.tex
    +-- resources/icons/
    +-- worker.py
    +-- tests/

---

## 4. Technology stack

| Function | Component | Notes |
|---|---|---|
| Host CAD | FreeCAD 1.0 API (App, Part, Sketcher, Spreadsheet) | bundled |
| Solver | CalculiX ccx | bundled with FreeCAD; path auto-detected |
| Mesher | Gmsh (bundled or system), Netgen fallback | auto-detect; no user path entry |
| Numerics | numpy | bundled with FreeCAD |
| Optimization | vendored lhs.py, kriging.py, nsga2.py | no pip |
| FRD parsing | vendored frd.py | fixed-format ASCII |
| VTK export | vendored vtu.py | writes .vtu and .pvd directly; no vtk dependency |
| UI | PySide2/Qt (FreeCAD's) | |
| Database | sqlite3 | stdlib |
| PDF | LaTeX if pdflatex found, else Qt QTextDocument print to PDF | graceful fallback |
| Packaging | Addon Manager package.xml | one-folder install |

**Dependency policy:** the plugin must work with only what FreeCAD ships. Optional accelerators (scipy, vtk, matplotlib) are used if importable, never required. LaTeX is optional.

---

## 5. Data model

A Study is an App::FeaturePython object stored in the document, plus a sidecar study.json for portability. All schemas are versioned.

### 5.1 Study

    {
      "schema": "optifem/study/v1",
      "name": "wing_joint",
      "base_document": "model.FCStd",
      "units": {"length":"mm","force":"N","stress":"MPa","mass":"kg"},
      "parameters": [],
      "parts": [],
      "materials_file": "materials.csv",
      "loads": [],
      "bolts": [],
      "contacts": {"pairs": [], "overrides": []},
      "constraints": [],
      "objective": {},
      "solver": {},
      "optimization": {},
      "output": {}
    }

### 5.2 Parameter

    {
      "id": "elbow_wall",
      "label": "Elbow wall",
      "binding": {"kind":"spreadsheet","object":"Parameters","cell":"B2","alias":"elbow_wall"},
      "type": "discrete",
      "values": [6, 8, 10, 12],
      "unit": "mm",
      "active": true,
      "group": "aluminium"
    }

Types:
- continuous: min, max, step
- discrete: values (explicit list)
- integer: min, max
- categorical: values (strings; not used numerically)
- derived: expression, evaluated from other parameters; never sampled

Binding kinds: spreadsheet (default), property (object + property), constraint (sketch + constraint_index).

### 5.3 Part

    {
      "name": "elbow",
      "role": "structure",
      "material": "5083-H116",
      "mesh": {"size": 4.0, "order": 2, "refine": [{"face":"bore_L","size":2.0}]},
      "material_axis": {"kind":"cylindrical","axis":"beam_L","origin":[0,0,0]}
    }

Roles: structure, bolt, washer, liner, plug, ignored.
Ignored parts are excluded from meshing, mass, and contact detection.

### 5.4 Material CSV

One row per material. Required columns: name, density. Then either isotropic (E, nu, yield) or orthotropic (E1,E2,E3,nu12,nu13,nu23,G12,G13,G23). Optional: tensile, compressive, friction, thermal_expansion, notes.

    name,E,nu,density,yield,tensile,compressive,friction
    5083-H116,71000,0.33,2660,228,290,290,0.25

    name,E1,E2,E3,nu12,nu13,nu23,G12,G13,G23,density,tensile,compressive,friction
    Bamboo_Moso,12000,1500,1500,0.30,0.30,0.25,1200,1200,1000,630,58.5,45,0.35

- friction is optional. If present it becomes the default for contacts involving that material; the user can override per pair.
- Units: MPa for E and strength, kg/m3 for density. Values are never converted silently; the CSV header declares the unit set and the importer validates it.
- Orthotropic axis: global or cylindrical (axis line selected in the UI). Bamboo uses cylindrical.

### 5.5 Load

    {
      "id": "LC1",
      "type": "force",
      "target": {"kind":"face","part":"bamboo_L","face":"cut_L"},
      "magnitude": 417,
      "direction": [0,0,-1],
      "moment": 717,
      "moment_axis": [0,1,0]
    }

    {
      "id": "LC2",
      "type": "weight",
      "target": {"kind":"point","part":"deck","point":[120,0,40]},
      "mass_kg": 85,
      "direction": [0,0,-1]
    }

- force: magnitude in N, direction as a vector or a picked edge.
- weight: mass in kg, converted with g = 9.81 m/s2.
- Moment is applied as a couple via a rigid-body reference node, or as two equal/opposite forces on a user-selected rigid region.

### 5.6 Bolt

    {
      "part": "bolt_L1",
      "preload_N": 24000,
      "preload_mode": "all",
      "section": {"axis":[1,0,0], "location":[0,0,0]}
    }

- preload_mode: all (every run) or validation_only (tie/rigid in screening, pretension in verification).
- If preload_N is omitted, use 0.7 x proof from the material CSV (proof column, or 0.9 x yield fallback).
- The user marks a part as role=bolt and then picks the preload mode and value in the Bolts panel.

### 5.7 Contact

    {
      "pairs": [
        {"a":"elbow","b":"bamboo_L","type":"contact","friction":0.25,"adjust":0.05},
        {"a":"sleeve_L","b":"plug_L","type":"tie"}
      ],
      "overrides": [
        {"a":{"part":"elbow","face":"spotface_1"},
         "b":{"part":"washer_L","face":"face_1"},
         "type":"tie"}
      ]
    }

Types: tie, contact, frictionless, rough, nosep, ignore.

### 5.8 Constraint

    {"id":"yield_elbow","kind":"stress","part":"elbow","measure":"hotspot",
     "radius":2.0,"limit":{"material":"yield"},"hard":true}

    {"id":"joint_rot","kind":"rotation","mode":"relative",
     "axis":{"kind":"line","part":"bamboo_L","edge":"axis_L"},
     "reference":{"part":"bamboo_L","face":"cut_L"},
     "limit_deg":0.5,"hard":true}

    {"id":"tip_defl","kind":"displacement","probe":{"kind":"point","part":"bamboo_L","vertex":"tip"},
     "limit_mm":3.0,"hard":false}

Constraint kinds: stress, displacement, rotation, buckling, bolt_force, bearing, mass.

Rotation modes:
- relative: angle between two selected faces/parts about the axis.
- absolute: angle change of one face about the axis.
Both computed by projecting reference vectors onto the plane normal to the axis and taking the signed angle change.

Displacement probes: a vertex or a face centroid; measure magnitude or a component along a chosen direction.

### 5.9 Objective

    {"kind":"mass","parts":["elbow","sleeve_L","sleeve_R","bolt_L1","bolt_L2","plug_L","plug_R"]}

    {"kind":"mass_stiffness",
     "mass_parts":["elbow","sleeve_L","sleeve_R"],
     "stiffness":{"kind":"rotation","axis":"beam_L","reference":"cut_L"}}

### 5.10 Solver and optimization settings

    {"solver":"ccx","element":"C3D10","nonlinear":true,"buckling":false,
     "timeout_s":3600,"retries":2,"contact_stiffness":0.2}

    {"algorithm":"doe_gp_nsga2","doe_samples":80,"infill_rounds":2,
     "infill_per_round":8,"population":96,"generations":150,
     "seed":42,"verify_top":5,"workers":8}

---

## 6. Module specifications

### 6.1 core/document.py

    open_base(path) -> App.Document
    list_parameters(doc) -> list[ParameterRef]
    bind_parameter(doc, ref) -> Binding
    read_parameter(doc, ref) -> float | str
    write_parameter(doc, ref, value) -> None
    recompute(doc) -> bool
    validate_geometry(doc, expected) -> GeometryReport

- Opens a copy in a temp dir; never the user's file.
- Enumerates spreadsheet aliases, sketch constraint names, and numeric properties.
- validate_geometry checks: recompute success, solid count unchanged, every solid isValid(), volume > 0, bounding box finite.

### 6.2 core/parameters.py

    build_space(study) -> ParameterSpace
    sample(space, n, seed) -> ndarray        # LHS
    decode(space, row) -> dict
    validate(space, x) -> list[str]          # coupling violations
    order_space_filling(space, X) -> ndarray # nearest-neighbour path

- Continuous variables normalized to [0,1]; discrete sampled by index; categorical by enumeration.
- Couplings are Python expressions evaluated before the run; violations reject the sample without a solve.
- Space-filling ordering keeps consecutive runs close, improving contact matching and enabling mesh morphing later.

### 6.3 core/parts.py

    list_solids(doc) -> list[PartRef]
    set_role(part, role) -> None
    set_material(part, material) -> None
    set_mesh_controls(part, settings) -> None

- Parts are Part::Feature or PartDesign::Body solids. Compounds are allowed; the user can mark them ignored.

### 6.4 core/contacts.py

    propose(doc, parts, tol) -> list[Proposal]
    score(face_a, face_b) -> float
    resolve(doc, graph) -> list[Resolved]
    mesh_proximity(mesh_a, mesh_b, tol) -> FaceSets
    check_after_solve(result) -> ContactCheck

Bootstrap (once):
1. For each allowed part pair, enumerate face pairs with distToShape < tol.
2. Reject non-opposed normals and area ratios outside 0.5-2.
3. Compute overlap by sampling face A and classifying points against B.
4. Score = 0.5 x distance + 0.3 x overlap + 0.2 x alignment.
5. One-to-one assignment (Hungarian).
6. Symmetry and coverage checks; low-confidence pairs flagged.

Per variant: mesh-level proximity. Build a KD-tree of boundary nodes per part; find node pairs within tolerance; derive element-face sets. This is immune to CAD face renaming and split faces.

Post-solve checks: contact resultant approximately equal to applied load, penetration below threshold, reaction moment matches. Failures mark the run invalid.

### 6.5 core/mesh.py

    mesh(doc, parts, settings, out) -> MeshReport
    groups(msh) -> dict[str, set[int]]

- Gmsh via subprocess with a generated .geo; Netgen fallback.
- Per-part size; local refine at holes, spotfaces, and contact faces.
- Default C3D10; C3D8I if a hex mesh is available.
- Quality gates: min Jacobian, max aspect ratio, element count sanity. Failure code M002.

### 6.6 core/deck.py

    build(study, variant, mesh, contacts) -> str
    add_material(deck, name, props, axis) -> None
    add_pretension(deck, bolt) -> None
    add_step(deck, loads, constraints) -> None
    add_outputs(deck) -> None

- Units: mm, N, MPa, tonne (consistent set).
- Steps: (1) pretension load, (2) lock pretension node, (3) external load; or a single step if no pretension.
- Contacts: *TIE or *CONTACT PAIR + *SURFACE INTERACTION + *FRICTION.
- Orthotropic: *ELASTIC, TYPE=ORTHO plus a local orientation per part.
- Buckling: optional *BUCKLE step after the static step.
- Pretension: *PRE-TENSION SECTION with a control node; load the node in step 1, fix it in step 2 so the preload is retained.

### 6.7 core/solve.py

    run(inp, workdir, timeout) -> SolveResult
    parse_frd(path) -> dict
    parse_dat(path) -> dict

- Locates ccx via FreeCAD's bundled binary; no user path.
- Environment: OMP_NUM_THREADS=1 (ccx is effectively single-threaded; parallelism comes from workers).
- Timeout kills the process group. Retries adjust contact stiffness and stabilization.
- Parses .frd (nodal results) and .dat (reactions, bolt forces).

### 6.8 core/extract.py

    max_stress(frd, nodeset, method, radius) -> float
    percentile_stress(frd, nodeset, p) -> float
    displacement(frd, node) -> ndarray
    rotation(frd, axis, refs) -> float
    reaction(frd, nodeset) -> ndarray
    bolt_force(dat, bolt) -> float
    mass(doc, parts, materials) -> float

- method: raw, hotspot, percentile.
- Rotation: signed angle change about the axis, projected onto the plane normal to it.
- Mass from CAD volume x density; cross-checked against mesh volume.

### 6.9 core/constraints.py

    evaluate(results, study) -> dict[str, float]
    margins(values, study) -> dict[str, float]
    feasible(margins) -> bool

Margin is normalized: g = (limit - value) / limit for less-is-better, sign-flipped for more-is-better. Hard constraints define feasibility; reported ones appear in the report.

### 6.10 core/doe.py, core/surrogate.py, core/optimize.py

    latin_hypercube(n, d, seed) -> ndarray
    fit_gp(X, y) -> GP                    # Matern 5/2, anisotropic, normalized
    cross_validate(gp, X, y, k) -> float
    nsga2(f, g, bounds, pop, gens, seed) -> Pareto
    expected_improvement(gp, best) -> callable
    verify(candidates) -> list[RunResult]

- GP hyperparameters by L-BFGS on marginal likelihood (numpy implementation; scipy if present).
- NSGA-II: SBX crossover, polynomial mutation, feasibility-first selection.
- Infill: batch of points maximizing constrained EI plus a max-min distance term for exploration.
- Verification: top-N Pareto candidates re-run with fine mesh and pretension.

### 6.11 core/report.py, core/vtk_export.py

    write_csv(runs, path)
    write_latex(study, runs, pareto, path)
    compile_pdf(tex, path) -> bool
    write_vtu(frd, path)
    write_pvd(entries, path)

- LaTeX template placeholders: <<TITLE>>, <<DATE>>, <<PARAM_TABLE>>, <<RESULTS_TABLE>>, <<PARETO_PLOT>>, <<BASELINE>>, <<OPTIMUM>>, <<MASS_TABLE>>, <<CONSTRAINT_TABLE>>.
- pdflatex -interaction=nonstopmode twice; fallback to Qt PDF if unavailable or failing.
- .vtu is XML UnstructuredGrid with point data (U, S) and cell data; .pvd references baseline, optimum, and K intermediates.

### 6.12 core/hardware.py

    probe() -> Hardware
    recommend(hw, model_size) -> Settings

- workers = clamp(min(cores - 1, floor(ram_gb / 4)), 1, 32).
- doe_samples = clamp(10 x active_variables, 40, 200).
- Runs a 1-variant pilot to estimate per-run time, then reports the projected campaign time.
- All values remain user-editable.

---

## 7. UI specification

Toolbar: Study - Parameters - Parts & Materials - Loads - Contacts - Constraints - Run - Results.

### 7.1 Study panel
Name, base document, units, working directory, seed. Save/load study.json.

### 7.2 Parameters
Table with columns: name, binding, type, min, max, step/values, unit, active/fixed, group.
- Add from model opens a picker listing spreadsheet aliases, sketch constraints, and numeric properties.
- A mini spreadsheet grid edits the underlying Spreadsheet directly; changes propagate to the table.
- Derived rows are expressions; they are validated on edit.
- Fixed parameters remain visible but greyed out.

### 7.3 Parts & materials
Tree of solids with role dropdown and material dropdown. Material dialog imports CSV, previews, assigns, and lets the user pick a cylindrical axis for orthotropic parts. Optional friction column shown if present.
Bolt role reveals preload mode (all / validation only) and preload value.

### 7.4 Loads
Pick button enters 3D selection; the chosen face/point is highlighted. Then Force (N) or Weight (kg), magnitude, direction (vector or picked edge), optional moment. Multiple load cases supported; each is tagged service or factored.

### 7.5 Contacts
Auto-detect runs the bootstrap. Table: part A, part B, type, friction, confidence, status.
- Low-confidence rows are yellow; click to highlight both faces.
- Override face lets the user pick a specific face pair.
- The part-pair graph is frozen after acceptance; per-variant resolution is automatic.
- Friction defaults come from the material CSV when present; otherwise a global default.

### 7.6 Constraints
Add constraint dialogs per kind. Stress: part + measure + radius + limit. Displacement: point pick + limit. Rotation: axis line pick + reference face + mode + limit. Buckling, bolt force, bearing as checkboxes with limits. Hard/reported toggle.

### 7.7 Run
Workers, DOE size, infill rounds, population, generations, pretension mode, element type, nonlinear on/off, buckling on/off, timeout.
- Hardware recommendation button fills the fields.
- Progress: completed/total, current stage, ETA, failure count.
- Cancel stops the pool and leaves a resumable database.

### 7.8 Results
- Run table (sortable), Pareto plot (mass vs stiffness), constraint margins.
- View in ParaView writes the .pvd and opens it if ParaView is found.
- Apply optimum writes the winning values into a copy, saves model_optimum.FCStd, and shows a before/after table.
- Export report writes CSV + LaTeX + PDF.

---

## 8. Optimization workflow

    1. Validate study and bindings.
    2. Pilot run at the baseline -> estimate runtime, verify pipeline.
    3. Generate N LHS samples; reject coupling violations.
    4. Order by space-filling path.
    5. Run the DOE across W workers; write each result to SQLite.
    6. Fit one GP per output; cross-validate.
    7. Run NSGA-II on the surrogates -> Pareto front.
    8. Select K candidates; verify with fine mesh + pretension.
    9. If surrogate error > tolerance, add verification points and refit (max 2 rounds).
    10. Choose the optimum (mass min, or knee point).
    11. Write optimum to a copy; export CSV, PDF, VTU/PVD.

### 8.1 NSGA-II details
- Population 96, generations 150, SBX eta=15, mutation eta=20, crossover 0.9.
- Constraints: feasibility-first; infeasible solutions ranked by total violation.
- Discrete variables handled as integer indices; categorical as enumerated.
- Seeded RNG for reproducibility.

### 8.2 Surrogate details
- Inputs normalized to [0,1]; outputs standardized.
- Matern 5/2 ARD kernel; noise 1e-6 (deterministic FEA).
- Hyperparameters by L-BFGS with 10 restarts.
- 5-fold CV; reject a surrogate with R2 < 0.8 and fall back to direct sampling in that region.

---

## 9. Failure taxonomy

| Code | Meaning | Action |
|---|---|---|
| G001 | Recompute failed | Skip variant, log parameter vector |
| G002 | Solid count changed | Skip; warn about topology instability |
| G003 | Invalid solid / zero volume | Skip |
| P001 | Binding missing | Abort study |
| P002 | Coupling violated | Reject sample before solve |
| M001 | Mesher failed | Retry with coarser size; then skip |
| M002 | Poor mesh quality | Retry; then skip |
| C001 | Contact unresolved | Skip; queue for review |
| C002 | Contact sanity check failed | Mark invalid |
| S001 | ccx non-convergence | Retry with softer contact; then skip |
| S002 | Timeout | Kill, mark, continue |
| S003 | Parse failure | Mark, keep raw files |

Every failure is stored with the parameter vector so the user can inspect it.

---

## 10. Outputs

    study_dir/
    +-- study.json
    +-- study.db
    +-- materials.csv
    +-- model_optimum.FCStd
    +-- runs/
    |   +-- 0001/
    |       +-- variant.json
    |       +-- model.FCStd
    |       +-- mesh.msh
    |       +-- job.inp
    |       +-- job.frd
    |       +-- job.dat
    |       +-- job.vtu
    |       +-- result.json
    +-- results.csv
    +-- report.tex
    +-- report.pdf
    +-- optimum.pvd

results.csv columns: run_id, status, every parameter, mass, max stress per part, displacement, rotation, bolt force, buckling factor, achieved FOS, wall time, failure code.

result.json adds solver versions, mesh hash, and timings.

---

## 11. Validation and testing

### 11.1 Unit tests
- LHS uniformity (chi-square), bounds, reproducibility.
- GP recovery of analytic functions (Rosenbrock, 2D quadratic) within 1%.
- NSGA-II on ZDT1 -> known Pareto front.
- FRD parser against a reference file; VTU writer validated by re-reading XML.
- Parameter encode/decode round-trip, including discrete and categorical.

### 11.2 Integration tests
- Cantilever tube vs Euler-Bernoulli: <2% deflection, <5% stress.
- Plate with hole vs Peterson Kt: <10%.
- Bonded lap joint vs analytical shear.
- Pretension bolt vs bolt force equilibrium.

### 11.3 Golden model
A small study with fixed seed, 10 runs, stored expected results. Any change to meshing, deck, or extraction must reproduce within 2%.

### 11.4 Acceptance criteria
- No source document modification.
- Deterministic results across two runs with the same seed.
- Resume works after cancel.
- Report compiles with and without LaTeX.
- A study runs unattended for 8 hours without memory growth.

---

## 12. Build sequence, test gates, and result interpretation

Build in eight segments. Each segment ends at a gate; do not start the next segment until the gate passes. Tests are cumulative: a later segment re-runs the earlier gates. This prevents the classic failure where the UI is finished but the physics was never validated.

The order is chosen so that each segment is independently useful: the
runner proves the physics pipeline, the contact gate proves unattended
contact handling, the worker pool proves throughput, the optimizer gate
proves the optimizer and the outputs gate proves the deliverables. These
gates form the Foundation of the roadmap (section 12.5); later work is
tracked as F-xx roadmap items.

### 12.1 Test levels and harness

Four levels, run at different cadences:

| Level | Scope | When | Runtime target |
|---|---|---|---|
| Unit | Numerics, parsers, encoding, schemas | Every commit | < 30 s |
| Integration | One segment end-to-end on a fixture | At each gate | 2-15 min |
| Golden | Fixed study, fixed seed, stored expected results | Every commit and nightly | 5-20 min |
| Acceptance | Full campaign, report, packaging | Before release | 1-8 h |

Harness:

    tests/run_tests.py --unit
    tests/run_tests.py --integration
    tests/run_tests.py --golden
    tests/run_tests.py --acceptance
    tests/run_tests.py --all

- Run under FreeCAD's interpreter: freecadcmd tests/run_tests.py --unit.
- Headless CI uses xvfb-run for any test that touches Qt, and OSMesa for rendering.
- Fixtures live in tests/fixtures/<name>/ with model.FCStd, job.json, expected.json, and tolerances.
- Every test writes test_report.json with status, measured value, expected value, tolerance, and duration.
- Tests must be runnable on a clean machine with no network and no user configuration.

### 12.2 Segments and gates

#### Gate: Skeleton, packaging, hardware probe

**Build.** Addon folder, package.xml, Init.py/InitGui.py, toolbar with empty commands, logging, config directory, SQLite schema, hardware probe.

**Gate.** FreeCAD starts with the workbench installed; freecadcmd imports every core module; the hardware probe returns cores, RAM, and a worker recommendation.

**Run.**

    freecadcmd tests/smoke_import.py
    freecadcmd tests/test_hardware.py

**Pass.** No import errors, no missing icons, toolbar visible, probe values sane on the target machine.

**If it fails.** Check the Mod path, package.xml version, and Python version. Do not proceed to the runner gate with a broken import path.

#### Gate: Headless single-variant runner

**Build.** Copy document, write parameters, recompute, geometry gate, mesh, deck, solve, parse, result.json. No UI.

**Gate.** Cantilever tube reproduces the analytical deflection and stress; the joint baseline reproduces the hand calculation.

**Run.**

    freecadcmd worker.py tests/fixtures/cantilever/job.json
    freecadcmd worker.py tests/fixtures/plate_hole/job.json
    freecadcmd worker.py tests/fixtures/joint_baseline/job.json

**Pass.**
- Cantilever deflection within 2% of PL^3/(3EI); stress within 5%.
- Plate-with-hole Kt within 10% of Peterson.
- Joint outer-bolt force within 10% of 20.2 kN; peak stress within 10% of the hand calc.
- Reaction force and moment balance the applied load within 0.5%.
- result.json is deterministic across two runs.

**If it fails.** Check units first (mm-N-MPa-tonne), then load application, then mesh convergence. A 1000x error is almost always units; a 2x error is usually a missing factor or a constrained face in the wrong place.

#### Gate: Model introspection and UI selection

**Build.** Parameter enumeration, parts tree, roles, material CSV import, mouse face/point picking, load dialog, study save/load.

**Gate.** A study can be authored entirely through the UI on a model the developer did not write.

**Run.** Manual checklist plus:

    freecadcmd tests/test_parameter_enumeration.py
    freecadcmd tests/test_material_import.py
    freecadcmd tests/test_study_roundtrip.py

**Pass.**
- All spreadsheet aliases and named sketch constraints are listed.
- Fixed parameters remain untouched.
- Material CSV imports isotropic and orthotropic rows; optional friction is read.
- A face picked in the UI is the same face used by the worker.
- study.json saves and reloads without loss.

**If it fails.** Suspect stale subshape references. Re-pick the face; if it resolves differently after a recompute, the topology is not stable enough and the model needs simplifying.

#### Gate: Contacts and the auto-bootstrap

**Build.** B-rep bootstrap, confidence scoring, review dialog, part-pair graph, mesh-proximity resolver, post-solve contact checks.

**Gate.** Auto-detection proposes the correct graph on three unrelated models; a deliberately wrong face assignment is caught; a variant with moved geometry still resolves.

**Run.**

    freecadcmd tests/test_contact_bootstrap.py
    freecadcmd tests/test_contact_injection.py
    freecadcmd tests/test_contact_resolution.py

**Pass.**
- Expected pairs found on all fixtures; no false pair above the confidence threshold.
- Injecting a 2 mm face offset produces a low-confidence flag, not a silent wrong pair.
- Contact resultant within 2% of the applied load.
- Maximum penetration below 0.05 mm or 1% of element size.
- A batch of 10 variants resolves without human input.

**If it fails.** Check master/slave assignment first, then tolerance. If the resultant is wrong, a pair is missing or a tie is acting as a contact.

#### Gate: DOE, worker pool, and database

**Build.** Parameter space, LHS, space-filling order, job queue, worker pool, SQLite, resume, failure taxonomy.

**Gate.** 50 variants run unattended overnight on a cheap model with a low failure rate, and the campaign resumes after a kill.

**Run.**

    freecadcmd run_study.py --study tests/fixtures/study_small/study.json --workers 8
    freecadcmd run_study.py --study tests/fixtures/study_small/study.json --workers 8 --resume

**Pass.**
- Failure rate below 10%, with every failure categorized by code.
- Throughput scales with workers up to the core count.
- No memory growth over 8 hours.
- Killing the process mid-run and resuming loses at most the in-flight variants.
- Duplicate or missing parameter sets: zero.

**If it fails.** Check worker isolation first: a worker that opens the user's file instead of a copy will corrupt state. Then check disk space and ccx timeouts.

#### Gate: Surrogate and optimizer

**Build.** GP fitting, cross-validation, NSGA-II, infill, candidate verification, Pareto extraction.

**Gate.** Known analytic problems are solved correctly, and the surrogate is accurate enough to be trusted on a real study.

**Run.**

    freecadcmd tests/test_lhs.py
    freecadcmd tests/test_kriging.py
    freecadcmd tests/test_nsga2.py
    freecadcmd run_study.py --study tests/fixtures/study_small/study.json --optimize

**Pass.**
- LHS passes a uniformity test; bounds and seed reproduce.
- GP recovers Rosenbrock and a 2D quadratic within 1%.
- NSGA-II on ZDT1 converges to the known front within tolerance.
- Surrogate R2 above 0.9 on held-out FEA runs; 0.8-0.9 acceptable with verification; below 0.8 rejected.
- The chosen optimum, re-run with full FEA, satisfies every hard constraint.
- Pareto front has at least five distinct points and a visible knee.

**If it fails.** Low R2 usually means a discontinuity in the response, most often a contact state change. Add samples around the transition, split the domain, or switch that region to direct sampling.

#### Gate: Outputs and report

**Build.** CSV, LaTeX template, PDF compile, VTU/PVD export, apply-optimum-to-copy, figure placeholders.

**Gate.** A complete study produces a PDF and a ParaView collection that a second person can read without the developer present.

**Run.**

    freecadcmd run_study.py --study tests/fixtures/study_small/study.json --export
    pdflatex -interaction=nonstopmode report.tex
    pdflatex -interaction=nonstopmode report.tex
    paraview optimum.pvd

**Pass.**
- PDF compiles with zero errors, with and without LaTeX installed (Qt fallback).
- CSV contains every parameter and every constraint for every run.
- PVD opens in ParaView with baseline, optimum, and intermediates in order.
- model_optimum.FCStd contains the winning values; the source file is byte-identical to before.
- Figures use the same camera and colour range for baseline and optimum.

**If it fails.** LaTeX errors are usually unescaped underscores in part names; sanitize labels at the template boundary. A missing PVD entry is usually a run that was filtered out of the retained set.

#### Gate: Hardening and release

**Build.** Retry logic, failure messages, logging, documentation, installer, version pinning.

**Gate.** The acceptance suite passes on a clean machine, and an 8-hour soak completes without intervention.

**Run.**

    freecadcmd tests/run_tests.py --all
    freecadcmd tests/soak.py --hours 8

**Pass.**
- All unit, integration, and golden tests green.
- Determinism: two identical campaigns produce identical result hashes.
- No unhandled exception in the logs.
- Install and uninstall leave no orphan files.
- A new user can run the sample study from the documentation alone.

### 12.3 How to interpret the results

Three questions, in order: is the solve trustworthy, is the design feasible, and is the optimum meaningful.

#### Is the solve trustworthy?

| Metric | Good | Marginal | Investigate |
|---|---|---|---|
| Reaction vs applied load | < 0.5% | 0.5-2% | > 2% |
| Mesh convergence between levels | < 5% | 5-10% | > 10% |
| Contact resultant vs applied | < 2% | 2-5% | > 5% |
| Maximum penetration | < 0.05 mm | 0.05-0.2 mm | > 0.2 mm |
| Energy error (ccx) | < 1% | 1-5% | > 5% |
| Deterministic repeat | identical | within 1e-6 | any visible change |

If any trust metric fails, stop. A beautiful Pareto front built on an untrustworthy solve is worse than no result.

#### Is the design feasible?

For each hard constraint, read the normalized margin g = (limit - value)/limit:

- g > 0.1: comfortable.
- 0 < g < 0.1: feasible but tight; check sensitivity to mesh and material scatter.
- g < 0: infeasible; the optimizer should have rejected it, so a bug or a surrogate error exists.

Report achieved FOS = yield / sigma_service alongside the target. A design that "passes" at exactly 4.0 with no margin is a design that fails on the first real boat.

#### Is the optimum meaningful?

- If the optimum sits on a variable bound, the bound is driving the answer, not the physics. Widen the range or fix the bound deliberately.
- If several variables sit at bounds simultaneously, the mass objective is probably dominated by one term; check the mass breakdown.
- If the Pareto front is a single point, one constraint is active everywhere; the problem is over-constrained.
- If the knee point is unstable between infill rounds, the surrogate is noisy; add samples before trusting it.
- If the optimum is lighter but much less stiff, check whether stiffness is a hard constraint or only reported.

#### Common failure signatures

| Symptom | Likely cause | Check |
|---|---|---|
| Stress rises without bound as mesh refines | Singularity at a corner or contact edge | Use hotspot or percentile stress |
| Stress low, deflection high | Missed contact or tie | Contact graph and resultant |
| Deflection too low | Over-stiff tie or wrong E | Tie stiffness, material axis |
| Bolt force zero | Pretension section not applied | Step sequence and control node |
| Divergence at step 1 | Rigid-body motion | Boundary conditions |
| Divergence at load step | Contact chattering | Contact stiffness, stabilization |
| Mass mismatch CAD vs mesh | Density units or ignored part | CSV units, part roles |
| Surrogate R2 low | Contact state discontinuity | Add samples near transition |
| Optimizer picks minimum bound | Constraint inactive or missing | Constraint wiring |
| Report figure blank | Renderer backend unavailable | Render log and fallback |

### 12.4 Test data discipline

- Never update an expected value to make a test pass. If the number changed, either the physics changed or the test is wrong; document which.
- Every tolerance has a reason. "2%" comes from mesh and material uncertainty, not from convenience.
- Keep one golden model per major feature: cantilever (linear), plate-with-hole (stress concentration), two-block (contact), joint (bolted pretension), small study (campaign).
- Golden results are versioned with the solver version. A CalculiX upgrade is allowed to change them, with a note.

### 12.5 Roadmap

| Roadmap item | Deliverable | Gate |
|---|---|---|
| Foundation (done 2026-11-03) | Addon, headless runner, model introspection, contacts, DOE/worker pool/database, surrogate and optimizer, outputs and report, hardening and release | Every gate of section 12.2 passed; release package verified |
| F-01 (done 2026-11-11) | Run tab chain (pilot, optimize, export, report) and Apply optimum | Operator GUI checks passed |
| F-02 (done 2026-11-17) | Mesh element size and order control | Operator GUI checks passed |
| F-03 | Mesh convergence check (Convergence mode, per-part FOS) | Richardson/GCI verdicts; operator GUI check |
| F-04 (current) | Offload solving: Docker package, SSH, Slurm later | Remote solve and import round trip |
| B-007 (done) | Smoothed stress check (M1/M2, per-part limits) | Governing part converged on the bent joint |

The Foundation took 12-15 weeks for one experienced developer, including the test harness. The harness is not optional overhead; it is what makes the later segments cheap.

---

## 13. Risks

| Risk | Mitigation |
|---|---|
| FreeCAD API changes | Thin adapter layer; pin tested versions in package.xml |
| Contact non-convergence | Soft contact, stabilization, retries, tie fallback for screening |
| No native pretension | Deck injection; verify against a hand-calculated bolt force |
| Topological naming | Part-pair graph + mesh proximity; no persistent face IDs |
| Orthotropic axis errors | Visual axis preview; isotropic fallback with warning |
| LaTeX missing | Qt PDF fallback |
| Long runtimes | Worker pool; space-filling order; mesh morphing in v2 |
| Surrogate inaccuracy | CV gate; verification runs; infill rounds |
| User misconfiguration | Pre-flight validation with actionable messages |

---

## 14. Future additions

### 14.1 Mesh and result image renderer

**Purpose.** Generate publication-quality figures for the PDF report: mesh, boundary conditions, deformed shape, stress contours, and baseline-vs-optimum comparisons. Runs headless, deterministic, with no GUI and no mandatory new dependency.

**Figure set.**
- Fig 1: mesh overview, shaded with element edges, per-part colours, optional quality colouring (Jacobian or aspect ratio).
- Fig 2: model setup, loads and boundary conditions with arrows, contact pairs highlighted, part labels.
- Fig 3: baseline von Mises contour on the deformed shape.
- Fig 4: optimum von Mises contour on the deformed shape.
- Fig 5: comparison plate, baseline and optimum side by side, identical camera and colour scale.
- Fig 6: contact pressure or contact status (open/closed/sliding), optional section view through a bolt.
- Fig 7 (optional): displacement magnitude or vector plot.

**Requirements.**
- R1 Headless: works under freecadcmd with no DISPLAY.
- R2 Deterministic: fixed camera, lights, resolution, colour map, and scalar range.
- R3 Comparability: every run in a study uses the same camera and the same global colour range, so images can be compared and differenced.
- R4 Tiered backends: no hard dependency; degrade gracefully.
- R5 Output: PNG at 300 dpi to study_dir/figures/, named runid_field.png.
- R6 Report integration: LaTeX placeholders resolve to figure paths with captions.
- R7 Budget: under 5 s per 1080p image on the VTK backend.
- R8 Failure: if no backend is available, write a placeholder image and a warning; the PDF must still compile.

**Architecture.**

    core/render.py
      Renderer (interface)
        .mesh(mesh, style) -> Image
        .result(frd, field, style) -> Image
        .compose(images, layout) -> Image
      VtkRenderer        # preferred: VTK offscreen, OSMesa/EGL without a GPU
      ParaviewRenderer   # pvbatch --force-offscreen-rendering with generated script
      SoftwareRenderer   # numpy z-buffer rasteriser, no dependencies

    core/camera.py
      fit(bbox) -> Camera
      preset(name) -> Camera        # iso, front, top, left, section
      to_json(camera) / from_json()

    core/figure_style.py
      colormap, range policy, edges, background, deformed scale, labels

- Data source: mesh from mesh.msh or the generated .vtu; results from the already-parsed .frd, so no second parser is introduced.
- VTK backend: vtkRenderWindow with SetOffScreenRendering(1); if no GPU/display, use OSMesa or EGL. FreeCAD's FEM post-processing already uses VTK, so the module is often importable.
- ParaView backend: generate a pvpython script that loads the .vtu, applies the stored camera and range, and writes PNG; invoke pvbatch if found.
- Software backend: project triangles with the camera matrix, z-buffer, flat or Gouraud shading, contour colours from the FRD nodal values, no anti-aliasing. Slower (10-30 s) but dependency-free.

**Camera and colour policy.**
- Compute the assembly bounding box once per study; fit an isometric camera with a 10% margin.
- Store the camera in study.json under render.camera; reuse for every run.
- Colour range: fixed from the baseline run, or global min/max across baseline and optimum. Never auto-fit per image, or comparisons become meaningless.
- Deformed scale: auto (5% of bbox diagonal), fixed, or true scale; always annotate the scale factor on the image.
- Colourbar: rendered into the image with field name, units, and fixed ticks; optional separate SVG for LaTeX.

**Report integration.**
- LaTeX placeholders: <<FIG_MESH>>, <<FIG_SETUP>>, <<FIG_BASELINE>>, <<FIG_OPTIMUM>>, <<FIG_COMPARE>>, <<FIG_CONTACT>>, <<FIG_DISPLACEMENT>>.
- Each resolves to a figure environment with a caption and label.
- If a figure is missing, the template substitutes a framed "figure unavailable" box rather than failing the build.

**Configuration.**

    "render": {
      "backend": "auto",
      "resolution": [1920, 1080],
      "dpi": 300,
      "background": "white",
      "colormap": "viridis",
      "show_edges": true,
      "deformed_scale": "auto",
      "camera": "iso",
      "section": null
    }

- backend: auto (VTK, then ParaView, then software), or an explicit choice.
- section: optional point and normal for a clipping plane; used for bolt and contact views.

**Determinism and testing.**
- Render the same run twice and compare pixel hashes; the VTK/OSMesa and software backends must be bit-identical. GPU backends may differ slightly; use a perceptual diff threshold.
- Golden images for the cantilever-tube and joint cases, checked in CI with xvfb or OSMesa.
- Verify camera and colour range are identical across baseline and optimum.
- Verify the PDF compiles with all figures and with all figures missing.

**Performance.**
- VTK: 2-5 s per 1080p image.
- ParaView: 5-15 s including startup.
- Software: 10-30 s; acceptable for a handful of report figures, not for every run.
- Render only retained runs (baseline, optimum, Pareto candidates, requested intermediates).

**Dependencies.**
- No new mandatory package. VTK and ParaView are optional accelerators, detected at runtime.
- If neither is present, the software backend keeps the feature working.

**Acceptance criteria.**
- All figures are produced by freecadcmd on a machine with no display.
- Baseline and optimum share camera and colour range exactly.
- The PDF contains the figures with captions and no LaTeX errors.
- A missing backend produces placeholders and a warning, not a failed report.
- Rendering a 6-figure report adds less than 30 s to the total wall time.

**Effort.** 1-2 weeks for the VTK and software backends plus LaTeX integration; add 1 week for the ParaView backend and section views.

### 14.2 Other deferred items
- Mesh morphing (node-preserving parameter changes).
- Fatigue and bolt slip checks.
- Multiple load-case combinations and envelopes.
- Remote/cloud worker pool.
- Topology optimization.
- Scripted/headless study authoring API.

---

## 15. Open decisions (non-blocking)
- Product name (OptiFEM is a working title).
- Whether to ship a sample materials CSV or require the user's.
- Default deflection limit (user-set per study; no global default).
- Default renderer backend order and default figure style (colormap, background).
