@README_HEAD@

## 3. Follow, stop, resume (single mode: one job runs the whole chain)

    squeue -u $USER
    scancel <job id>                 # = Stop: rows stay resumable
    bash slurm/submit.sh --resume    # continues the stopped/failed/timed-out job

`sacct -j <job id>` says whether a job was CANCELLED or hit its TIMEOUT.

## 4. Results

The result zip is `$OPTIFEM_WORK/@TOKEN@/optifem-results-@TOKEN@.zip`. Copy it
back and use Run tab > Offload > Import results... (or
`run_study.py --import-results optifem-results-@TOKEN@.zip`). Export and
Report run on the OptiFEM computer. Raw files of ordinary DOE samples stay
in `$OPTIFEM_WORK/@TOKEN@`; delete that folder when you no longer need it.

@README_TAIL@
