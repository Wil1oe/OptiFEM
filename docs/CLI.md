# OptiFEM command line

Canonical form (one supported command, S7):

    runner/optifem-run run_study.py --study <study.json> [options]

Examples:

    runner/optifem-run run_study.py --study study.json --samples 16 --workers 4 --workdir runs/a
    runner/optifem-run run_study.py --study study.json --export --workdir runs/a --export-dir runs/a/export
    runner/optifem-run run_study.py --study study.json --status --json --workdir runs/a

## Why not freecadcmd run_study.py ...

FreeCAD's own option parser consumes every --option that follows the script
name, so the literal documented form fails before Python starts:

    $ freecadcmd run_study.py --study study.json --status --json
    unrecognised option '--study'
    $ echo $?
    1

--pass does not help: FreeCAD still parses the following options. The
documented freecadcmd -c form works, but the inline quoting is error-prone.
runner/optifem-run is that form, tested, with argument passing handled as JSON.

## What it does

1. Resolves the script relative to the repository root.
2. Finds freecadcmd, freecad.cmd, or FreeCADCmd.
3. Runs the script with FreeCAD's Python via runpy.run_path(..., "__main__").
4. Sets sys.argv to [script] + args, exactly as direct execution would.

Exit codes are the script's exit code. Missing script or launcher usage errors
return 2; no FreeCAD console binary returns 3.

## Mesh options (run_study.py)

- `--mesh-size MM` / `--mesh-order {1,2}`: override the study mesh for this
  invocation only. study.json is never written; `summary.json` and
  `optimization.json` record `mesh`, `mesh_source` (`cli`, `study` or
  `default`) and `verify_mesh`.
- `--mesh-advice --json` with `--study` (and optionally `--workdir`,
  `--samples`, `--workers`): prints `effective`, `recommended`, `basis`,
  `estimate`, `accuracy_band`, `warnings` and `verify_mesh` and runs nothing.
  The bounding box needs FreeCAD (use the launcher); without it the
  recommendation is `null` with the reason in `bbox_note`.
- `--report --allow-stale-mesh`: report results whose recorded mesh differs
  from the study's (refused by default with the re-run message).
- `--optimize --resume --plan-only` (T-233) with `--study`, `--workdir`,
  `--optimize-samples`, `--optimize-seed` and any mesh flags: prints which
  DOE samples would be reused (same result signature: mesh, contact model,
  model file, study inputs), which earlier results are ignored and why, and
  how many would run; `--json` adds the per-sample plan. Solves, migrates and
  writes nothing. T-235: samples whose result is incomplete are listed as
  `incomplete` (re-run) with the reason.
- `--export` / `--report` (T-237): a result that is incomplete (truncated
  `job.frd`, a result from an earlier solve, a chosen design not finished)
  is refused with the sample names and the stage to run instead, e.g.
  `baseline nominal model is incomplete: sample 1fa915f8: result incomplete
  (job.frd 80 B, truncated); run --optimize --resume first` (it used to say
  `re-run with Resume`, which looped when the recorded stage was export).
  The Run tab's Resume uses `run_study.optimize_completeness()` (the plan-only
  rules plus the infill/verify rows of `optimization.json`, read-only) to
  resume optimize first.

## Memory guard and Stop (run_study.py)

- Pilot, campaign, `--optimize` (and its verify runs) project the peak
  memory (per run x workers; the verify run separately) against
  `MemAvailable - max(2 GB, 15% RAM)`. Workers are reduced to fit; when one
  run cannot fit the launch exits 2 with `mesh X mm needs ~A GB per run; B
  GB available after reserve; try >= Y mm`.
- The verify run (T-250, G-128) is at the study order, size/1.5. It never
  refuses a launch: when it does not fit, the finest size between size/1.5
  and the study size that fits is used (`verify mesh limited by memory: X
  mm`, optimization.json `verify_mesh`/`verify_mesh_requested`/
  `verify_mesh_note`), and when not even the study size fits the verify is
  skipped (`verify_skipped`, the DOE row stands unverified). The offload
  resource plan shows the same for its `optimize verify` phase.
