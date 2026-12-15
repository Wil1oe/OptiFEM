# OptiFEM S2 UI smoke checklist (v21)

Run on FreeCAD 1.1.1 with the addon installed (`bash install-s2.sh`).

Generate the fixtures once (snap build; use `freecadcmd` on a classic install):

    freecad.cmd -c "import runpy; runpy.run_path('tests/fixtures/generate_ui_fixture.py', run_name='__main__')"

Fixtures: `model.FCStd` (Plate + Bolt + Params alias `wall` + constraint `boss_dia`), `other.FCStd`, `study.json` (fixed `wall`, Bolt preload 20200).

Mark each line pass or fail; attach this file with the FreeCAD version. GUI smoke is
manual_required, so it is never claimed automatically.

## Toolbar and tabbed dock

- [ ] Workbench loads with no traceback.
- [ ] Toolbar: Study, Parameters, one **Parts & Materials** (ampersand visible).
- [ ] Each entry opens the dock on its tab; at 1080p all three are reachable and scroll.

## Study panel

- [ ] Name, base document, working directory, seed editable; units mm/N/MPa/kg.
- [ ] Empty name blocks Save with an inline error; negative seed saves/reloads.
- [ ] Load study.json: ui_smoke, seed -3.

## Parameters panel

- [ ] Auto-populates alias `wall` and constraint `boss_dia`.
- [ ] After loading study.json, the `wall` row shows **Fixed checked**, is greyed, and rejects edits; it stays fixed after switching documents and back.
- [ ] Columns auto-fit their widest cell/header (cap 260 px) with horizontal scroll; no clipped headers.
- [ ] Changing Type updates Step/Values immediately and pre-fills blanks: continuous 0/1/0.1, discrete [0, 1, 2], integer 0/1. Existing values are untouched.
- [ ] Mini spreadsheet shows Params / B1 / wall / 8; hint fully visible.
- [ ] Editing Value to 16 updates the grid and the Value column.
- [ ] Add-derived popup is wide enough to read "wall — spreadsheet Params.B1" and "boss_dia — sketch constraint Sketch[1]"; picking one inserts only the clean name.
- [ ] Empty expression keeps focus and shows "Expression is required."

## Parts & materials

- [ ] Tree auto-lists Plate and Bolt; columns fit role/material labels (cap 260 px).
- [ ] Materials button reads "Materials (select a part)", is disabled until a row is selected, then reads "Materials…".
- [ ] Assigning isotropic.csv updates the table and shows friction 0.25; orthotropic enables the axis choice.
- [ ] Role dropdown persists; preload cells editable only for bolt rows.

## Loads tab (v15)

- [ ] Loads appears in the toolbar and as the fourth tab.
- [ ] Pick face/point takes the 3D selection, highlights it, and shows `Part.FaceN` or `Part.VertexN`.
- [ ] Add force stores N, direction vector or edge, optional moment, and service/factored tag.
- [ ] Add weight stores kg and rejects an empty part or zero mass.
- [ ] Rows show id, type, part, target, magnitude, unit, direction/edge, moment, tag.
- [ ] Save study.json, reload: all load cases and their references return unchanged.

## Parts enumeration (v16)

Generate the PartDesign fixture once:

    freecad.cmd -c "import runpy; runpy.run_path('tests/fixtures/generate_partdesign_fixture.py', run_name='__main__')"

- [ ] Open `tests/fixtures/s2_ui/partdesign.FCStd`: Parts & Materials lists **Body only**, not Body + Pad.
- [ ] A raw `Part::Cylinder` or `Part::Box` model still lists one row per primitive.
- [ ] A model with an `App::Part` container lists the contained solids once, not the container plus children.
- [ ] Role and material set on the Body row persist through study.json save/load.

## v17 fixes

- [ ] Pick face/point on a fresh selection: no Selection.cpp message; the pick highlights and is used once.
- [ ] Add force/weight disabled until picked; after adding, cleared and disabled again.
- [ ] Parameters "Add to spreadsheet" creates/reuses a sheet, writes a unique alias, and persists after save/load.
- [ ] Empty Base document auto-fills from the active document on first open; a typed value is never replaced.

- [ ] Study tab: **Browse…** next to Working directory opens a directory picker; choosing a folder writes its absolute path, Cancel leaves it unchanged, and a non-directory path shows an inline error. The field stays editable and the value survives save/load.

## v18 fixes

- [ ] Study tab with an empty/placeholder Base document fills it from the active document; a typed value stays.
- [ ] Add to spreadsheet rebinds the row in place: no duplicate row appears after refresh, and editing the value updates the property/constraint after recompute.
- [ ] Pick opens the picker; after selecting in the 3D view, Use selection highlights it, closes the picker, and enables Add force/Add weight; adding clears and disables them again.

## v19 fixes

- [ ] Study tab shows the loaded base_document (for example test.FCStd) instead of model.FCStd; with no saved value it fills from the active document and updates on document change, never overwriting a typed value.
- [ ] Promoting Diameter once leaves a single row and one study.json entry (spreadsheet), not constraint + spreadsheet.
- [ ] Picking a face/vertex inside a PartDesign Body stores Body (not Pad) and the reference resolves after recompute and reload.

## v20 changes

- [ ] Load dialogs have a Name field; the table shows Case, Name, ... and an unnamed case shows its LC id.
- [ ] Editing a parameter/load/part triggers autosave within ~1 s; the status shows "Saved HH:MM:SS".
- [ ] Clearing the study name stops autosave with an inline error; the existing study.json is unchanged.
- [ ] Working directory "." saves as the base document's folder, not the process cwd.
- [ ] After assigning roles/materials, study.json contains non-empty parts with role/material/axis.

## v21 model-folder workflow

- [ ] Opening a saved .FCStd sets Working directory to its folder (absolute) when the field was empty or "."; a typed path stays.
- [ ] A matching study.json in that folder loads automatically with a status message; a mismatched base_document is skipped with a message.
- [ ] Malformed study.json shows a status error and the file is unchanged.
- [ ] Save keeps the existing path; Save As… opens in the model folder; autosave does not fire immediately after auto-load.

## Submit

Attach this checklist with pass/fail marks and the FreeCAD version. Failures should name
the tab, the action, and the Report-view traceback.
