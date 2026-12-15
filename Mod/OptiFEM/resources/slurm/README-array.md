@README_HEAD@

## 3. What runs (array mode)

1. `pilot.sbatch`: unpacks the package into `$OPTIFEM_WORK/@TOKEN@` and runs
   the pilot sample.
2. `doe_array.sbatch` (`--array=0-@LAST_INDEX@%@MAX_ARRAY@`, after the pilot):
   task i solves DOE sample i of @SAMPLES@ (seed @SEED@, the same rows as a
   local run) into `tasks/i.partial` and renames it to `tasks/i` when the
   sample is complete.
3. `gather.sbatch` (`--dependency=afterany` on the array): checks every task,
   reports the missing indices, or merges them and runs the rest of the
   chain (infill/verify, convergence) and writes the result zip.

## 4. Follow, stop, resume

    squeue -u $USER
    scancel <array job id>_<i>       # one task (= Stop for that sample)
    scancel <array job id>           # the whole array
    bash slurm/submit.sh --resume    # re-submits ONLY the missing indices + a new gather

When the gather reports missing indices (a failed, cancelled or timed-out
task; its record stays in `tasks/i.partial/task.json`), run
`bash slurm/submit.sh --resume`. `sacct -j <array job id>` says which tasks were
CANCELLED or hit their TIMEOUT.

## 5. Results

The result zip is `$OPTIFEM_WORK/@TOKEN@/optifem-results-@TOKEN@.zip`. Copy it
back and use Run tab > Offload > Import results... (or
`run_study.py --import-results optifem-results-@TOKEN@.zip`). Export and
Report run on the OptiFEM computer. Raw files of ordinary DOE samples stay
in `$OPTIFEM_WORK/@TOKEN@`; delete that folder when you no longer need it.

@README_TAIL@