- No blind admission (T-231): the memory basis is kept per element order
  and contact / no contact. Without a measured peak for the requested
  combination the guard uses the defaults (350 MB + 20 KB/element at order
  1, 115 KB/element at order 2) with the estimated elements
  (`k x V / size^3`), reduces or refuses as usual, and runs the first sample
  alone as a probe (`optifem: memory probe: ...` in the log;
  `summary.json` `memory_probe`). Without any volume it admits 1 worker.
  When the probe's peak shows that no further run fits, the campaign exits 3
  with the rows pending.
- Largest design (T-232): `V` in `k x V / size^3` is the largest planned
  design (pilot/campaign samples; optimize DOE plus the parameter-range
  corners; each optimize phase re-checked with its own samples and mesh),
  from a temporary copy of the model, cached in
  `<workdir>/design-volumes.json`. Without the CAD: base volume x 2, said
  so. The message and `optifem: memory volume: ...` name the volume used;
  the probe is the largest planned sample; `summary.json` has
  `memory_volume` and `memory_probe.probe_sample`.
- `--allow-memory-overcommit`: launch anyway, with a warning. The Run tab
  never passes it.
- `--mesh-advice --json` includes `memory_plan` (per-run, total, verify,
  budget, reduced workers or refusal, `fit_size_mm`, `memory_source`
  `measured` or `default`, `probe`) and `memory_label`; the text output adds
  a `Launch guard (N worker(s) requested): ...` line. Without any run the
  estimate still gives elements and memory from the model volume
  (`time_per_run_s` is null until a run has been timed). T-232: the
  estimate is for the largest design in the parameter ranges;
  `estimate.design_range` and `estimate_base` give the base design beside
  it, `volume_basis` the volumes, and the text adds a `Per run [...]: ~A
  (base, ...) … ~B (largest design, ...)` line.
- `--stop --workdir DIR`: final. Writes `DIR/campaign/stop.flag`, kills the
  campaign, every recorded worker group (`campaign/workers.jsonl`) and its
  children (ccx), and any solver process whose cwd or command line is inside
  DIR; prints the killed pids and confirms none remain (exit 1 otherwise).
  `--status` then reports `stopped`; rows are pending for `--resume`.
- `--status [--json] --workdir DIR` (T-226): reads the live
  `<store>/campaign/progress.json` of the current stage (pilot run dir,
  campaign workdir, optimize `doe/`, `infill<N>/`, `verify/`) and reports
  `done/failed/running/pending/total` of THAT stage and phase, `reused`,
  `workers`, `phase`, `progress` (`eta_s`, `eta_low_s`, `eta_high_s`,
  `eta_basis` measured|estimate, `median_s`, `overall`, optimize `phases`),
  `heartbeat_age_s` (monotonic) and `stores` (per-store row counts, with
  rows of other runs separated). Export/report report `indeterminate: true`.
- `--resume` keeps finished samples and re-runs pending or interrupted ones,
  for campaigns and for `--optimize` (DOE, infill and verify rows). T-235: a
  finished sample is kept only with a complete result of its latest solve
  (status ok, same signature, run token of `job.json`, whole `job.frd`);
  others are re-run and listed (`N incomplete result(s) (re-run)`). Without
  `--resume` a launch is a fresh start: every planned sample is re-solved,
  its row reset to pending and its earlier `run/` kept in `run.previous/`
  before any worker starts. Any stage
  clears `campaign/stop.flag` only once it actually starts (after the memory
  guard and the input/lock/stale-mesh checks); a refusal leaves it.
- Exit records (T-225): a refused or failed stage writes
  `WORKDIR/campaign/exit.json` with `state` (`refused`, `failed`,
  `stopped`), `reason` (first line), `stage` (`campaign`, `optimize`,
  `export`, `report`) and `code` (X001 memory, X002 stale mesh, X003 inputs,
  X004 lock). Each stage start writes `campaign/stage.json` (stage, argv,
  `timeout_s`, `timeout_source`, resume).
- `--timeout SECONDS`: per-sample solver timeout; wins over
  `study.solver.timeout_s`, which wins over 1800 s. The effective value and
  its source are printed and recorded in `summary.json`/`optimization.json`.
  Timed-out samples fail with `S002`.
