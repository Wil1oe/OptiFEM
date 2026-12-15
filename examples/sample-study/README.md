# Sample study

A small bolted bracket that uses every OptiFEM study setting. Open it to see what
each tab looks like when filled in, or use it as a template for your own model.

| file | what it is |
| --- | --- |
| `sample-model.FCStd` | the FreeCAD model: 5 PartDesign bodies driven by the spreadsheet `Params` |
| `build_model.py` | rebuilds `sample-model.FCStd` from scratch (`freecad.cmd -c "exec(open('build_model.py').read())"`) |
| `study.json` | the study: parameters, parts, materials, loads, bolt, contacts, mesh and limits |
| `materials.csv` | the study's materials table (isotropic and orthotropic rows) |
| `study-ui-settings.json` | the Run tab settings (samples, workers, mode, selection, workdir) |

## The model

```
            ↑ 400 N side load + 5 kg mass on the top face
           ┌┴┐
           │ │  Tube (orthotropic, axis 1 along the tube)
           │ │
           │▓│  Plug (hardwood, bonded inside the tube)
  ═╦═══════╧═╧══  Clamp_Plate (aluminium)
  ═╩════════════  Base_Plate (aluminium, bottom face fixed)
   Bolt (M10, role bolt, 20.2 kN preload)
```

## Settings in the study, one per feature

**Parameters** (all bound to cells of the `Params` spreadsheet):

| parameter | type | setting shown |
| --- | --- | --- |
| `Tube_OD` | continuous | 30 to 50 mm, step 2 |
| `Tube_Wall` | integer | 2 to 6 mm, step 1 |
| `Plate_Width` | discrete | 60, 70, 80 or 90 mm |
| `Tube_Offset` | continuous | 10 to 30 mm, step 5 |
| `Plug_Length` | continuous, **inactive** | has a range but is switched off, so it stays at 40 mm |
| `Plate_Thickness`, `Tube_Length` | **fixed** (no range) | held at the model value |
| `Plug_D` | **derived** | `Tube_OD - 2 * Tube_Wall`, follows the other two |

**Parts and materials:**

- Plates: aluminium (isotropic).
- Plug: hardwood (isotropic), role `plug`.
- Bolt: stainless steel (isotropic), role `bolt`, preload mode `all`, 20 200 N.
- Tube: an **orthotropic** material with `material_axis: cylinder_axis`, so its fibre direction follows the tube axis.

**Loads:**

- a **fixed** support (the base plate's bottom face);
- a **force** (400 N sideways on the tube's top face);
- a **weight** (5 kg on the same face).

All three target faces by plane, so they resolve without the GUI.

**Bolt pretension** (Constraints & Limits tab): left switched off. The bolt's
preload is set on its part row instead. To try the solid-bolt pretension, tick the
group box and use a solid bolt on `Bolt`, for example 30 N·m of torque (15 kN).

**Contacts:**

- one **tie** pair (plate on plate, accepted). A frictional contact here (`"type": "contact"`, `"friction": 0.35`) can be used instead, but on this model it did not get through the first load increment within the 15-minute timeout;
- five more **tie** pairs (the bolt to both plates; the tube, the plug and the plate to each other).

**Mesh:** 3 mm, second order. The verify mesh is derived from it.

**Optimization:**

- Selection: GP surrogate + NSGA-II.
- Stress: raw peak von Mises, judged per part against yield / FOS 2 (22.5 MPa for the tube and plug). Switch the measure to *Peak away from edges* for the smoothed stress M1.
- Displacement limit: 3.75 mm.
- 2 infill rounds; at least 3 Pareto points.

**Run tab:** Optimize mode, Run study to report (full chain), 16 samples, 2 workers × 2 threads, seed 1, 15 min timeout per sample, work folder `run/`.

## Run it

From the repository root:

```bash
bash runner/optifem-run run_study.py --study examples/sample-study/study.json \
    --samples 16 --workers 2 --workdir examples/sample-study/run
```

Or open `sample-model.FCStd` in FreeCAD, switch to the OptiFEM workbench and load
`study.json` from the study panel.
