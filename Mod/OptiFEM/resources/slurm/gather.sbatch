#!/bin/bash
@SBATCH_GATHER@
# OptiFEM Slurm package @JOB_ID@, array mode, job 3 of 3 (after the array,
# --dependency=afterany): checks every array task's result (complete
# results only), reports the missing indices (then run slurm/submit.sh
# --resume), else merges them into the DOE store and runs the rest of the
# chain (infill/verify, convergence) and writes the result zip
# $OPTIFEM_WORK/@TOKEN@/optifem-results-@TOKEN@.zip.
set -eu
# shellcheck source=common.sh
. "${OPTIFEM_KIT:?submit with slurm/submit.sh}/slurm/common.sh"
optifem_load_runtime || exit 2
OPTIFEM_SLURM_ROLE=gather
export OPTIFEM_SLURM_ROLE
optifem_job gather --workdir "/data/$OPTIFEM_TOKEN"