- `--threads-per-worker N` (default 1): ccx threads per worker
  (`OMP_NUM_THREADS`, `NUMBER_OF_CPUS`, `CCX_NPROC_EQUATION_SOLVER`,
  `CCX_NPROC_STIFFNESS`, `CCX_NPROC_RESULTS`). Checked against the usable
  cores with `--workers` (campaign) or `--optimize-workers` (optimize): over
  the limit is an error with the numbers (`2 workers × 8 threads = 16 > 12
  cores`, exit 2); over cores - 2 prints a warning only. Without `--workers`
  the formula worker count is capped to floor(cores / threads). Optimize
  verify uses min(cores - 2, threads x workers) threads per run (split when
  several verify runs share the machine). The memory guard may lower workers
  and keeps the threads. Recorded in `summary.json`, `optimization.json`,
  `campaign/stage.json` and `campaign/progress.json`; `--detach` forwards it.
- Every run records `peak_rss_bytes` (worker + solver tree) in `study.db`;
  the memory estimate calibrates from it. A run killed by the memory
  watchdog fails with `R001`.

## Mesh convergence (run_study.py --converge)

    run_study.py --study S --workdir W --converge [--converge-levels 3]
        [--converge-ratio 1.5] [--converge-targets optimum,baseline]
        [--workers N] [--threads-per-worker T] [--plan-only] [--resume] [--json]

- Needs a finished optimize in W (the chosen optimum of optimization.json;
  without one it refuses with one line). Targets: the optimum and the
  baseline (same rule as export).
- Levels: h0 = the effective study mesh size (with --mesh-size), then h0/r,
  h0/r^2 at the effective study order (never changed).
- Every level goes through the memory guard; the finest runs a probe first.
  A refused finest level lowers the ratio (largest admitted ratio >= 1.15,
  'finest level limited by memory (ratio x.xx)'); nothing admitted: exit 2
  with the size that would fit. --allow-memory-overcommit is refused.
- T-245 probe-and-re-plan: without a measurement of the study's order and
  contact type, L1 is the probe and finer levels the default basis cannot
  admit are 'deferred' (decided after L1 is measured), not refused. Before
  each finer level starts it is re-planned from the measured records
  ('convergence: re-plan:' lines) and refused with the measured numbers
  before it starts when it does not fit (the finer ones are then not
  started). The plan names its basis ('memory basis: measured: 2 runs,
  order 2, ties').
- --converge-seed DIR|auto: copy a packaged working folder (offload runner:
  auto = <study dir>/../seed/work) into an empty W first.
- --plan-only prints the plan (levels, elements, memory per run, minutes,
  guard decision, total) as text, or JSON with --json; solves nothing.
- Results: W/convergence/L<n>-<size>mm/ stores (own signature per level, not
  read by export or the surrogate), W/convergence.json (schema
  optifem/convergence/v1). --stop / --status / --resume work as for
  optimize; --resume keeps finished levels. T-250 (G-139): in a folder that
  already holds convergence.json, --converge resumes on its own (finished
  levels of the same signature are kept), archives the old file as
  convergence.<utc>.json, and --plan-only marks reused levels `reused: n/n
  finished, signature matches (no solve)`.
- Export copies convergence.json into the export (and the manifest) when it
  belongs to the exported optimum; the report then adds a Mesh convergence
  section.

## Offload (run_study.py --offload-export / --import-results, F-04)

    run_study.py --study S --offload-export OUT.zip|DIR/
        [--offload-stages pilot,optimize[,converge]] [--offload-workers N|auto]
        [--offload-threads N|auto] [--optimize-samples N] [--optimize-seed N]
        [--selection direct|surrogate] [--mesh-size MM] [--mesh-order 1|2]
        [--timeout S] [--converge-levels N] [--converge-ratio R]
        [--converge-targets LIST] [--json]
    run_study.py --import-results ZIP [--study S] [--into DIR] [--json]

- --offload-export writes optifem-job-<study>-<token>.zip (job.json schema
  optifem/job/v1, study/, addon/ with a sha manifest, README.txt) and solves
  nothing. Stages default to optimize with --optimize, converge with
  --converge, else pilot; export/report are refused (they run locally), and
  converge needs optimize in the same package unless --converge-source DIR
  names the local working folder with optimization.json (T-245): the package
  then carries its optimization, study stores and measurement records under
  seed/work/, and the import brings convergence.json and convergence/ back
  into DIR (never overwriting; job records in DIR/offload/converge-<token>/).
  T-250 (G-139): the seed back-fills missing measurement records; when DIR
  already holds convergence results, --resume (or a ratio/levels/mesh change)
  makes the seed carry the finished levels and the remote stage --resume; the
  import archives convergence.json as convergence.<utc>.json and merges the
  levels (a finished local level is never overwritten). The same plan
  without --resume is refused with that hint.
- --export with no feasible design (T-250, G-127): exports the baseline and
  the closest design (smallest worst utilisation), labelled `closest design
  (not feasible)` (export_manifest.json `selection`); the report states `No
  feasible design` and lists the closest designs with governing part and
  margin.
  Workers/threads default to auto (remote cores - 2, then the memory guard).
- --import-results checks the zip (integrity, manifest sha256s, job id) and
  the local study files against the package's sha256s (refused with the
  differing names), then extracts into a NEW folder (default
  <study folder>/run-offload-<token>), rewriting remote paths in stores and
  records. Exit 2 on a refusal.
