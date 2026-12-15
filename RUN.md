# OptiFEM v1 - Run

This bundle installs the OptiFEM workbench and, on request, a vendored
ParaView and TeX inside the plugin space. No system paths are required.
Every stage below uses the project launcher so FreeCAD receives the
arguments unchanged.

Set the two paths once:

~~~bash
STUDY="$PWD/study.json"          # edit to your study file
RUN_DIR="$PWD/optifem-run"
~~~

## 1. Clean the previous test files

~~~bash
./uninstall.sh --dry-run
./uninstall.sh --yes --remove-paraview=yes --remove-tex=yes
~~~

This removes the OptiFEM addon and the vendored tools inside the plugin
space. `--remove-paraview=yes --remove-tex=yes` remove everything except
`<appdata>/OptiFEM/backups` (Apply-optimum `study-<key>-<UTC>.json`
files plus install backups). Backups are always kept, also with `--yes`;
the uninstaller prints `kept <path> (N files); pass --remove-backups=yes to
delete`. Add `--remove-backups=yes` only to delete them too. `--dry-run`
lists `would keep` / `would remove`; `--help` lists all flags.

## 2. Install

~~~bash
./install.sh --dry-run
./install.sh
~~~

The install also adds the **OptiFEM offload agent** launcher to the
applications menu (see 7b. Offload over SSH); `--offload-agent-autostart=yes`
additionally starts it at login (off by default).

ParaView is verified on every run, including when the tree already
exists. The installer prints the app data, target and vendor paths, the
resolved libraries, `in_snap_selftest ok` or the missing soname, and
`install: done`.

TeX is installed by default: `--tex=auto` reuses a snap-visible pdflatex,
otherwise it vendors TinyTeX into `vendor/tex` and verifies it through
FreeCAD. Only `--tex=no` skips TeX. Use `--paraview=verify` to run the
closure and in-snap selftest without downloading or copying the addon.

```bash
./install.sh --paraview=verify
```

## 3. Pilot

~~~bash
./runner/optifem-run run_study.py \
  --study "$STUDY" \
  --workdir "$RUN_DIR/pilot" \
  --samples 8 --workers 2
~~~

### Mesh size and order

A study carries one mesh, `"mesh": {"size": <mm>, "order": 1|2}` in
study.json. Without the key every run uses the default, 8 mm at order 1.
The verification mesh is derived from it: size / 1.5, kept below half the
minimum wall when the study names an outer/inner pair, at least 1 mm, at the
STUDY ORDER (T-250, G-128; it was always order 1, which read the bent joint's
Bamboo_Long 5-9 % low against order 2). When the memory guard (measured basis
first) refuses that mesh, the verify uses the finest size between size / 1.5
and the study size that fits, in 0.5 mm steps, and says so
(`optimize: verify mesh limited by memory: 4.5 mm`; optimization.json
`verify_mesh` is the mesh used, `verify_mesh_requested` and
`verify_mesh_note` the rest). When not even the study size fits, the verify
is skipped with a note (`verify_skipped`, the chosen DOE row stands
unverified) instead of failing the chain. The verify keeps the DOE row's
stress zones (T-247). Verify rows already carry their mesh size and order in
the result signature, so nothing is migrated: earlier order-1 verify rows are
simply not reused by an order-2 study.

Ask for advice first; it runs nothing and writes nothing:

~~~bash
./runner/optifem-run run_study.py \
  --study "$STUDY" --workdir "$RUN_DIR/pilot" \
  --mesh-advice --json --samples 24 --workers 2
~~~

It prints `effective`, `recommended` (bounding-box diagonal of the study
parts / 50 at order 1 or / 40 at order 2, clamped to 1-20 mm in 0.5 mm
steps), `basis`, `estimate` (elements, memory, time per run and campaign,
calibrated from the newest successful `study.db` rows in the workdir, or
`no basis yet - run a pilot`), a heuristic `accuracy_band`, `warnings` and
`verify_mesh`. Every number is an estimate. The tetrahedron count does not
change with order; order 2 is costed at about 8x the solve time of order 1.
Peak stress at contacts, fillets and singularities does not converge with
refinement.

To try a mesh without changing the study, pass it for one invocation:

~~~bash
./runner/optifem-run run_study.py \
  --study "$STUDY" --workdir "$RUN_DIR/mesh-trial" \
  --samples 2 --workers 2 --mesh-size 3 --mesh-order 2
~~~

`--mesh-size` and `--mesh-order` are never written to study.json. The run
records `mesh`, `mesh_source` and `verify_mesh` in `summary.json` (and in
`optimization.json` for `--optimize`).

In the Run tab the Mesh group shows the study mesh (or the default), the
recommendation with `Use recommended`, a live estimate for the current
Samples and Workers, the accuracy band, warnings and the verify mesh.
`Apply mesh settings` writes only the `mesh` key of study.json (backup in the
OptiFEM backups folder, verified re-read, rollback on mismatch, a line in
`logs/mesh-settings.log`); `Revert to default mesh` removes the key. When the
work directory holds results computed with another mesh, the confirmation
needs the re-run acknowledgement, and the Results box then shows
`Results were computed with mesh A; study now uses mesh B - re-run required`
until optimize (or the campaign) runs again with the new mesh. Generate report
and Apply optimum refuse stale results; `--report --allow-stale-mesh` reports
them anyway from the command line.

### Element order (requested vs actual)

Order 1 meshes C3D4 tetrahedra, order 2 C3D10 (10 nodes). gmsh and CalculiX
number the last two mid-edge nodes of a 10-node tetrahedron differently;
OptiFEM converts gmsh's order to the CalculiX order when it reads the mesh
(`core/mesh.GMSH_TO_CCX`), and the C3D10 Jacobian check uses the CalculiX
order. Until T-230 this conversion was missing, so every order-2 mesh failed
the check and silently ran order 1.

