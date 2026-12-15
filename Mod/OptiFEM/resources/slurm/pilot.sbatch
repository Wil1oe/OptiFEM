#!/bin/bash
@SBATCH_PILOT@
# OptiFEM Slurm package @JOB_ID@, array mode, job 1 of 3: unpack the package
# into $OPTIFEM_WORK/@TOKEN@ and run the pilot sample (its measured memory
# is the basis of the array tasks' guard). Runs again (no-op once done) on
# submit.sh --resume.
# Requests:
@RESOURCES@
set -eu
# shellcheck source=common.sh
. "${OPTIFEM_KIT:?submit with slurm/submit.sh}/slurm/common.sh"
optifem_load_runtime || exit 2
OPTIFEM_SLURM_ROLE=pilot
export OPTIFEM_SLURM_ROLE
optifem_job array-prepare /job --workdir "/data/$OPTIFEM_TOKEN"