- The container side is `optifem-job run|resume|status|stop|pack|plan` in the
  runner image (tools/offload/, RUN.md section 7a). `plan [package]` prints
  the per-stage workers/threads without solving.
- `--workers`, `--optimize-workers` and `--threads-per-worker` also take
  `auto` (what an offload package with auto resources passes): each phase
  starts at cores − 2 workers (convergence: at most 2), the memory guard
  lowers them to floor(budget / per-run estimate), and threads per worker are
  floor((cores − 2) / concurrent samples) at every launch (re-planned after
  the probe sample). One `resources: …` line per phase (log, progress.json).

## Slurm package (run_study.py --offload slurm, F-04 T-254)

    run_study.py --study S --offload slurm --slurm-out DIR|ZIP
        [--slurm-mode single|array] [--slurm-partition P] [--slurm-account A]
        [--slurm-time HH:MM:SS] [--slurm-max-array N]
        [--offload-stages pilot,optimize[,converge]] [--offload-workers N]
        [--offload-threads N] [--workdir LOCAL]   (plus the stage options)

- Writes optifem-slurm-<study>-<token>.zip (the job package + slurm/:
  README.md, env.sh, common.sh, check_cluster.sh, build_sif.sh,
  setup_toolchain.sh, submit.sh, and stage.sbatch (single) or pilot.sbatch,
  doe_array.sbatch, gather.sbatch (array)) and <zip stem>.README.md beside
  it. Nothing runs here; exit 2 on a refusal (e.g. array mode without the
  optimize stage).
- --workdir: the local working folder whose measured runs size the requests
  (T-245 measured basis); the pilot is sized on the default basis.
- Inside the jobs: `optifem-job array-prepare <package dir> --workdir`,
  `array-task --index I --workdir`, `gather --workdir` (exit 4: DOE samples
  missing; `slurm/submit.sh --resume`), plus run/resume as for Docker; they
  come from the package (OPTIFEM_JOB_PY), not from the image.
- `--optimize --doe-index I[,J]` (used by array tasks): solve only those rows
  of the DOE (the same Latin hypercube rows as the full run) and stop after
  the DOE; writes doe-task.json.

## Offload over SSH (run_study.py --offload ssh, F-04 T-240)

    run_study.py --study S --workdir LOCAL --offload ssh --host HOST --remote-dir ABS
        [--offload-stages pilot,optimize[,converge]] [stage options as for
        --offload-export] [--export] [--report] [--plan-only]
        [--offload-image TAG] [--offload-image-tar TAR] [--offload-prefix NAME-]
        [--offload-toolchain-tar TAR] [--offload-toolchain-dir ABS]
    run_study.py --workdir LOCAL --offload-attach | --offload-resume | --offload-stop
    run_study.py --workdir LOCAL --offload-status [--json]
    run_study.py --offload-test --host HOST --remote-dir ABS [--json]
    run_study.py --offload-upload-image --host HOST --remote-dir ABS
    run_study.py --offload-agent
    run_study.py --offload-install-artifacts DIR

