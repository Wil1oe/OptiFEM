#!/bin/bash
@SBATCH_TASK@
# OptiFEM Slurm package @JOB_ID@, array mode, job 2 of 3: array task i
# solves DOE sample i of @SAMPLES@ (seed @SEED@: the same rows as a local
# optimize) into $OPTIFEM_WORK/@TOKEN@/tasks/i.partial and renames it to
# tasks/i only when the sample is complete. A failed, cancelled or timed-out
# task leaves its record in tasks/i.partial; slurm/submit.sh --resume
# re-submits only the missing indices (--array=<missing>%@MAX_ARRAY@).
set -eu
# shellcheck source=common.sh
. "${OPTIFEM_KIT:?submit with slurm/submit.sh}/slurm/common.sh"
optifem_load_runtime || exit 2
OPTIFEM_SLURM_ROLE=task
export OPTIFEM_SLURM_ROLE
optifem_job array-task --index "${SLURM_ARRAY_TASK_ID:?not an array task}" \
  --workdir "/data/$OPTIFEM_TOKEN"
