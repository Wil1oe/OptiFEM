# OptiFEM

**Parametric FEA design optimization for FreeCAD.** OptiFEM is a FreeCAD workbench that turns a parametric CAD model into an optimization study. You pick the dimensions that may change. OptiFEM then simulates many design variants with CalculiX, finds the lightest design that meets your stress, safety-factor and deflection limits, checks it with a full simulation, and writes the result back into your model with a report.

It was built for the **aQuafoil** design team at Queen's University to size a bent bamboo frame joint, but it works with any parametric FreeCAD model.

![Optimized bamboo joint](docs/images/01_design_full_iso.png)

## What it does

1. **Set up in FreeCAD.** Choose parameters (sketch constraints or spreadsheet cells) and their ranges. Assign materials, loads, supports and contacts between parts with the mouse.
2. **Sample the design space.** A Latin-hypercube DOE meshes each variant with gmsh and solves it with CalculiX, in parallel, with every attempt stored in SQLite so a run can be stopped and resumed.
3. **Optimize.** Gaussian-process surrogates and an NSGA-II multi-objective optimizer search the space, or the best DOE design is picked directly when contacts make surrogates unreliable.
4. **Verify.** The chosen design is re-solved on a finer mesh, and an optional mesh-convergence study (Richardson extrapolation and GCI) checks that the answer doesn't depend on the mesh.
5. **Report and apply.** OptiFEM exports CSV, VTU/PVD and a copy of the optimum model, and builds a PDF report with headless ParaView figures. **Apply optimum** writes the new dimensions into the live model, with undo.

## Highlights

- **Smoothed stress constraint.** Bonded and fixed edges in an FE model create stress singularities that grow with every mesh refinement. OptiFEM judges each part by its peak stress *away from* those singular edges, against that part's own yield strength divided by a target safety factor. Raw peaks are still reported.
- **Mesh convergence built in.** Three-level Richardson/GCI study with per-part quantities and singularity detection.
- **Offload solving.** Run a study on this machine, on a remote Docker host over SSH, or package it for a **Slurm** cluster (Apptainer, job arrays with resume of only the missing tasks). Results import back with one click.
- **Memory guard.** Every solve is sized against measured peak memory and the container or cgroup limit, so a large quadratic mesh can't exhaust the machine.
- **Bonded and bolted joints.** Automatic contact detection, tied interfaces, and bolt pretension (split-and-MPC solid bolts or beam bolts).
- **Orthotropic materials.** CalculiX engineering-constant cards with per-part fibre orientation, e.g. for bamboo.
- **Tested.** About 2,100 automated tests (unit, integration, golden-result and acceptance), including an 8-hour soak run with 15,450 variants and no failures.

## Case study: aQuafoil bent bamboo joint

The joint links two bamboo tubes at a bend, using aluminium side plates, wooden plugs and steel bolt sleeves. Four parameters were optimized: bamboo outer diameter, bamboo wall thickness, side-plate thickness and side-plate angle. The load case was 1,000 N at the free end, with limits of 50 mm deflection and yield / 2 on every part.

| | Baseline | Optimum |
|---|---|---|
| Mass | 7.04 kg | **4.85 kg (−31 %)** |
| Minimum safety factor | 1.86 (fails FOS 2) | **2.03** |
| Tip deflection | 25.9 mm | 32.3 mm (limit 50) |

The optimum's mass, safety factor and deflection change by less than 0.1 % across three quadratic mesh refinements (9, 7.2 and 5.76 mm).

| Stress at the joint (von Mises, MPa) | Deflection under load (true scale) |
|---|---|
| ![Stress](docs/images/05_stress_joint_closeup.png) | ![Deflection](docs/images/08_displacement_side.png) |

| Design space: 24 simulated designs | Mesh convergence of the safety factor |
|---|---|
| ![Design space](docs/images/09_design_space.png) | ![Convergence](docs/images/10_convergence_min_fos.png) |

## Requirements

- Linux (developed and tested on Ubuntu with the FreeCAD **1.1.4 snap**)
- FreeCAD 1.1.x, CalculiX `ccx` 2.21, gmsh 4.12 or later
- Python 3.11 or later with numpy (FreeCAD's embedded Python is used by default)
- Optional: ParaView (`pvbatch`) for report figures, and a LaTeX install for the PDF. `install.sh` can install both into the addon's own data folder.
- Optional for offloading: Docker on a remote host, or Apptainer on a Slurm cluster

## Install

```bash
git clone https://github.com/Wil1oe/OptiFEM.git
cd OptiFEM
bash install.sh            # installs the addon into FreeCAD; options are listed at the top of install.sh
```

Restart FreeCAD and pick **OptiFEM** from the workbench list.

## Use

In FreeCAD: open your model, use the OptiFEM toolbar to define parameters, parts, loads and limits, then press **Run study to report** on the toolbar. It shows the plan, cost and memory check, then runs the whole chain.

Headless, from the repository:

```bash
./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json --samples 4 --workdir runs/sample
./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json --export --workdir runs/sample --export-dir runs/sample/export
./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json --report --export-dir runs/sample/export --report-dir runs/sample/report
```

**Sample study:** [`examples/sample-study/`](examples/sample-study/) is a small bolted bracket that uses every setting: all parameter types, an orthotropic tube, fixed, force and weight loads, a pretensioned bolt, tie and frictional contacts, per-part stress limits and the surrogate optimizer. Open `sample-model.FCStd` in FreeCAD, or run it headless:

```bash
./runner/optifem-run run_study.py --study examples/sample-study/study.json --samples 16 --workers 2 --workdir examples/sample-study/run
```

See [RUN.md](RUN.md) for the full manual: the GUI, the CLI, mesh convergence, offloading over SSH and Slurm, and bolt pretension. Shorter guides are in [docs/](docs/).

## Status and roadmap

The whole pipeline works end to end and was used for the case study above. What is still left (Slurm on a real cluster, an orthotropic failure criterion, multi-bolt joints, four known bugs) is listed in [ROADMAP.md](ROADMAP.md).

## Tests

```bash
python3 tests/run_tests.py --unit              # fast, no FreeCAD needed
./runner/optifem-run tests/run_tests.py --all  # unit, integration, golden and acceptance inside FreeCAD
```

## Repository layout

| Path | What |
|---|---|
| `Mod/OptiFEM/` | The FreeCAD workbench: `core/` (study, mesh, deck, solver, extraction, optimizer, offload), `ui/`, `commands/`, `libs/` (LHS, kriging, NSGA-II, FRD/VTU readers), `cli/` |
| `run_study.py`, `worker.py` | Headless entry points |
| `runner/` | Launcher that runs scripts with FreeCAD's Python |
| `examples/` | A sample model and study that shows every setting |
| `tests/` | Unit, integration, golden and acceptance suites with fixtures |
| `tools/` | Release builder, offload image tooling, diagnostics |
| `docs/` | Quick start, CLI, Run tab and versions guides; images |
| `SPECIFICATION.md`, `TEST-PLAN.md` | Original design specification and test plan |

## License

OptiFEM is free software, licensed under the [GNU Lesser General Public License v3.0 or later](LICENSE), the same family of license as FreeCAD.