- Uses the system ssh/scp with BatchMode=yes (never a password). HOST is an
  ssh-config alias or user@host; ABS an absolute remote folder (both
  validated: no spaces or shell metacharacters); remote commands are quoted.
- `--offload ssh`: package (into LOCAL), preflight (ssh, Docker, folder,
  disk, cores/RAM, image, toolchain), image upload + `docker load` when needed
  (refused when the remote Docker root lacks image size + 2 GB), T-241
  toolchain setup when needed (upload to ABS/images, unpack into
  ABS/toolchain/<id>.partial, full manifest verified, atomic rename), package
  upload, detached container `<prefix><token>` with `-v
  ABS/toolchain/<id>:/opt/toolchain:ro` (default prefix `optifem-`, or
  OPTIFEM_OFFLOAD_PREFIX), then follows it (progress mirrored into LOCAL so
  `--status --workdir LOCAL` works), fetches and imports the result zip into
  `<study folder>/run-offload-<token>`; `--export`/`--report` then run locally
  on that folder. LOCAL/offload.json records host, remote folder, container,
  token, image id, package sha256, times and state.
- T-244 (G-133): `--mesh-size`/`--mesh-order` apply to the remote solving
  stages AND to the local `--export`/`--report` (the report no longer refuses
  "computed with 7.5 mm; study uses 5 mm"). The override is stored in
  offload.json (`mesh_override`) and job.json (`settings.mesh`), so
  `--offload-attach`/`--offload-resume --export --report` and the Run tab's
  Full chain use it too; flags given on the follow command win.
- `--plan-only` with `--offload ssh`: preflight plus the remote resource plan
  (`optifem-job plan` in a short-lived container; nothing solved).
- `--offload-attach` follows the job of LOCAL again; `--offload-resume`
  re-attaches when it runs, fetches when it finished, else restarts it with
  `optifem-job resume` in the same remote folder; `--offload-stop` stops it
  and fetches the stopped zip (or asks the attached poller to).
- Exit codes of a follow: 0 imported, 1 failed, 2 refused (or import
  refused), 3 stopped, 4 container vanished, 5 connection lost for too long.
- T-241: the image is the slim `optifem-runner:0.2.0`; job.json records
  `runner_image` and `toolchain` {id, name, mount}. `--offload-test` reports
  both pieces (`Image ready · toolchain ready`, or `Will upload image … and
  toolchain … once`). `--offload-toolchain-dir ABS` mounts another remote
  toolchain folder (never set up automatically; the runner still checks it
  and refuses a damaged one). `--offload-toolchain-tar TAR` names the local
  toolchain tar. The 0.1.x images (`--offload-image optifem-runner:0.1.1`)
  carry their toolchain and get no mount.
- Tars are looked up (G-123) in OPTIFEM_RUNNER_DIR when set, then
  `<app data>/OptiFEM/offload/`, then the repo's `dist/offload/`.
  `--offload-install-artifacts DIR` copies the current image tar and
  toolchain tar (with `.sha256`, versions/facts files) from DIR into
  `<app data>/OptiFEM/offload/` after checking their sha256 (exit 2 when one
  is missing or does not verify).
- `--offload-agent` (system python3, outside the FreeCAD snap, which cannot
  run ssh) serves the Run tab's requests from `<app data>/OptiFEM/offload-agent/`;
  only these offload commands are accepted. Its heartbeat (`agent.json`,
  every 2 s) is written from its own thread and names the request it is
  working on (`busy`); Ctrl-C marks it stopped (T-248).
- OPTIFEM_OFFLOAD_TRACE=<file> appends every ssh/scp call (argv, rc, time) as
  JSON lines.