Order-2 meshing of thin curved parts (T-246, G-138). Each part is first
meshed with curved C3D10 (mid-edge nodes on the geometry) and gmsh's
high-order optimisation (`Mesh.HighOrderOptimize = 2`, elastic +
optimisation, gmsh's default scaled-Jacobian thresholds 0.1 .. 2); the geo
meshes once (`gmsh <geo> -format msh2 -`). Every C3D10 is then checked: the
Jacobian determinant at its 10 nodes, CalculiX's 4 integration points and
the centroid, divided by that of its straight corner tet (scaled Jacobian,
<= 0 = inverted). If a part has inverted elements, or gmsh reports an error,
that part alone is re-meshed with straight-sided C3D10
(`Mesh.SecondOrderLinear = 1`, `Mesh.HighOrderOptimize = 0`) at the same
size, and a note is recorded: `result.json` `mesh.high_order` (curved /
straight-sided per part), `mesh.part_notes` (e.g. `Plate_Left: straight-sided
C3D10 (curved high-order elements inverted)`), `mesh.part_quality` (inverted
count, min scaled Jacobian, min SICN per part), `mesh_meta.json` and the
worker log (`worker: WARNING mesh: Plate_Left: straight-sided C3D10 ...`).
If the straight-sided mesh is invalid too, the run fails with
`order-2 mesh failed for <part> at <size> mm: curved C3D10: ...;
straight-sided C3D10: ...` naming the measure. The element order is never
changed: the T-230 fallback to order 1 at 0.9x the size is gone (results of
earlier runs that fell back keep their recorded order and are still reported
as below). Order 1 is unchanged (same geo, same command, same mesh). The
result signature is unchanged: the curved options are the same as before,
so a mesh that was valid is the same mesh.

Earlier results whose order 2 fell back to order 1 are never silent:

- `result.json` `mesh` records `mesh_order_requested`, `mesh_order` (actual),
  `mesh_size_requested`, `mesh_size`, `fallback_reason`, `fallback_detail`,
  `gmsh_options`, `part_orders` and every attempt (`mesh_attempts`);
  the worker log has `worker: WARNING mesh: ...`;
- `summary.json` / `optimization.json` record `mesh_orders`, and the run log
  has `run_study: WARNING mesh: order 2 requested; N of M samples ran order
  1: <reason>`; `--status` carries `mesh_orders` and the progress line shows
  the actual order (`order 1 (2 requested)`);
- the Run tab shows the same warning in orange under the mode buttons and the
  actual order in the status line;
- `results.csv` has `mesh_order_requested` before `mesh_order`, and the
  report's `Mesh and element order` section states requested vs actual and the
  reason;
- the Mesh panel warns when order 2 fell back for this study before.

Order 2 with contacts (T-231): order-2 samples of a study with contact pairs
(the bamboo joint) run. The contact surfaces use the C3D10 faces S1..S4 in
the CalculiX node order (each face: three corners and their three mid-edge
nodes); load and fixed face targets select nodes by geometry, so they
include the mid-edge nodes. Order 2 is memory-heavy: about 115 KB/element by
default against 20 at order 1 (a 3 mm order-2 run of the bamboo joint needed
~9 GB, an 8 mm one ~0.7 GB). The Mesh panel shows this hint with the memory
estimate when order 2 is selected on a study with contacts, and the memory
guard below reduces the workers or refuses a mesh that does not fit.

The job-level `tie` and `pretension` plane surfaces
(`core/mesh.surface_faces`) accept C3D4 and C3D10 (T-243, G-114): same face
numbers S1..S4, each C3D10 face tested on its six nodes.

### Bonded (tie) contacts in assemblies (T-243, G-125)

All `tie` pairs of a model are planned together when the deck is written:

- Only nodes on the shared surface are tied: a boundary face counts when its
  centre lies within 0.15 x the local element edge of the other part's
  surface (about 0.7 mm at 5 mm) and the two faces face each other.
- Slave = the finer-meshed side (edge >= 10 % shorter), else the softer
  material (lower E), else the first name. Ties are planned largest first.
- A slave node is dropped when it is fixed by a boundary condition, already a
  slave of another tie, or a node of any tie's master surface. So no node is
  dependent twice, a master node is never dependent, and fixed nodes are never
  slaves.
- A deck with `*TIE` runs the ccx equation solver (SPOOLES) on one thread;
  stiffness and stress recovery keep the requested threads. Multi-threaded
  SPOOLES gave different answers for the same tied deck.
- Cards: `*TIE, POSITION TOLERANCE=..., ADJUST=NO` (2 x the selection
  tolerance; slave nodes are not moved onto the faceted master, which
  inverted curved C3D10 elements) with a
  node-based slave surface (`*NSET` + `*SURFACE, TYPE=NODE`) and an
  element-face master surface. Each tie writes one `contacts: tie CT_n ...`
  line (slave/master counts and the dropped nodes with their reason) to
  worker.log and as a `**` comment in job.inp, plus a summary line.
- A tie that loses all its slave nodes stops the sample with a message
  naming the pair and why (fixed, dependent elsewhere, on a master surface).

Frictional contact pairs (`contact`, the bamboo test joint) are unchanged.

### Bolt pretension (T-255, F-08)

A bolt with a real preload is declared in `study.json` ("bolts"), in the GUI in the
Constraints tab (group box "Bolt pretension", checkable), and runs through
`run_study.py` and the worker like any study. One bolt per study (F001 otherwise).

```json
"bolts": [{"name": "S2-bolt", "mode": "beam", "axis_of": "Bolt_Sleeve_2",
           "diameter": 12.0, "washer_diameter": 24.0, "hole_diameter": 13.5,
           "bearing_parts": ["Plate_Left", "Plate_Right"],
           "proof_fraction": 0.7, "proof_MPa": 450.0,
           "material": "Steel A4-70 Stainless Cold Worked (Bolt)"}]
```

Fields: `mode` (`beam` | `solid`), `diameter`, `washer_diameter`, `hole_diameter`,
the axis (`axis` + `position`, or `axis_of` = largest cylindrical face of that part),
`part` (solid: the bolt body part), `bearing_parts` (beam: the clamped parts),
`material` (default "Steel A4-70 Stainless Cold Worked (Bolt)", P012 when it is
missing from materials.csv), `cut_at` (solid: cut position along the shank, fraction
0..1 of the grip, default mid-grip) and `plane_tolerance_mm`. The preload is ONE of
`preload_N`, `torque_Nm` (F = T / (K d), K = 0.2) or `proof_fraction` (x `proof_MPa` x
tensile stress area; default 0.7). Old placeholder rows without mode, diameter or axis
are ignored. Error codes: F001 bad spec, F002 part missing, F003 no bearing nodes, F004 cut
plane not between the bearing planes.

- **Solid mode** (the verified path). The shank is cut at one plane, the nodes on it are
  duplicated and each pair is tied by `*EQUATION` MPCs that share one control node
  (id 1000000); the preload is a `*CLOAD` on that node (preload step, then a hold
  step with the same force). The bolt force is the printed reaction total over
  the cut face set `BOLT_CUT_B`, projected on the axis. CalculiX's own
  `*PRE-TENSION SECTION, SURFACE=` is not used: on the jagged element-face cut of an
  unstructured tet mesh it read 37.9 kN for a 20.2 kN preload.
- **Beam mode** (no bolt solid). One B31 beam on the axis between the two bearing
  planes, each end coupled (`DCOUP3D`) to the bearing-plane nodes inside the washer
  circle, `*PRE-TENSION SECTION, ELEMENT=` (the CalculiX pret3 pattern); the force is
  exact by construction. The beam is pin-ended (no bending stiffness at the
  connections beyond the coupling).
- Results: `results["bolt"]` (mode, preload_N, force_N, relative_change_final),
  `results["bolt_force_N"]` and `results["checks"]["bolt_force_N"]` (relative error
  against the preload; acceptance 5 %). The bearing zones (beam) are "load" zones for M1
  (location "bolt bearing"), so the plates' M1 excludes the washer edge.
- **Tolerance, stated and measured** (golden test `tests/golden/test_joint_bolt.py`,
  M10 bolt, 20.2 kN): force within 5 % (measured 0.0 %); solid shank M1 within 6 % of
  F / A = 257.2 MPa (measured +4.1 to +4.6 % at 3, 2.5 and 2 mm and +3.6 % at 1.5 mm,
  that is converged: M1 is a maximum over nodes, the mean axial stress is +2 %, plus the
  faceted cross-section of linear tets). Beam: the plates' M1 is positive and below the
  mean bearing pressure F / annulus.
- **Wiring.** `core/runner._job_from` calls `fasteners.attach_study_bolts`, so every job
  (single variants, campaigns, convergence levels, the result signature) carries the
  normalized `job["bolts"]` whichever module was imported first (T-257; the T-255
  `fasteners.install` monkeypatch is gone).
- **Limitation (read this).** The preload is force-controlled, not displacement-locked:
  the bolt force stays at the preload under external load and does not rise, so this
  capability cannot report a bolt-load-factor increase or joint separation. It models
  the clamp, not the load sharing between bolt and joint.
- **Cut and bearing planes (T-257).** `cut_at` is a fraction of the grip, the span
  between the two bearing planes (default 0.5 = mid-grip; the planes are the outer faces
  of the clamped parts inside the washer circle, or `bearing_planes`). A cut not strictly
  between the planes is F004, no bearing nodes is F003. Solid mode needs a tetrahedral
  (C3D4/C3D10) bolt mesh; another element type is F001. The reported bolt force is
  signed, tension positive; a compressive result fails the 5 % check.
- **Limits.** One bolt per study; pin-ended beam; optimizer integration is not part of
  this feature.
- **Bolt body builder.** `core/fasteners.bolt_body_shape` / `add_bolt_body` build a
  parametric bolt (head, shank, nut, ISO tables) as a part for solid mode.

### Flat face targets of any orientation (T-243, G-126)

A planar face target (load or fixture, `{"kind": "face", "sub": "FaceN"}`)
resolves by the face's plane (point + normal) and its outline: a node must lie
on the plane (within 0.001 x the part's element edge) and inside the face
outline, holes excluded (margin 0.05 x edge). Inclined faces (the bent
joint's top end face) work; nodes of the same part that lie on the plane but
outside the face are not taken. Cylinder and cone faces are unchanged.

### Memory guard and Stop

Every pilot, campaign, optimize and verify launch (CLI and Run tab) projects
its peak memory first: per run = worker + solver (`base + elements x
bytes/element`), times the workers, and the verify run separately (its mesh
is size/1.5, so about 3.4x the elements; the verify run alone can exceed
RAM). The per-element cost is calibrated from the `peak_rss_bytes` that every
run records in `study.db` (the whole worker process tree, ccx included),
separately for each element order and for studies with and without contact
pairs. The budget is `MemAvailable` minus a reserve of max(2 GB, 15% of RAM).
In a memory-limited cgroup (a Docker `--memory` limit, a Slurm job, a
systemd scope) `MemAvailable` is capped by the cgroup: the guard reads
min(MemAvailable, limit − usage) over the process' cgroup and all its
ancestors, and RAM = min(MemTotal, limit) (G-120; no entry point needed).

The guard never admits a run without a basis (T-231). When no measured peak
exists for the requested order and contact combination:

- it uses conservative defaults, the measured values times a 1.25 safety
  factor on a 350 MB base: 20 KB/element at order 1 (hub measurement: one
  2.5 mm order-1 ccx at ~2.0 GB for ~135k tetrahedra, 16 KB/element) and
  115 KB/element at order 2 (T-230: an order-2 run with contact at 3 mm had
  reached 8.9 GB for ~92k tetrahedra when the watchdog killed it, 92
  KB/element). No order-2 run without contact has been measured, so it uses
  the same value;
- the elements are estimated as `k x V / size^3`, with `k` from any earlier
  run of the study (the tetrahedron count does not depend on the order) or
  the default 8.5 (a regular tetrahedron with edge = size), and `V` from an
  earlier run, the study's declared part volumes or the model itself;
- the normal budget logic then reduces the workers or refuses with the size
  that fits, and the message names the basis: `mesh 3 mm needs ~10.4 GB per
  run (default (no measurement yet), order 2 with contact); 5.7 GB available
  after reserve; try >= 4 mm`;
- the first sample of such a stage runs alone as a probe. Its measured peak
  then calibrates the rest of the stage: the workers go up to the setting
  only as far as the budget allows, and the stage stops launching (rows stay
  pending and resumable) when the measurement shows that no further run
  fits. The verify runs of an optimize follow the same rule;
- when not even the elements can be estimated (no earlier run, no declared
  volume and the model cannot be opened), at most 1 worker is admitted and
  the log says so.

Measured basis (T-245, G-129). Every finished solve writes a measurement
record into its store (`study.db` table `measurements`): peak RSS, elements,
nodes, element order, contact type (`none`, `ties` = every pair a tie/bonded,
`contact` = any other pair), part count and host. Records of offloaded runs
travel in the result zip and are kept on import (host and `source offload
<job>`; stores written before T-245 are back-filled from their runs). The
guard uses, in this order: the measured runs of the SAME study with the same
order and contact type, then the default. Inside the measured range it is
`base + bytes/element` (a least-squares line over two or more meshes); beyond
the largest measured mesh it extrapolates the measurement itself and is never
floored at the default (which overestimates tied multi-part order-2 models
about 3x: 8.2 GB estimated vs 2.75 GB measured at 8 mm order 2):

- one measured mesh (e.g. the first convergence level): the per-element part
  scales with `(elements / measured elements)^1.2`, plus a 15 % margin;
- two or more meshes: the power law fitted to them, exponent >= 1;
- the lower bound (per-element part linear, no margin) tells whether a later
  measurement could still admit a level.

Every plan names its basis: `default (no measurement yet)` or `measured: 2
runs, order 2, ties`. Records of other orders or contact types are never
borrowed.

Volume basis (T-232): `V` is the volume of the LARGEST design the stage can
run, never just the base model (sampled variants can be much larger: the
bamboo joint's OD 80.3 / wall 11.3 variant is 2.6x the base volume):

- pilot and campaign: every planned sample (the seeded LHS of this launch,
  plus rows still pending in the store) is recomputed in a temporary copy of
  the model and its study parts' `Shape.Volume` summed; optimize: the
  planned DOE samples and the corners of the parameter ranges (infill and
  verify points can lie anywhere in the ranges), and each DOE, infill and
  verify phase is checked again with its own samples at its own mesh (the
  verify mesh for verify runs);
- the Mesh panel and `--mesh-advice` use the parameter-range corners (all
  2^d corners up to 4 sampled parameters; beyond that each parameter is
  moved to each end alone and the corner of the larger ends is evaluated);
- volumes are cached per parameter hash in `<workdir>/design-volumes.json`
  (invalidated when the model's SHA-256 changes; `--mesh-advice` only reads
  it);
- when the CAD cannot be evaluated, the base volume (an earlier run's or the
  declared one) x 2 is used, and the message says so; a single design that
  does not recompute counts as that fallback;
- with a measured basis the per-run model stays `base + bytes/element`; the
  elements follow each design's volume (`k x V_i / size^3`);
- the message names the volume used, e.g. `mesh 3 mm needs ~18 GB per run
  (default (no measurement yet), order 2 with contact; largest planned
  design, V = 2.58 x base); ...`, and `optifem: memory volume: largest
  planned design Bamboo_OD=80.31, Bamboo_Wall_Thickness=11.28: V = 2.58 x
  base (506521 mm3)` is logged;
- the probe is the largest planned sample (`optifem: memory probe: the probe
  is the largest planned sample (...)`), so its measured peak covers the
  worst case before more workers start.

The Mesh panel and `--mesh-advice` use the same numbers and label the memory
estimate `measured` or `default (no measurement yet)`. They show the base
design next to the largest design in the ranges (`Per run [...]: ~0.6 GB
(base, ...) … ~1.1 GB (largest design, ...)`); the worker plan and the
recommended size use the largest. A run the watchdog
kills still records its peak (and `run/mesh_meta.json`, written before the
solver starts), so the next launch has a measured basis for that mesh.

- If the projection does not fit, the worker count is reduced to what fits
  (minimum 1), and the run log and Run tab status line say so
  (`workers reduced 4 -> 2: ...`).
- If even one run (or the verify run) does not fit, the launch is refused:
  `mesh 2.5 mm needs ~6.1 GB per run; 4.9 GB available after reserve; try
  >= 3.5 mm`. The Run tab has no bypass. On the command line,
  `--allow-memory-overcommit` launches anyway with a loud warning.
- `--mesh-advice --json` prints the same `memory_plan`, and the Mesh group's
  recommended size is raised to what one worker can hold, with the basis.
- While a campaign runs, a watchdog stops launching new samples when
  `MemAvailable` falls below the reserve, and kills the newest running sample
  when it falls below half the reserve. That sample fails with `R001 out of
  memory: stopped to protect the machine` (Run tab failures and the report's
  failure taxonomy).

Stop is final. `run_study.py --stop --workdir DIR` (and the Run tab's Stop)
writes `DIR/campaign/stop.flag` (the campaign checks it before every new
sample), then SIGTERM/SIGKILLs the campaign, every worker recorded in
`campaign/workers.jsonl` (each worker runs in its own session) with its
children (ccx), every process whose cwd is inside DIR, and every
FreeCADCmd/python/ccx/gmsh process whose command line names a job or variant
inside DIR. It re-scans until nothing is left and prints the killed pids and
`remaining none` (exit 1 if anything survived). Interrupted rows go back to
`pending`, so `--resume` continues them; `--status` reports `stopped`. In the
Run tab, Stop also cancels the full chain: it stops the stage's run directory
(e.g. `pilot-<token>`) and the work directory, records the stage as
`stopped`, and shows `Stopped by user: <stage>, N done / M total; no further
stages will run`. Only Start or Resume launches again.

Progress and time remaining (T-226). Every running stage writes a small
progress file in its own store directory, `<store>/campaign/progress.json`,
atomically (temp file + rename) on every sample start and finish and on a
10 s heartbeat: the stage, its token, the mesh, the planned samples of THIS
stage (rows already finished when it starts, e.g. on `--resume`, count as
done and are flagged `reused`), done/failed/running/pending, the workers in
use after the memory guard, and the per-sample times. A pilot writes it in
`pilot-<token>/`, a campaign in the work directory, optimize in `doe/`,
`infill<N>/` and `verify/`. `--status` reads the progress file of the current
stage (matched by the token in `campaign/stage.json`), never the whole
accumulated `study.db`; rows of earlier runs or meshes in the same store are
listed separately under `stores` (`this run N, other runs M`). Without a
progress file, the DB counts are limited to rows of this run.

The Run tab bar shows done (+failed) / total of the current stage; for
optimize it is weighted by estimated time over DOE, infill and verify, and
the line reads e.g. `Stage 2/4 optimize · Optimize · DOE 37/96 (2 failed,
3 running, workers 3) · ~24 min left`. Before the first count it says
`starting… (meshing first sample)`; export and report show an indeterminate
bar with `working…` and the elapsed time. Time remaining = remaining samples /
effective workers x the median per-sample time of the last 10 finished
samples of this stage, minus the time the running samples already spent;
for optimize the verify phase is added (one run at a time at the finer mesh:
the DOE median x the elements ratio, until a verify sample is measured).
Before any sample finishes, the mesh estimate is used and labelled
`(estimate)`; a wide spread shows a range (`~20–30 min left`); with no basis
the ETA is hidden with the reason. All durations and the heartbeat use the
monotonic clock, so a laptop suspend neither inflates the ETA nor makes a
running stage look stalled; `stalled` means the process died or its
heartbeat stopped for 300 s.

### Overall bar, Run study to report, notifications (T-252)

**Overall bar (F-09).** Above the stage bar the Run tab shows one bar for the
whole action, e.g. `Overall 47 % · stage 3 of 5: optimize (DOE 12/24) · ETA
0:18:40`. Its segments are the stages actually planned (pilot; the optimize
phases DOE, infill and verify; convergence when chosen; export; report; an SSH
offload adds `upload/setup` before and `fetch/import` after the remote
stages). Each segment is weighted by its estimated time: the passing pilot's
wall time (else the mesh estimate) per sample, the optimize phase plan
(workers, the verify elements ratio), the convergence plan, and for export,
report and the offload setup/fetch their measured times (T-253): every
finished stage records its wall time in `run_ui.json` (`stage_times`) and in
the machine store `<OptiFEM app data>/OptiFEM/config/stage_times.json`; a new
plan takes the median of this study's last 5 times, else of this machine's
last 10, else the defaults setup 3 min, fetch 1 min, export 1 min and report
3 min. The bar's tooltip names the basis. Without a pilot
or mesh estimate the weights are sample counts and the ETA is extrapolated
from the elapsed time (`ETA n/a` before 2 %). The ETA is the live stage ETA
plus the planned time of the later stages. The plan is saved with the run
(`run_ui.json`, the stop record), so after Stop the bar says `stopped at stage
N of M … · Resume continues`, and Resume (or reopening FreeCAD) continues the
same bar. For an SSH offload the bar follows `offload.json` and the mirrored
remote progress. The stage bar below is unchanged.

**Run study to report (F-10).** The toolbar and the OptiFEM menu have **Run
study to report** (after Run). It opens the Run tab, selects Full chain
(pilot → optimize → export → report) and shows a confirmation with the plan
and cost: stages, mesh, samples, workers × threads, the memory guard
decision, where it runs (this computer or the SSH host) and the estimated
time; Start launches it exactly like Start with Full chain, Cancel leaves
the Run tab as it was. It never bypasses the memory guard (a refused plan
shows the guard's line and no Start button) and never changes the study. A
study that is not ready is refused with the preflight lines (e.g. `No
sampled parameters - Add at least one continuous parameter.`), as is a
second run while one is active or Advanced > Dry run.

**Notifications (F-12).** When a run started from this FreeCAD session
finishes, fails, is stopped or needs you (e.g. the offload agent stopped
during a run), a one-line desktop notification is shown, e.g. `OptiFEM: run
to report finished — 5 feasible, best 4.85 kg` or `OptiFEM: run failed —
export (see Run tab)`. It uses the system tray (QSystemTrayIcon) when there
is one, else the freedesktop notification service over D-Bus
(`org.freedesktop.Notifications`, then the desktop portal, which the snap
uses), else only the Run tab line under the bars. Runs shorter than 60 s and
runs reconnected after a restart are not notified. The Controls box has
**Notify when runs finish** (default on), saved as `notify_runs` in the
OptiFEM settings file next to the Offload choices.

Stop also writes a stop record, `<workdir>/campaign/stopped.json` (and a
`stopped` entry in the run directory's `run_ui.json`): the stage, its run
directory, the exact arguments of the stopped stage, and whether a full chain
was active. Resume reads it and relaunches exactly that stage with the same
arguments plus `--resume` in that run directory: a pilot continues in its
`pilot-<token>` folder, optimize in the work directory. Finished samples are
kept (pilot/campaign rows and optimize DOE/verify rows alike); only pending
or interrupted ones run again. If a chain was active, it continues from that
stage to export and report. The memory guard checks the resume like a Start.
Without a stop record (e.g. after a crash), Resume uses the `run_ui.json` of
the run directory, then the work directory, and asks which stage to resume
when that is still unclear; it never falls back to the report. The stop flag
is cleared only when the resumed stage actually starts (a refused stage
leaves it), and the stop record is retired (`stopped-<ms>.done.json`) once the
resumed stage completes.

Working folder and Resume scope (T-236). The Run tab's **Folder** row (Run
group) shows the working folder: the path elided, the full path and where it
came from in the tooltip, plus `Browse…` and `Open`. It is resolved the same
way on every open path (Run tab built at start-up, study found later after a
FreeCAD restart or New Study, another document's study, Start, Resume):
1. `study-ui-settings.json` `workdir` beside the study, when set;
2. the document's `OptiFEM_Workdir`, if any;
3. `<study folder>/run`.
Changing the study re-resolves the folder for that study. `Browse…` saves the
choice as `workdir` in `study-ui-settings.json` and re-reads status and
results there; it is disabled while a run is active. Resume, Stop, the live
pid check, progress and the results only use run folders that are the working
folder itself or inside it (`pilot-*` included). A stop record or
`run_ui.json` whose run directory points elsewhere (e.g. a study folder copied
with an old `run/` from another location) is ignored, and Resume says so in
one line: `Ignored an old run record pointing to …/optifem-test/run (outside
the working folder).`; with nothing else to resume it asks which stage to run
in the working folder (`Nothing to resume in run-test.`). No stage is ever
launched outside the working folder. Start, Resume and refusals name the
folder: `resuming export in run-test (pid …)`, `report refused in run-test:
Results were computed with mesh 8 mm …`, `chain stopped at report in
run-test: …`.

Sample reuse and the result signature (T-233). A finished sample is reused
only when it was solved with the same result-relevant inputs. Each row of a
store carries a result signature: a hash of the effective mesh (size and
requested order, after `--mesh-size`/`--mesh-order`; an order fallback is
recorded separately as `actual_mesh_order`), the contact model, the bytes of
the model file, and the study inputs the solve reads (parts and the material
table rows used, loads, BCs, contacts, node sets, fixed parameter values).
Workers, threads, timeout, selection, limits, samples, seed and UI settings
are not part of it. The store key is (parameter hash, signature): the same
design at another mesh or with other inputs gets a NEW row and its own
`variants/<hash16>-<sig8>` folder; the older row and its result are kept and
never overwritten. Start and Resume print, and the Run tab shows (tooltip of
the progress line, plus `N ignored (other mesh/inputs)`), e.g. `reusing 17
finished samples with the same mesh/inputs (6 mm, order 2); 7 earlier
results ignored (different mesh: order 1, 33855–89638 elements); 7 to run`;
the progress total and done counts match. The surrogate training set, the
direct-selection candidates and the verify reuse (its own signature: the
verify mesh) use only rows of the run's signature (the log names it), and
export/report read only rows of the signature recorded per store in
`optimization.json`. Rows written before T-233 have no signature: one is
reused only when its `result.json` records the mesh size and requested order,
its `job.json` was written before the result at the same mesh, the model file
is unchanged since and the inputs match; anything else is re-run, never
counted as done. `run_study.py --optimize --resume --plan-only` (with the
same `--optimize-samples`, `--optimize-seed` and mesh flags) prints that plan
for the DOE and exits without solving or writing. Apply optimum and the Run
tab banner call results stale when the mesh changed (T-222 wording) or, for
an `optimization.json` with a recorded signature, when the contact model,
model file or study inputs changed (`Results were computed with different
study inputs (... changed) — re-run required`).

Start vs Resume, and incomplete results (T-235). **Start is a fresh start:
it re-solves every planned sample**, also one whose (parameter hash,
signature) already finished. Before any worker starts, each such row is
reset to `pending` and its previous `run/` folder is moved aside to
`variants/<name>/run.previous/` (one generation; a complete result only:
partial files of a killed solve are deleted), so a Stop, crash or watchdog
kill can never leave a `done` row over old or partial files. The line reads
e.g. `fresh start: re-solving 24 samples (6 mm, order 2); 24 earlier results
kept aside (run.previous); 24 to run`. **Resume reuses** a finished sample
only when its result is complete: `result.json` exists with status ok and the
run's signature, belongs to the latest solve (the run token the runner writes
into `job.json` for every solve and the worker copies into `result.json`;
older results without a token must not be older than `job.json`), and its
`job.frd` is whole (the size the worker recorded after parsing it; older
results: the frd end marker and a displacement block). Anything else is
re-run and named, e.g. `resuming: reusing 22 finished samples with the same
mesh/inputs (6 mm, order 2); 1 incomplete result (re-run); 2 to run` and
`sample 1fa915f8: result incomplete (job.frd 80 B, truncated); re-run with
Resume`; the progress counts and the Run tab line (`1 incomplete (re-run)`)
match. The worker deletes any earlier `result.json` when a solve starts and
writes the new one last, atomically. Export checks every row it uses: a
truncated or empty result is reported as `sample <hash>: result incomplete
(...); run --optimize --resume first` (CSV rows: `missing_result`; a broken
Pareto intermediate is left out of the VTU set with a warning; a broken
baseline or chosen optimum fails export with that message, naming the
baseline).

What Resume continues (T-237). Resume does not blindly relaunch the recorded
stage when that stage cannot succeed. Before relaunching an export or a
report it checks, read-only and in about a second (no FreeCAD document, no
solve, nothing written), whether an earlier stage of the working folder is
unfinished, with the same rules as above: optimize is unfinished when the
DOE plan-only check (the run's samples and seed, the study's current result
signature) or the infill/verify rows recorded in `optimization.json` have
anything to run or incomplete, or when `optimization.json` is missing or
older than the latest of those rows; the export is unfinished when
`export/export_manifest.json` is missing, the last export failed after it,
or it is older than `optimization.json`; the report likewise relative to the
export. Resume then continues from the earliest unfinished stage with
`--resume`, and for a full chain carries on with the rest (export, report).
One line says why, e.g. `Resume: 23 optimize samples are incomplete in
run-test; resuming optimize (then export, report).` The stop record,
`run_ui.json` and the chain progress name the stage actually resumed, so Stop
and a second Resume continue it. If the recorded stage is the earliest
unfinished one, nothing changes; a pilot or optimize resumes as recorded; if
the check cannot decide, Resume keeps the recorded stage and says so
(`Resume: could not check the earlier stages in run-test (...); resuming
export as recorded.`). A single Export or Report (Full chain off) whose
earlier work is unfinished is not launched: `Export needs 23 optimize
samples re-run; choose Optimize and press Resume, or enable Full chain`.
Selecting Optimize (or checking Full chain) and pressing Resume then runs
it. On the command line, `--export` (and a `--report` that has to export)
refuses incomplete results with `...; run --optimize --resume first`.

A stage that is refused (memory guard, results computed with another mesh,
missing inputs, a locked work directory) or exits without its result is shown
as `<stage> refused: <reason>` or `<stage> failed: <reason>`, never
`complete`; a chain stops there with that reason. run_study.py writes the
reason to `<run dir>/campaign/exit.json` (`state`, `reason`, `stage`, `code`
X001 memory, X002 stale mesh, X003 inputs, X004 lock). `complete` needs the
stage's own artefact newer than the stage start: study.db done rows and
`summary.json` (pilot/campaign), `optimization.json`, `export_manifest.json`,
or the report PDF/HTML.

### Timeout per sample

The Run tab's Settings have **Timeout per sample** (minutes, 1-600). It
defaults to the study's `solver.timeout_s` / 60 (else 30 min), is saved in
`study-ui-settings.json`, and is passed to every stage as `--timeout
<seconds>`. A sample that runs longer is killed and fails with `S002`. On the
command line the order is `--timeout`, then `study.solver.timeout_s`, then
1800 s; the run prints `timeout per sample N s (source: cli|study|default)`
in run.log and records `timeout_s`/`timeout_source` in `summary.json`,
`optimization.json` and `campaign/stage.json`. The clock is monotonic, so
system suspend does not count. The Run tab warns when the timeout is shorter
than the mesh estimate per run (`timeout 10 min is shorter than the estimated
~14 min per run`).

### Threads per worker

The Run tab's Settings have **Threads per worker** (default 1, which is the
old behaviour): the number of CalculiX threads each worker's ccx uses. ccx
gets `OMP_NUM_THREADS`, `NUMBER_OF_CPUS`, `CCX_NPROC_EQUATION_SOLVER`
(SPOOLES), `CCX_NPROC_STIFFNESS` and `CCX_NPROC_RESULTS` set to that value;
ccx prints `Using up to N cpu(s) for spooles.` in each sample's output. The
cores are the CPUs this process may run on (CPU affinity respected).

- Limit: threads x workers <= cores. The spin boxes follow each other
  (threads at most floor(cores / workers), workers at most
  floor(cores / threads)), so the limit can not be exceeded in the tab.
- Recommended: threads x workers <= cores - 2 (leave 2 cores free). The hint
  `Uses T x W = N of C cores; recommended <= C-2 (leave 2 cores free)` turns
  to the warning colour above C-2 and to the error colour above C. **Use
  recommended** sets threads = max(1, floor((C-2) / workers)).
- The value is saved in `study-ui-settings.json`; a saved value over the
  limit (e.g. from a machine with more cores) is clamped on load and the hint
  says so.
- Every solving stage gets `--threads-per-worker N` (pilot, campaign,
  optimize DOE and infill), and Resume relaunches the stopped stage with the
  value it was started with. Verify runs one sample at a time and uses
  min(C-2, threads x workers) threads (at least 1); when several verify
  samples run together that budget is split between them.
- The memory guard may lower workers; it never changes the threads and never
  raises workers. Its per-run estimate does not depend on threads (extra
  threads add only small solver buffers; measured peak RSS calibrates it).
- Recorded in `summary.json` (`threads`), `optimization.json` (`threads`,
  with `verify_threads`), `campaign/stage.json`, `campaign/progress.json`
  (`threads_per_worker`, `total_threads`, `cores`) and run.log
  (`threads: 2 per worker x 2 worker(s) = 4 of 12 cores`).

## 4. Campaign and optimization

~~~bash
./runner/optifem-run run_study.py \
  --study "$STUDY" \
  --workdir "$RUN_DIR/pilot" \
  --optimize --optimize-samples 96 --optimize-workers 2
~~~

Selection (`surrogate` or `direct`) is resolved in this order: the
`--selection {surrogate,direct}` flag, then `optimization.selection` in the
study, then the `selection` saved by the Run tab in `study-ui-settings.json`
beside the study, then `surrogate`. Invalid values warn and fall through. The
run prints `optimize: selection=<mode> (source: <source>)`, records
`selection_source` in `optimization.json`, and never writes the study.

## 5. Export

Export needs both `--study` and `--workdir`:

~~~bash
./runner/optifem-run run_study.py \
  --study "$STUDY" \
  --workdir "$RUN_DIR/pilot" \
  --export --export-dir "$RUN_DIR/export"
~~~

Export reads only the stores of the optimization it exports. Since T-229
`--optimize` records them in `optimization.json` under `stores` (a path such
as `doe`, `infill1`, `verify` or `verify/fallback`, with the run token, the
mesh and the rows it planned). For an older `optimization.json` the stores
are derived from the layout (`doe/`, `infill*/`, `verify*/` under the
workdir), and only rows whose `job.json` mesh matches the optimization's
`mesh` (verify stores: `verify_mesh`) are read. `history/` archives and
`pilot-*` folders are never read. Export prints the rows read from each store
and what it skipped; the same counts are in `export_manifest.json` under
`scope`.

A row marked done whose `result.json` is missing or unparsable is written to
`results.csv` with status `missing_result` and the reason, and the report's
failure taxonomy counts it. Export fails on such a row only when it is the
chosen design or a verify run the selection depends on; the message names
the run, the store and the path.

After a finished chain the Run tab keeps the last sampling stage's final
counts under the bar (for example `Optimize: DOE 24/24, verify 1/1`), or
hides the line; a failed export shows `export failed: <reason>` and the
chain stops there.

### Mesh convergence (Convergence mode, F-03)

After optimize, the Run tab's **Convergence** mode (or `--converge`) re-solves
the chosen optimum and the baseline (the export's baseline rule) at three mesh
levels of the study order: h0 (the study mesh size), h0/1.5 and h0/2.25. The
order is never changed. Before anything starts, the plan shows per level the
size, estimated elements, memory per run, minutes and the memory guard's
decision, and the total time; Start shows that cost line in the status. When
the finest level does not fit in memory the plan uses the largest smaller
ratio that does (down to 1.15) and says `finest level limited by memory
(ratio 1.27)`; when nothing fits it refuses with the size that would fit.
The finest level runs one target alone first (probe), then the other.

**Probe-and-re-plan (T-245, G-129).** Levels run coarse to fine and each one
is re-planned from the measurements just taken before it starts:

- with no measurement yet for the study's order and contact type, L1 is the
  probe (its largest target alone first). A finer level the default basis
  cannot admit is shown as `deferred: re-planned after L1 is measured`, not
  refused, and the ratio is not lowered for it;
- before L2 (and L3) starts, the guard re-plans from the measured records of
  the solved levels (`convergence: re-plan: ...` lines). The level is admitted,
  or refused with the measured numbers BEFORE any of its runs starts (never
  mid-solve); the finer levels are then not started and `convergence.json`
  records them as refused (verdict inconclusive). When a finer level cannot
  fit even at its lower bound, the next level is not solved for nothing; the
  message names a ratio that may fit (`--converge-ratio R --resume` keeps L1);
- the guard is never bypassed and the reserve is unchanged; a plan with a
  measured basis still lowers the ratio when its finest level cannot fit.

The plan table has a `basis` column (default/measured), a `memory basis:`
line and the probe-and-re-plan note.

~~~bash
./runner/optifem-run run_study.py --study "$STUDY" --workdir "$RUN_DIR" \
  --converge --plan-only            # plan and cost only, solves nothing
./runner/optifem-run run_study.py --study "$STUDY" --workdir "$RUN_DIR" \
  --converge --workers 2 --threads-per-worker 1
~~~

Levels are stored in `$RUN_DIR/convergence/L<n>-<size>mm/` (own store and
result signature per level; never read by export, the surrogate or the
direct selection). `$RUN_DIR/convergence.json` holds per level the size,
order, elements, wall time and peak RSS, and per target and quantity (max
displacement, mass, max von Mises overall and per part, min FOS) the values,
the Richardson extrapolation, % change, observed order p (clamped to
[0.5, 2 x order]), GCI (Fs = 1.25), verdict and flags. A quantity whose step
grows on refinement (or p < 0.5) is `no converged value (singular)` and never
gets a percentage; the location of the max-stress node (contact surface,
edge of the contact patch, support, load) is recorded. Verdicts: converged /
not converged / singular-only / inconclusive (a missing level). If a target
is not converged the recommendation names the finest admitted size and the
cost of re-running the top 3-5 feasible finalists; nothing is applied (use
Mesh Apply). Stop and Resume work as for optimize: Resume re-runs only the
missing levels. Convergence is not part of Full chain. The Results box shows
one line (for example `Convergence: displacement ✓ 1.2% · stress
singular (contact) · FOS 2.1 Body001`); the tooltip has the table.

### Orthotropic materials and material axes (T-251, G-016)

A materials table row is orthotropic when E1, E2, E3, nu12, nu13, nu23, G12,
G13, G23 are all filled and E/nu are blank (mixing both kinds in one table is
fine). 1 is the fibre direction. nu_ij is the CalculiX/Abaqus convention:
strain in j over strain in i under a stress in i, so nu21 = nu12 E2/E1. A row
is refused on import (row and column named) and by the deck writer unless the
moduli are positive, |nu_ij| < sqrt(E_i/E_j) and the compliance is positive
definite. `yield` is the longitudinal yield and is used for FOS as before.

The deck writes `*ELASTIC, TYPE=ENGINEERING CONSTANTS` with eight constants
on the first line and `G23, temperature` on the second (the CalculiX 2.21
layout; nine values on one line crash ccx 2.21, a 6 + 3 split stops it with
exit 201 - the old G-016 failures). Isotropic decks are unchanged.

Each part chooses how material axis 1 lies (study.json, parts[]):

    "material_axis": {"kind": "global"}                       1/2/3 = X/Y/Z
    "material_axis": {"kind": "axis", "direction": [x, y, z]} 1 = that vector
    "material_axis": {"kind": "cylinder_axis"}                1 = the axis of
                     the part's largest cylindrical surface, found on the CAD
                     of every variant (a bamboo tube: its leg axis)

Every oriented part gets its own `*ORIENTATION, SYSTEM=RECTANGULAR` (1 = the
direction, 2 = the global axis least aligned with it made perpendicular, 3 =
1 x 2), so the two legs of a bent joint each follow their own axis. A
rectangular system makes 2/3 fixed directions across the tube rather than
radial/tangential; with E2 = E3, G12 = G13 and nu12 = nu13 (the shipped
bamboo row) the tube's bending and axial response do not depend on that
choice (T-251 rotation check: skew tube = X tube within 0.0001 %). A
`cylinder_axis` part without a cylindrical face fails with P014 (use `axis`);
the worker log prints `material axis <part> (<kind>): x, y, z`. The Material
dialog offers `global` and `cylinder_axis` (the old name `cylindrical` is
read as `cylinder_axis`); `axis` is set in study.json.

The bundle ships `Mod/OptiFEM/resources/materials/materials.csv`: the
operator's standard rows plus `Bamboo_Moso (orthotropic)` (E1 12000, E2 = E3
1000, nu12 = nu13 0.30, nu23 0.40, G12 = G13 800, G23 300 MPa, density 630,
yield 45). OptiFEM never reads it during a solve: copy the row into the
study's own materials table, then set the bamboo parts' material to
`Bamboo_Moso (orthotropic)` and their axis to `cylinder_axis`. The isotropic
`Bamboo_Moso` row stays the default. The transverse and shear values are the
hub's conservative defaults (no complete Moso data set could be accessed);
see the T-251 report for the comparison on the bent joint.

### Factor of safety per part

FOS is computed per part: yield of the part's material (the `yield` column
of the study's materials table, the same rule as the Constraints tab) divided
by that part's peak von Mises. Study-level keys (`yield_mpa`,
`material.yield_mpa`, `optimization.limits.yield_mpa`) override every part.
min FOS is the lowest over the parts and names the governing part and
material. A part without a yield prints `FOS skipped for <part>: no yield in
materials table`; the other parts still compute. `results.csv` has
`min_fos` and `fos_governing_part`; the report has a Factor of safety
section; the ParaView FOS field uses the governing (lowest) part yield.

### Stress measure and per-part limits (B-007, T-247)

The raw peak von Mises of a part is singular where a tie/contact interface
ends on a free surface (plate ends, plug ends, sleeve ends), at the fixed
face and at the loaded face: it grows when the mesh is refined. A study can
judge stress by a measure that converges (Constraints tab, `Stress check`):

```json
"optimization": {
  "stress_measure": {"kind": "peak_away_from_edges", "d": "auto"},
  "stress_limit":   {"kind": "per_part_fos", "fos": 2.0},
  "limits": {"max_displacement_mm": 50.0}
}
```

- **M1 `peak_away_from_edges`**: per part, the peak nodal von Mises farther
  than `d` from the part's singular zones: (a) the boundary edges of its
  tie/contact interface region where it meets a free surface, (b) its
  fixed-support face(s), (c) its load face(s). Bolt holes and other real
  concentrations are kept unless they are such an edge. `d` per zone =
  max(2 x the local mean element edge, the part's wall thickness 2V/S: the
  thickness of a tube wall or plate, the radius of a solid bar); `"d": 12`
  fixes it in mm. A verify run keeps the zones (d in mm) of the DOE row it
  verifies and a convergence level those of the coarsest level, so the same
  quantity is compared on every mesh.
- **Hole rims (T-250, G-140)**: a tie edge whose interface is a HOLE BORE of
  the part (a cylindrical tie surface lying inside the part: concave, its
  radius at most half the part's extent around the bore axis, e.g. a plate's
  sleeve recess or a bolt bore through the bamboo or a plug; a tube's own
  bore or a plate face wrapped round a tube is not a hole) is a `hole rim`
  zone with d = 2 x the local element size and NO wall-thickness floor, so
  the hole concentration beyond d is judged by M1. Other tie edges keep the
  rule above. Each part with hole rims reports `hole_rims`, `hole_rim_d_mm`
  and its hole-rim value `hole_rim_mpa` (peak outside d within 2 d of a rim,
  part of M1). Stored checks computed before this rule (version 1) are
  recomputed where `job.inp`/`job.frd` are; elsewhere they are kept with a
  warning (rescore where the raw files are). The scoring signature is
  unchanged, so no row is re-solved. Bent joint (evidence T-250): only the
  plates have hole rims (6 each, the sleeve recesses); at the 9/7.2/5.76 mm
  order-2 levels 2h (10.6-11.4 mm) is already above the plate thickness, so
  no part's M1 changed. A part whose nodes are all in its
  zones has no M1: its M2 stands in, with a note; more than 30 % excluded
  prints a warning.
- **M2 `percentile`**: the 99.5th volume-weighted percentile (`"p"`).
- **`raw`** (default): the raw peak as before.
- **`per_part_fos`**: limit of each part = yield of its material (materials
  table, the FOS rule) / FOS; `single` (default) uses
  `limits.max_stress_mpa` for every part. A row is feasible when every part's
  measure is within its limit and the displacement within its limit; the
  governing part (largest measure / limit), the utilisation and FOS per part
  (yield / M1) are recorded. Raw peaks and M2 are always recorded beside.
- The measures are stored in each row's `result.json` (`results.stress_check`)
  and the stress scoring is part of the result signature (studies with the
  default raw scoring keep their signatures). `results.csv` gains
  `<part>_raw_mpa`, `_m1_mpa`, `_m2_mpa`, `_limit_mpa`, `_fos`,
  `_excluded_fraction`, `stress_governing_part`, `stress_utilisation`; the
  report gains a `Stress check` section (table and a figure of the excluded
  zones on the optimum); convergence assesses M1 per part.
- **Re-score without solving**:
  `runner/optifem-run run_study.py --study <study.json> --workdir <folder> --rescore`
  recomputes every solved row from its `job.inp` + `job.frd`, re-signs it,
  updates `optimization.json` (`feasible` rescored, `feasible_at_solve` kept)
  and writes `rescore.json`. Rows whose raw files stayed on the offload host
  are listed as `needs re-solve` (run `--rescore` there on a copy of the
  remote work folder), never defaulted.

## 6. Report

Report needs `--export-dir` (or `--workdir` when the export lives in
`<workdir>/export`). Run the report on the host; FreeCAD is not required:

~~~bash
python3 run_study.py \
  --report \
  --export-dir "$RUN_DIR/export" \
  --report-dir "$RUN_DIR/report" \
  --report-backend auto \
  --paraview auto
~~~

With TeX installed this writes `report.pdf`; if pdflatex is not visible
inside FreeCAD the same command writes `report.html` and says why.

**No feasible design (T-250, G-127).** When the optimization found no
feasible design (`optimization.json` status `no_feasible_design`), export
still works: it writes the baseline and the CLOSEST design (smallest worst
utilisation = max(governing part's measure / limit, displacement / limit)),
labelled `closest design (not feasible)` in `export_manifest.json`
(`selection`), `optimum.json` and `vtu_manifest.json` (file names are
unchanged). The report then opens with `No feasible design` and a table of
the closest designs with their governing part, worst utilisation and margin,
and the design section is headed `Closest design (not feasible)`. With a
feasible optimum nothing changes.

**FOS figures (T-250, G-119).** The ParaView FOS figure annotates each
model's per-part minimum FOS with its part and material (for example
`min FOS 1.35: Bamboo_Short (Bamboo_Moso)`), the value of the report's
per-part table, not the minimum of the display field. The colour scale is
still clamped at 10 and its bar says so (`Factor of safety [-] (colour
clamped at 10)`).

### Moved or copied study folders

The report reads only the export folder it is given. `optimization.json` and
`study.json` are found from that folder, not from absolute paths stored at
export time, so a study folder can be moved or copied and reported again
without re-exporting. For each file, the first match below is used:

1. `workdir_rel` / `study_rel` in `export_manifest.json`, resolved against the
   given `--export-dir`. Exports from T-219 onwards write these fields.
2. Older exports without those fields: the run folder is the export folder's
   parent when it holds `optimization.json`. `study.json` keeps its stored
   position relative to the stored run folder.
3. The stored absolute path, used only when 1 and 2 do not exist. This is
   reported as a fallback.

If the stored absolute path still exists but holds different content (for
example, the original folder after a copy), the copy's file is used and one
`report: note:` line names both. Every report prints
`report: sources optimization.json=... study.json=...` and adds a **Data
sources** section. The section gives each path relative to the report folder,
its sha256, and whether a fallback was used. `report_manifest.json` records the
same under `sources`. If neither file can be found, the command fails and
names the export folder and every path it tried.

### Generate Report button (Run tab)

The Run tab's **Generate report** button runs the same job as the CLI above:
it exports only when `export/export_manifest.json` (and its VTUs) are missing,
renders the ParaView figures, then builds the report. It runs in a worker
thread, so the panel stays responsive; the progress bar and stage line show
export, figures, render, PDF, and HTML, and **Cancel report** stops the
renderer child only (FreeCAD stays alive).

Backend order is PDF first, HTML only if pdflatex fails. On fallback the panel
shows the pdflatex reason (last 20 lines), the produced path, and the figure
count. **Open report folder** opens `export/report` with the desktop service,
falling back to `xdg-open`/`open`/`explorer`; if the snap portal refuses, the
absolute path stays visible and **Copy path** copies it. The figure list shows
every PNG under `report/figures` with its backend (ParaView or matplotlib) and
variant (warped, undeformed, or n/a).

### Apply optimum and Restore (Run tab)

**Apply optimum** writes the chosen values to `study.json` and to the bound
FreeCAD document, after backing the study up to
`<appdata>/OptiFEM/backups/study-<key>-<UTC>.json` (`<key>` is a short hash
of the study's absolute path; a `.meta` sidecar records the study path and
the backup's SHA-256). Each apply is pushed onto a `history` stack in
`applied_optimum.json` beside the study, with the backup, its SHA-256, the
study hashes before and after, and the model values before and after.

The Apply optimum window lists every chosen parameter. Fixed parameters
(`"fixed": true` in the study) are shown as `<id> (fixed)` in grey and are
**unticked** by default; variable parameters are ticked. Fixed parameters
are never written: if you tick one, Apply refuses with
`<id> is fixed; cannot apply ...` and nothing changes. The Apply and the
Restore windows size themselves to show the whole parameter table (up to
90% of the screen; beyond that the table scrolls and the window can be
resized).

**Restore original parameters** puts *this* study and its model back to the
values from before the **first** Apply optimum in the study's history: one
click undoes every apply, not one apply per click. It is enabled only when
this study has a restorable apply; its tooltip says how many applies it
undoes and when the first one was. The confirmation (titled *Restore
original parameters*) says how many applies are undone and the time of the
first, lists each parameter as current -> original (the first apply's
recorded values), the target document with its values current -> original,
and any drift. Restore then:

1. keeps one copy of the current `study.json`
   (`study-<key>-<UTC>-prerestore.json`);
2. writes the **oldest** apply's backup back to `study.json` and verifies
   its SHA-256;
3. reverts the document the applies changed (matched by file name, then by
   name; opened from its file if it is closed; never another document):
   every bound value goes back to the value recorded before the earliest
   apply that touched it, and the read-back is verified;
4. clears the whole history stack and removes the marker.

Any failure rolls both the study and the document back and leaves the
history untouched. If `study.json` was edited after the newest apply,
Restore refuses unless you confirm **Restore anyway** (your edits are lost;
the pre-restore copy keeps them). If the document cannot be found, only the
study is restored and the status says `model not restored: <reason>`.
On success the status reads `Restored original parameters (undid N
apply/applies since <time of first apply>): study and model restored`, the
Run, Study, Parameters and Constraints tabs re-read `study.json`, and you
are offered to save the reverted document.

**Model notes.** After Apply optimum and after Restore, the Run tab checks
the changed objects and their dependents. A problem that was already in the
CAD model before the first apply (for example an invalid PartDesign shape)
does not block; it is shown in the Run tab under the buttons, in the
warning colour, and logged, e.g. `Model note: Hardwood_Connector (Pad001)
shape is invalid at these values — this comes from the CAD model, not
OptiFEM; FreeCAD may print makeElementFace warnings in the Report view.`
On `test-1.FCStd` this happens at the original values (OD 50, wall 10):
the Ø30 circle in `Sketch002` coincides with the projected bamboo bore, so
`Pad001` is invalid in the model itself.

**Console rule (G-097).** Apply also reads FreeCAD's console while it
recomputes the model: a new `makeElementFace: resulting face is invalid`
blocks the apply. FreeCAD 1.1 has no Python console observer, so the
console is read from FreeCAD's own terminal output (shown again
afterwards). The rule is relative to the unchanged model: Apply first
recomputes the touched objects at their current values and records that
console; a face warning the model already printed (Pad001 on
`test-1.FCStd`) is a non-blocking `pre-existing:` note, only additional ones
block. Where the console cannot be read (no `Console` observer) the record
says `console_capture: unavailable` and the volume/validity checks alone
decide.

Untagged
`study-<UTC>.json` files from older bundles are never chosen
automatically. Backups are pruned to the newest 10 per study, never
deleting one that the history still references. Each restore is logged in
`<appdata>/OptiFEM/logs/apply_optimum.log`.

## 7. Expected results

- Pilot: `completed=8 failed=0`, exit code 0.
- Campaign: a Pareto front in the run database and `optimize/summary`.
- Export: CSV, VTU and PVD files under `$RUN_DIR/export`.
- Report: `report.pdf` when TeX is vendored, otherwise
  `report.html` plus `report_manifest.json`; with ParaView
  available, six PNG figures without any yield (baseline/optimum x warped
  displacement, undeformed displacement, von Mises) or eight with a yield
  from the materials table or the study (adds undeformed FOS). The manifest
  labels each figure warped or undeformed. With `convergence.json` the
  report adds a Mesh convergence section.
- Install: `ParaView PV_OK: host=1 snap=1` when both environments exist,
  and `in_snap_selftest ok` when the vendored libraries are self-contained.
  If it prints `in_snap_selftest failed: <soname>`, the Run tab shows
  `ParaView unavailable inside FreeCAD: <soname>` and still builds HTML with
  the matplotlib figures. Inside FreeCAD, PDF needs a vendored pdflatex under
  `vendor/tex`; otherwise the report is HTML and says
  `PDF unavailable in FreeCAD: pdflatex not visible`.

## 7a. Offload with Docker (F-04)

Solving (pilot, optimize with DOE/infill/verify, convergence) can run on
another Linux x86_64 machine with Docker. Export and Report always run here,
after the import. T-241: the runner is a **slim image** `optifem-runner:0.2.1`
(OS, system libraries, entry point, addon; ~0.7 GB loaded) plus the
**toolchain folder** `optifem-toolchain-fc1.1.4-gmsh4.13.1-ccx2.21-r1`
(FreeCAD 1.1.4, gmsh 4.13.1, ccx 2.21; ~3.3 GB unpacked) that lives on the
remote's large drive and is mounted read-only into every container, so the
Docker root (often a small `/`) barely grows. The image tar and the toolchain
tar travel once per remote; then only the job package and the result zip.
Both tars are built here (`tools/offload/build_image.sh`, then
`tools/offload/build_toolchain.sh`, into `dist/offload/`, each with a
`.sha256`) and installed for the CLI/agent with
`run_study.py --offload-install-artifacts dist/offload` (into
`<app data>/OptiFEM/offload/`).

**Runner image 0.2.1 (T-256).** Job packages now ask for `optifem-runner:0.2.1`: the same
slim image rebuilt with the current addon and the fixed `freecadcmd` wrapper (G-130: no exported
`PYTHONHOME`, so system `python3` children started by FreeCAD work). The toolchain folder
`optifem-toolchain-fc1.1.4-gmsh4.13.1-ccx2.21-r1` is unchanged: do not set it up again. SSH offload
uploads and loads 0.2.1 by itself on the first Start (about 137 MB). On a real cluster, copy
`optifem-runner-0.2.1.tar.gz` (+ `.sha256`) instead of the 0.2.0 tar and rerun `slurm/build_sif.sh`
(it builds `optifem-runner-0.2.1.sif`). Packages already queued or exported earlier still ask
for `optifem-runner:0.2.0`: keep that image/tar/SIF available until you confirm no such package
is still to run, then remove it.

**Here (FreeCAD):** Run tab > Offload > **Export package…** uses the current
mode (Full chain = pilot + optimize; Convergence needs optimize in the same
package) and the current settings; workers and threads are sized on the
remote. It shows one line with what will run and the package size, then asks
where to save `optifem-job-<study>-<token>.zip`. CLI:

~~~bash
./runner/optifem-run run_study.py --study "$STUDY" --offload-export ./ \
  --offload-stages pilot,optimize --optimize-samples 24 --selection direct
~~~

**Remote (Docker), once per remote:** keep `/data` and the toolchain on a
large drive; check both `.sha256` first. The loaded slim image takes about
0.7 GB under /var/lib/docker; the toolchain folder ~3.3 GB on the big drive.

~~~bash
BIG=/mnt/<big>/optifem; ID=fc1.1.4-gmsh4.13.1-ccx2.21-r1
sha256sum -c optifem-runner-0.2.1.tar.gz.sha256 optifem-toolchain-$ID.tar.gz.sha256
docker load -i optifem-runner-0.2.1.tar.gz
# the container folder the image expects the toolchain at (its label)
TCM=$(docker image inspect -f '{{index .Config.Labels "org.optifem.toolchain_mount"}}' optifem-runner:0.2.1)
mkdir -p $BIG/toolchain/$ID.partial
tar -xzf optifem-toolchain-$ID.tar.gz -C $BIG/toolchain/$ID.partial --strip-components=1
docker run --rm --network none -v $BIG/toolchain/$ID.partial:$TCM:ro \
  optifem-runner:0.2.1 verify-toolchain --full     # every file against MANIFEST.sha256
mv -T $BIG/toolchain/$ID.partial $BIG/toolchain/$ID
~~~

**Each job:**

~~~bash
TC=$BIG/toolchain/$ID
# memory limit: MemAvailable minus max(1 GB, 10 %), whole GB (e.g. 14g on 16 GB free)
MEM=$(awk '/^MemAvailable:/{a=$2/1048576; h=(a*0.1>1)?a*0.1:1; printf "%dg", a-h}' /proc/meminfo)
docker run --rm --name optifem-<token> --user $(id -u):$(id -g) --memory $MEM \
  -v $TC:$TCM:ro -v $BIG:/data -v $PWD:/job:ro optifem-runner:0.2.1 \
  run /job/<package>.zip --workdir /data/<name>
~~~

- The image expects exactly that toolchain id (label `org.optifem.toolchain`)
  mounted at its label `org.optifem.toolchain_mount`. Before run/resume/plan the entry point
  checks the mount (TOOLCHAIN.json id, MANIFEST.sha256 intact, sha256 of
  FreeCADCmd, gmsh and ccx) and refuses with ONE line (exit 2) when it is
  missing, another id or damaged, e.g. `optifem-job: refused: toolchain at
  <mount> is damaged: ccx/bin/ccx (ccx) sha256 differs from
  MANIFEST.sha256 (run optifem-job verify-toolchain --full)`.
  `... optifem-runner:0.2.1 verify-toolchain --full` checks every file.
- FreeCAD's writable state goes to a private HOME and /tmp inside the
  container; the toolchain is never written.
- The check kit (`dist/offload/check-kit/`, `bash run_checks.sh
  <image tar> <DATA> [--toolchain <toolchain tar>]`) unpacks the toolchain
  once into `<DATA>/toolchain/<id>` the same way and mounts it in every run.

- Resources are automatic: no `--cpus` (all cores). For each phase (pilot,
  DOE/infill, verify, convergence) the runner sets workers = min(cores − 2,
  floor(memory budget / per-run estimate)) with the memory guard's own numbers
  (largest planned design, mesh size and order, reserve unchanged; the budget
  is MemAvailable capped by the `--memory` limit), and threads per worker =
  floor((cores − 2) / workers). After the probe sample measures memory the
  remaining samples use the re-planned workers and threads. Each phase logs one
  line, e.g. `resources: 6 workers × 1 thread (memory: 1.9 GB/run, 12.4 GB
  budget; cores 12 − 2)`, also in progress.json and the result manifest.
  Explicit workers/threads in a package (CLI `--offload-workers/-threads`) win.
- Plan without solving: `docker run --rm --memory $MEM -v $TC:$TCM:ro
  -v $PWD:/job:ro optifem-runner:0.2.1 plan /job/<package>.zip`.

- Status (another shell): `docker run --rm --user $(id -u):$(id -g) -v
  $BIG:/data optifem-runner:0.2.1 status --workdir /data/<name>`
  (add `--json`).
- Stop: `docker stop -t 60 optifem-<token>` (SIGTERM is a Stop: solver
  processes end, rows stay resumable, the result zip is still written with
  status `stopped`), or `... optifem-runner:0.2.1 stop --workdir /data/<name>`.
- Resume on the same /data: `docker run --rm --name optifem-<token> --user
  $(id -u):$(id -g) --memory $MEM -v $TC:$TCM:ro -v $BIG:/data
  optifem-runner:0.2.1 resume --workdir /data/<name>`.
- Rollback: the 0.1.x images carried the toolchain inside;
  `dist/offload/optifem-runner-0.1.{0,1}.tar.gz` are kept (no toolchain mount;
  `--offload-image optifem-runner:0.1.1`).
- The result zip is `/mnt/<big>/optifem/<name>/optifem-results-<token>.zip`
  (an earlier one moves to `previous/`). `run ... --full` puts every file in
  it; by default it holds the stores, result.json/mesh_meta.json of every
  sample, logs, optimization/convergence records and the raw solver files
  local export needs (optimum, baseline candidates, verify, convergence
  levels).
- The memory guard runs inside the container with MemAvailable capped by the
  `--memory` limit (reserve unchanged); the cap is built into the guard's
  reader, so it holds for a plain `run_study.py` in the container too (G-120).
  `--allow-memory-overcommit` is never used. The runner refuses to start when free disk under `/data` is short and
  prints the sizes.

**Back here:** Run tab > Offload > **Import results…** (or
`run_study.py --import-results <zip> [--into <dir>]`). It checks the zip and
every sha256, refuses when the local study.json, model or materials table
changed since the package was exported (it names the files), and extracts into
a new folder `<study folder>/run-offload-<token>` (never overwritten), with
remote paths rewritten. It then offers to make that folder the working folder;
Export, Report, Apply optimum and the convergence section work as for a local
run, and Resume finishes a stopped remote job locally.

## 7b. Offload over SSH (F-04, T-240)

The same package and runner image, driven from here over SSH: Start runs the
solving stages in Docker on the remote while the Run tab shows progress and
ETA as for a local run; Stop and Resume work; when solving finishes the
result zip is fetched and imported into a new `run-offload-<token>` folder,
which becomes the working folder, and a Full chain then runs Export and
Report here.

**Needs:** `ssh <host>` works without a password (key in ssh-agent or
`~/.ssh/config`; the host key accepted once); Docker on the remote usable by
that user; a remote folder on a large drive; here, the slim image tar
`optifem-runner-0.2.1.tar.gz` (+ `.sha256`, `optifem-runner-0.2.1.versions.txt`)
and the toolchain tar `optifem-toolchain-<id>.tar.gz` (+ `.sha256`,
`optifem-toolchain-<id>.json`) for the first Start on a new remote. They are
looked up (G-123) in `OPTIFEM_RUNNER_DIR` when set, then
`<app data>/OptiFEM/offload/` (where `--offload-install-artifacts <dir>` and
the install step put them), then the repo's `dist/offload/`.

**Inside the FreeCAD snap ssh cannot run** (strict confinement; ~/.ssh is
hidden). Start the offload agent once per session in a normal terminal; the
Run tab hands its SSH work to it (spool folder in the OptiFEM app data):

~~~bash
python3 <installed addon>/cli/run_study.py --offload-agent
~~~

The installed addon is `Mod/OptiFEM` in FreeCAD's app data (the snap's
common folder).

**Launcher (G-122).** `install.sh` also adds **OptiFEM offload agent** to the
applications menu (`~/.local/share/applications/optifem-offload-agent.desktop`,
`Terminal=true`, `Exec=python3 <installed addon>/cli/run_study.py
--offload-agent`): open it, keep the terminal window open, Ctrl-C stops the
agent. The "Offload agent not running" dialog names it too. Nothing starts
the agent at login unless you ask: `./install.sh
--offload-agent-autostart=yes` writes
`~/.config/autostart/optifem-offload-agent.desktop` (the same terminal
window at login), `--offload-agent-autostart=no` removes it, and a plain
install leaves your choice as it is. There is no systemd unit.
`uninstall.sh` removes the launcher and the autostart entry (only files
OptiFEM wrote).

**When the agent is not running (T-248, G-141).** Before every SSH action
(Test connection, Start, Stop with no live poller, Resume, re-attach on
reopen) the Run tab checks the agent: a heartbeat younger than 15 s in
`agent.json` AND, where it can be read, a live agent pid (a Ctrl-C'd agent
marks itself stopped). If it is not running a non-modal dialog **Offload
agent not running** opens at once (nothing waits): one line why (the snap
cannot run ssh), the exact command in a selectable field with **Copy
command**, **Retry** and **Cancel**; the action's line says `Offload agent
not running — start it, then Retry`. Start the agent in a terminal, then
Retry: it continues the action as soon as the agent runs, waiting up to
10 s for its first heartbeat with a countdown (`Still not running` after
that). Cancel closes the dialog; nothing is started.

While a live agent works on the request the line shows `Waiting for the
offload agent… (n s)` with a **Cancel** button (next to Test connection, or
under the Status line for Start/Stop/Resume); the tooltip says what the
agent is busy with (`busy with call --offload-test for 12 s (request …)`).
Cancel withdraws a request the agent has not taken yet (a Test connection
is abandoned at once; a Start/Resume/Stop the agent already took still
reports its poller). If the agent stops during the wait the wait ends and
the dialog opens. The agent writes its heartbeat from its own thread every
2 s and names the request it is working on in `agent.json`, so a long Test
connection never makes it look dead.

**Run tab:** Offload > *Offload to*: **SSH host**, *Host*
(`user@solver-host` or an ssh-config alias), *Remote folder*
(`/data/optifem`). The three values are saved in
`<app data>/OptiFEM/config/settings.json` (never a password). **Test
connection** shows one line: cores, RAM, free space and the two pieces, e.g.
`…; Image ready · toolchain ready` or `…; Will upload image 0.3 GB and
toolchain 1.1 GB once` (the toolchain folder and any damage in the tooltip).
Then Start / Stop / Resume as usual:

- Start builds the package (current mode; Full chain = pilot + optimize),
  checks the remote (ssh, Docker, folder, disk, image, toolchain). On the
  FIRST Start on a remote it sets up what is missing: the image tar and the
  toolchain tar go to `<remote>/images/` (resumable, sha256 checked, one
  writer under flock; skipped when the same sha256 is there); the image is
  `docker load`ed — refused with a clear line, before any upload, when the
  remote Docker root lacks image size + 2 GB; the toolchain is unpacked into
  `<remote>/toolchain/<id>.partial`, its full manifest verified in a
  short-lived `--rm` container, then renamed to `<remote>/toolchain/<id>`
  (`<id>.verified` records it). A damaged or partial folder is never
  mounted (a damaged one is moved aside and set up again). Every later
  campaign moves only the job package. Then it copies the package to
  `<remote>/jobs/` and starts `docker run -d --name optifem-<token>
  --user <uid>:<gid> --memory <MemAvailable − max(1 GB, 10 %)> -v
  <remote>:/data -v <remote>/toolchain/<id>:<toolchain mount>:ro
  optifem-runner:0.2.1 run … --workdir /data/runs/<token>`. A container whose
  entry point refuses (e.g. a damaged toolchain) ends at once; the line names
  the reason.
  A local poller follows it and mirrors the remote progress into
  `<working folder>/offload-<token>/`; the status line says
  `Running on <host>`.
- Stop sends `optifem-job stop` into the container (the T-239 Stop: rows
  stay resumable), waits for the stopped result zip and fetches it to
  `offload-<token>/results/`. Resume restarts the job in the SAME remote
  folder (finished samples are reused), or just re-attaches when it still
  runs, or fetches when it already finished.
- A network drop or a closed FreeCAD never stops the remote job (the
  container is detached). Reopening FreeCAD re-attaches from
  `offload-<token>/offload.json`; Resume does the same. A container that
  vanished is named, and Resume continues.
- The remote workdir `<remote>/runs/<token>` is kept (raw solver files of
  ordinary DOE samples stay there); the finished container is removed.

**Convergence alone after an optimization (T-245, G-136).** When the
optimization ran here or was imported (`run-offload-<token>`), Convergence
mode with *Offload to* SSH host (or `--offload-stages converge
--converge-source <working folder>`) packages what converge needs from that
working folder under `seed/work/`: `optimization.json` (the chosen optimum),
`design-volumes.json`, a consistent snapshot of every study store with its
measurement records (T-250, G-139: back-filled from the runs table and run
folders for stores written before T-245, so a seed never reports 0 records
for measured rows), and each variant's `job.json`, `result.json` and
`mesh_meta.json` (no raw solver files). The remote stage gets
`--converge-seed auto`, copies the seed into its empty work folder and runs
converge alone. The result zip brings `convergence.json` and `convergence/`
(level stores with their measurements and the raw files export needs) back
into the SAME working folder (paths rewritten; the job records in
`offload/converge-<token>/`), so Export, Report and the Run tab's Convergence
line work there. The import never overwrites: it is refused when the folder's
`optimization.json` changed since the package was built.

**Converging again in place (T-250, G-139).** A folder that already holds
convergence results is continued, not refused: add `--resume` (or change
`--converge-ratio`/`--converge-levels`/the mesh; the same plan without
`--resume` is refused with that hint). The seed then also carries the
finished levels (`convergence/L*/` stores, measurements and `result.json`,
marked pruned; raw files stay here) and the remote stage gets `--resume`, so
every level whose signature still matches is kept (no solve). The import
archives the old `convergence.json` as `convergence.<utc>.json` and merges
the levels: a new level comes in, a level the folder already has is kept
unless the import has more finished targets (the local one is then kept
aside as `<level>.previous-<utc>`); a finished level is never overwritten.
`--plan-only` shows reused levels (`reused: 2/2 finished, signature matches
(no solve)`). Locally, `--converge` in a folder with `convergence.json`
resumes on its own and archives the old file the same way. `--plan-only`
prints the whole level plan from the remote (levels, elements, memory per
level with its basis, guard decision, probe/re-plan note); the remote plan
runs the package's own addon in a short-lived `--rm` container. Bent joint,
8 mm order 2 at ratio 1.3, one worker:

~~~bash
python3 $R/Mod/OptiFEM/cli/run_study.py --offload ssh --host user@solver-host \
  --remote-dir /data/optifem --study "$STUDY" --workdir "$RUN2/offload-converge" \
  --offload-stages converge --converge-source "$RUN2" --mesh-size 8 --mesh-order 2 \
  --converge-ratio 1.3 --offload-workers 1 [--plan-only]
~~~

**CLI** (host python3, outside the snap; docs/CLI.md):

~~~bash
R=optifem-dev/optifem-src/optifem
python3 $R/Mod/OptiFEM/cli/run_study.py --offload-test --host user@solver-host \
  --remote-dir /data/optifem
python3 $R/Mod/OptiFEM/cli/run_study.py --study "$STUDY" --workdir "$STUDY_DIR/run/offload-1" \
  --offload ssh --host user@solver-host --remote-dir /data/optifem \
  --offload-stages pilot,optimize --optimize-samples 24 --selection direct --export --report
# another shell: --offload-status | --offload-stop | --offload-resume | --offload-attach
~~~

## 7c. Offload to a Slurm cluster (F-04, T-254)

A **Slurm package** is the same job package plus a `slurm/` folder of
scripts for a Slurm cluster with **Apptainer >= 1.2** (or Singularity). **No
CalculiX, gmsh or FreeCAD module is needed on the cluster**: the toolchain
folder ships ccx 2.21, gmsh 4.13.1 and FreeCAD 1.1.4. Every job runs the
runner image (as an Apptainer SIF built once from the image tar) with the
memory guard on; the guard reads the job's cgroup limit (`--mem`) and never
overcommits. The result zip and its import are the same as for Docker/SSH.

**Build it here.** Run tab > Offload > Offload to > `Slurm package…`
(single mode; you choose a folder; one line shows the README path), or:

~~~bash
./runner/optifem-run run_study.py --study "$STUDY" --offload slurm \
  --slurm-out "$STUDY_DIR/slurm" --slurm-mode array --slurm-max-array 8 \
  --offload-stages pilot,optimize --optimize-samples 24 --selection direct \
  --offload-workers 4 --offload-threads 1 --workdir "$STUDY_DIR/run"
~~~

- `--slurm-mode single` (default): one job runs the whole chain.
  `array`: a pilot job, one array task per DOE sample
  (`--array=0-(N-1)%max`), then a gather job (`--dependency=afterany`)
  that merges the complete tasks, runs infill/verify (and convergence) and
  writes the result zip.
- `--slurm-partition`, `--slurm-account`, `--slurm-time HH:MM:SS` (every
  job; default: the plan's estimate x 1.5, at least 30 min),
  `--slurm-max-array N` (default 8).
- Requests come from the job's plan: `--mem` = per-run peak x concurrent runs
  + the stage process + the guard's reserve; `--cpus-per-task` = workers x
  threads (array task: threads per run). The pilot is sized on the guard's
  default basis (nothing is measured inside the job before it); later phases
  on the measured basis of `--workdir` (the local working folder) when it
  has one. Default resources: 4 workers (at most the samples) x 1 thread.
- Output: `optifem-slurm-<study>-<token>.zip` and
  `optifem-slurm-<study>-<token>.README.md` beside it. The image tar and the
  toolchain tar are NOT in the zip; copy them once from
  `<app data>/OptiFEM/offload/` (with their `.sha256` files).

**On the cluster** (login node; the README in the zip has the same steps):

~~~bash
unzip -q optifem-slurm-<study>-<token>.zip -d optifem-slurm-<token>
cd optifem-slurm-<token>
bash slurm/check_cluster.sh                      # PASS/FAIL list, changes nothing
srun --mem=1G --time=5 bash slurm/check_cluster.sh --in-job
# edit slurm/env.sh once: OPTIFEM_HOME, OPTIFEM_SIF, OPTIFEM_TOOLCHAIN,
# OPTIFEM_WORK (scratch), OPTIFEM_APPTAINER_MODULE (default: apptainer)
bash slurm/build_sif.sh                          # once per cluster
bash slurm/setup_toolchain.sh                    # once per cluster
bash slurm/submit.sh                             # prints the job ids
bash slurm/submit.sh --resume                    # after a stop/failure/timeout
~~~

`scancel` (SIGTERM) and the `--time` limit stop a job like Stop (rows stay
resumable, a 'stopped' record is written). In array mode the gather reports
the missing indices and `submit.sh --resume` re-submits only those. The
result zip is `$OPTIFEM_WORK/<token>/optifem-results-<token>.zip`; import it
with Offload > Import results… or `--import-results`. The result manifest
records `runner: slurm (<mode>)` with the job ids and nodes.

**How the new subcommands reach the unchanged image.** The image's entry
point `optifem-job` runs `$OPTIFEM_JOB_PY`; every Slurm script sets it to the
package's own `addon/Mod/OptiFEM/cli/optifem_job.py` (the unzipped package is
bound read-only at `/job`). So `array-prepare`, `array-task` and `gather`
travel with the package and `optifem-runner:0.2.1` is not rebuilt.

**Not tested** (only emulated, see `tools/offload/slurm_emulator.py`, test
only): a real Slurm scheduler, a real `apptainer build`/`apptainer exec`, and
multi-node shared filesystems.

## 8. Cleanup

~~~bash
./uninstall.sh --yes --remove-paraview=yes --remove-tex=yes
rm -rf "$RUN_DIR"
~~~

This keeps `<appdata>/OptiFEM/backups`; add `--remove-backups=yes` to delete
the backups as well.

## Appendix: S3 hand calculation

The S1 cantilever fixture uses E = 210000 MPa, L = 200 mm, D = 20 mm,
d = 14 mm and P = 500 N. The worker prints `max_displacement_mm`
within 2% of 1.063 and `max_stress_mpa` within 2% of 120.
