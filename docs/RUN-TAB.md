# Run tab

The Run tab is the operational front end of an OptiFEM study: it checks the
study before anything runs, launches detached runs, reconnects to them, and
shows the results. Everything it does goes through `run_study.py`, so the GUI
and the command line produce identical artifacts.

## Workflow

1. **Preflight.** The checklist runs whenever the tab loads or a setting
   changes. Every row is one of:
   - `OK` - nothing to do;
   - `WARN` - the run may proceed but the result may be poor (coarse mesh for a
     thin wall, low disk, unknown tool versions, ambiguous contacts);
   - `FIX` - a hard error that blocks Start: no study, no document, no sampled
     parameter, a part without material (P012), no fixed BC, an Edge target, or
     missing optimization limits.

   Each row names the fix and points at the tab that owns it. Limits are owned
   by the Constraints tab and shown here read-only.

2. **Mode.** Pilot / Campaign / Optimize / Export / Report.
   - **Pilot** is one variant at one worker: it proves the model meshes and
     solves, and its wall time seeds every later ETA.
   - **Campaign** and **Optimize** stay disabled until a pilot result with
     `status: ok` exists for the work directory. A banner names the missing
     pilot instead of failing later.
   - *Run full chain* runs pilot then the selected mode.
   - *Dry run* executes the preflight only.

3. **Settings.** Samples, workers, seed, `min_pareto_points`. The ETA label
   shows the formula and the pilot sample it used:
   `campaign = pilot_wall_s * N / workers * 1.10`,
   `optimize = pilot_wall_s * samples / workers * 1.10 + verify`.

4. **Joint strategy.** One three-way control, mirrored read-only in Contacts:

   | Choice | What it writes | When to use |
   | --- | --- | --- |
   | Detailed (contact) | nothing; the master study is used | sign-off model, carries slip, separation and bolt load transfer |
   | Sizing (bonded tie) | `study-ui-tie.json` with every pair tied | fast sizing; slip is ignored |
   | Sizing (clamp) | `study-ui-clamp.json` with pairs ignored and a fixed BC at the joint plane | quickest bound; ignores slip, separation and load transfer |

   The master study is never modified. Both sizing modes are idealisations: the
   tab warns that the final design must be verified with Detailed.

5. **Start / Stop / Resume.** Start snapshots the study, launches
   `runner/optifem-run run_study.py ...` detached (`setsid`), and writes
   `<workdir>/run_ui.json` with the pid, start time, mode and settings. The tab
   polls `--status --json-out` once per second; it never parses log text for
   counts. Stop calls `--stop`, Resume calls `--resume`. A duplicate Start is
   refused by the work directory lock.

   T-252: above the stage bar one **overall bar** covers the whole action
   (`Overall 47 % · stage 3 of 5: optimize (DOE 12/24) · ETA 0:18:40`),
   weighted by each planned stage's estimated time (sample counts without a
   pilot or mesh estimate; T-253: export, report and offload setup/fetch use
   the median of the study's last 5 measured times, else of the machine's
   last 10, else the fixed defaults); it is saved with the run and continues after
   Stop/Resume and for an SSH offload (upload/setup, fetch/import). The
   toolbar command **Run study to report** opens this tab, selects Full
   chain, shows the plan and cost (mesh, samples, memory guard decision,
   target, estimated time) and starts after Start in that dialog; a study
   that is not ready is refused with the preflight lines. **Notify when runs
   finish** (Controls, default on) shows a desktop notification (tray, else
   D-Bus, else the tab line) when a run started here and longer than 60 s
   finishes, fails, is stopped or needs you.

6. **Reconnect.** Reopening the document with a study that has a run in its work
   directory reloads `run_ui.json`, restores the settings, shows the live or
   final state, and resumes polling. If the pid is gone the tab shows the final
   state and offers Resume; it never starts a second run.

7. **Sampling advisor.** Free-parameter count drives the hint:

   | free parameters | min_pareto_points | samples |
   | --- | --- | --- |
   | 1-2 | 1 | 24-48 |
   | 3-4 | 3 | 48-96 |
   | 5+ | 5 | 96-192 |

   If `|corr(mass, stress)| > 0.9` on the pilot/DOE rows the advisor warns that
   the front is likely degenerate. The suggestion is applied only when you press
   *Apply suggestion*; the accepted values are recorded in the run metadata.

8. **Results.** Gate R2 per objective (pass/fail at 0.80), chosen parameters,
   mass, stress, displacement and margins, front count, and a degenerate-front
   warning. *Export*, *Report* and *Apply optimum* are disabled unless a passed
   `optimization.json` with a chosen point exists; *Open PVD* needs the exported
   collection.

9. **Failures.** S001-S006, C001, D001 and P010-P012 map to plain English with a
   fix. Unknown codes are shown with their class, never as a bare `UNKNOWN`, and
   *Copy diagnostics* puts the exact CLI command on the clipboard.

## Resource hints

- **Workers**: half the cores, capped by RAM (the pilot records peak RSS per
  worker).
- **Disk**: measured bytes per run from the pilot, times three for headroom.
- **Mesh cost**: going from size `a` to `b` scales the element count by
  `(a/b)^3`.
- **NSGA and infill** costs are surrogate-only: they add seconds, not solves.

All hints are editable; nothing is enforced except the preflight errors and the
pilot gate.