- OPTIFEM_OFFLOAD_IMAGE=<tag> and OPTIFEM_OFFLOAD_PREFIX=<name-> set the image
  and container prefix when no flag is given (the Run tab passes none; set
  them in the agent's environment).

## Bolt pretension (study.json "bolts", F-08 T-255)

`run_study.py` reads one bolt from `study.json` "bolts" (fields and modes in RUN.md,
"Bolt pretension") and passes it to the worker: no extra option.

    "bolts": [{"name": "B1", "mode": "solid", "part": "Bolt", "diameter": 10.0,
               "axis": [0, 0, -1], "position": [0, 0, 16], "preload_N": 20200}]

- A bad entry stops the run before any solve (message starts with F001; F002 part not
  found, F003 no bearing nodes, F004 cut plane not between the bearing planes, P012 bolt
  material not in materials.csv).
- The result carries `results.bolt` (mode, preload_N, force_N, relative_change_final),
  `results.bolt_force_N` and `results.checks.bolt_force_N` (acceptance: within 5 %).
- Limitation: the preload is force-controlled, not displacement-locked. The bolt force
  stays at the preload under external load and does not rise, so this cannot report a
  bolt-load-factor increase or joint separation.
- One bolt per study. The preload is `preload_N`, or `torque_Nm` (K = 0.2), or
  `proof_fraction` (x `proof_MPa` x stress area, default 0.7).

## Per-part FOS

Per-part yield from the materials table (study-level yield keys override
every part); FOS = part yield / part peak von Mises (peaks per part ELSET of
the deck, recorded in result.json as max_stress_by_part_mpa and
max_stress_location; older results are derived from job.inp + job.frd).
results.csv columns: min_fos, fos_governing_part.

## Stress measure and re-score (run_study.py --rescore, T-247)

    runner/optifem-run run_study.py --study study.json --workdir <folder> --rescore

- Recomputes `results.stress_check` (raw, M1 peak away from singular edges,
  M2 99.5th percentile per part) of every solved row from its run/job.inp +
  job.frd with the study's `optimization.stress_measure`, judges it against
  `optimization.stress_limit` (per part yield / FOS, or a single MPa limit),
  re-signs the row (scoring component), updates optimization.json and writes
  `<folder>/rescore.json`. No solving; rows without raw files are reported as
  `needs re-solve`.
- A study without `stress_measure`/`stress_limit` is scored as before (raw
  peak, `limits.max_stress_mpa`); `--rescore` then does nothing.

## Test suite

FreeCAD also consumes --all, so the documented freecadcmd tests/run_tests.py
--all form fails before Python starts. Use one of:

    ./runner/optifem-run tests/run_tests.py --all      # FreeCAD python (container)

On a host where FreeCAD's Python is only reachable through freecadcmd, prefer
the launcher: it purges any preloaded OptiFEM modules so the checkout's own
Mod/OptiFEM is used, not an addon already installed in the user's Mod folder.

Isolation (G-135, G-056): run_tests.py, and a direct `python3 -m unittest
tests...` through the tests package, point OPTIFEM_APPDATA, the config, log
and database paths, OPTIFEM_SETTINGS_FILE and OPTIFEM_OFFLOAD_AGENT_DIR at a
fresh temp folder (a caller's settings/agent value is kept unless it lies in
the operator's real `<app data>/OptiFEM/config` or `offload-agent`). An audit
hook fails the category, naming the test, if anything opens a file there.

Memory guard in test setup (G-137): a setUp/setUpClass the guard refuses is
a SKIP `memory guard refused: <message>`, never a stopped run; the summary
prints `skipped (memory guard): N` per category and in total (also
`skipped_memory_guard` in test_report.json).

Child python3 (G-130): OptiFEM starts system python3 children with
Mod/OptiFEM/core/childenv.py: FreeCAD's PYTHONHOME (and the AppImage's
PREFIX/PATH_TO_FREECAD_LIBDIR) are dropped, PYTHONPATH too outside the snap;
FreeCAD children keep the caller's environment. tools/offload/freecadcmd no
longer exports PYTHONHOME (next image build).

Known limitation (T-084 finding): under freecadcmd, sys.executable is
freecadcmd, and S4 tests that spawn detached campaigns/workers inherit it;
their child args are then parsed by FreeCAD and fail. On hosts with FreeCAD
1.x/0.21 provide a Python that imports FreeCAD (for example
PYTHONPATH=/usr/lib/freecad/lib python3) and run the suite with it.

## Compatibility

- FreeCAD 0.21.2 (test container) and 1.1.1 (operator desktop).
- Plain python3 run_study.py ... also works for the pure-Python paths that do
  not need FreeCAD (for example --status on an existing campaign).
