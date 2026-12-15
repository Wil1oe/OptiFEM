#!/bin/bash
@SBATCH_STAGE@
# OptiFEM Slurm package @JOB_ID@, single mode: the whole solving chain
# (@PLAN@) in ONE job, through the runner image (Apptainer SIF) with the
# memory guard on (it reads this job's cgroup memory limit = --mem).
# Requests (from the job's plan; edit the #SBATCH lines above to change them):
@RESOURCES@
# Basis:
@BASIS@
# Submit with slurm/submit.sh (it sets OPTIFEM_KIT and the log file). The
# first run unpacks the package into $OPTIFEM_WORK/@TOKEN@; a later run of
# this script (submit.sh --resume) continues it. scancel (SIGTERM) and the
# --time limit stop it like the Run tab's Stop: rows stay resumable and a
# result zip that says 'stopped' is written.
set -eu
# shellcheck source=common.sh
. "${OPTIFEM_KIT:?submit with slurm/submit.sh}/slurm/common.sh"
optifem_load_runtime || exit 2
OPTIFEM_SLURM_ROLE=stage
export OPTIFEM_SLURM_ROLE
if [ -f "$OPTIFEM_JOB_DIR/offload/state.json" ]; then
  optifem_job resume --workdir "/data/$OPTIFEM_TOKEN"
else
  optifem_job run /job --workdir "/data/$OPTIFEM_TOKEN"
fi
