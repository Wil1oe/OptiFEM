#!/bin/bash
# OptiFEM Slurm package @JOB_ID@ (@MODE@ mode): submit the jobs with the
# right dependencies and print their ids. Run on a login node from anywhere:
#   bash slurm/submit.sh            first submission
#   bash slurm/submit.sh --resume   after a stop, failure or timeout: single
#                                   mode continues the job; array mode
#                                   re-submits only the missing DOE indices
#                                   (and the pilot if it did not finish),
#                                   then a new gather
#   bash slurm/submit.sh --dry-run  print the sbatch commands only
# Job ids are appended to $OPTIFEM_WORK/@TOKEN@/slurm/submit.log; job output
# goes to $OPTIFEM_WORK/@TOKEN@/slurm/<job name>-<job id>.out.
set -eu
KIT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OPTIFEM_KIT="$KIT"
# shellcheck source=common.sh
. "$KIT/slurm/common.sh"
RESUME=0
DRY=0
for arg in "$@"; do
  case "$arg" in
    --resume) RESUME=1 ;;
    --dry-run) DRY=1 ;;
    -h|--help) sed -n '2,13p' "$KIT/slurm/submit.sh"; exit 0 ;;
    *) optifem_die "unknown option $arg (use --resume or --dry-run)" ;;
  esac
done
SBATCH="${OPTIFEM_SBATCH:-sbatch}"
if [ "$DRY" -eq 0 ]; then
  command -v "$SBATCH" >/dev/null 2>&1 || optifem_die "no sbatch on PATH (run this on a login node)"
  case "$OPTIFEM_RUNTIME" in
    apptainer|singularity)
      [ -f "$OPTIFEM_SIF" ] || optifem_die "no SIF at $OPTIFEM_SIF (run slurm/build_sif.sh first, or set OPTIFEM_SIF in slurm/env.sh)" ;;
  esac
  [ -f "$OPTIFEM_TOOLCHAIN/TOOLCHAIN.json" ] || optifem_die "no toolchain at $OPTIFEM_TOOLCHAIN (run slurm/setup_toolchain.sh first)"
  mkdir -p "$OPTIFEM_JOB_DIR/slurm" || optifem_die "cannot create $OPTIFEM_JOB_DIR"
fi
LOGS="$OPTIFEM_JOB_DIR/slurm"
STATE="$OPTIFEM_JOB_DIR/offload/state.json"
COMPLETED="$OPTIFEM_JOB_DIR/offload/completed"
COMMON=(--parsable --export=ALL,OPTIFEM_KIT="$KIT" --output="$LOGS/%x-%j.out")

submit() {  # submit <role> <sbatch args...>: prints the job id
  local role="$1" id
  shift
  if [ "$DRY" -eq 1 ]; then
    printf '%s' "$SBATCH" >&2; printf ' %s' "${COMMON[@]}" "$@" >&2; printf '\n' >&2
    printf 'DRY-%s\n' "$role"
    return 0
  fi
  id="$("$SBATCH" "${COMMON[@]}" "$@")" || optifem_die "sbatch failed for the $role job"
  id="${id%%;*}"
  printf '%s %s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$role" "$id" "$*" >> "$LOGS/submit.log"
  printf '%s\n' "$id"
}

if [ -f "$COMPLETED" ]; then
  optifem_say "job @TOKEN@ is already complete: $OPTIFEM_JOB_DIR/optifem-results-@TOKEN@.zip"
  exit 0
fi

if [ "$OPTIFEM_MODE" = "single" ]; then
  if [ "$RESUME" -eq 0 ] && [ -f "$STATE" ]; then
    optifem_die "job @TOKEN@ was submitted before ($STATE); use slurm/submit.sh --resume"
  fi
  STAGE="$(submit stage "$KIT/slurm/stage.sbatch")"
  optifem_say "stage job $STAGE ($([ "$RESUME" -eq 1 ] && echo resume || echo run))"
  optifem_say "follow: squeue -j $STAGE; log $LOGS/optifem-*-run-$STAGE.out"
  exit 0
fi

# array mode
if [ "$RESUME" -eq 0 ] && [ -f "$STATE" ]; then
  optifem_die "job @TOKEN@ was submitted before ($STATE); use slurm/submit.sh --resume"
fi
DEP=()
if [ "$RESUME" -eq 1 ] && [ -f "$OPTIFEM_JOB_DIR/offload/array-ready" ]; then
  optifem_say "pilot already done"
else
  PILOT="$(submit pilot "$KIT/slurm/pilot.sbatch")"
  optifem_say "pilot job $PILOT"
  DEP=(--dependency="afterok:$PILOT" --kill-on-invalid-dep=yes)
fi
MISSING=()
i=0
while [ "$i" -lt "$OPTIFEM_SAMPLES" ]; do
  if [ "$RESUME" -eq 0 ] || ! optifem_task_complete "$i"; then MISSING+=("$i"); fi
  i=$((i + 1))
done
GDEP=(${DEP[@]+"${DEP[@]}"})
if [ "${#MISSING[@]}" -gt 0 ]; then
  if [ "$RESUME" -eq 1 ]; then
    SPEC="$(IFS=,; printf '%s' "${MISSING[*]}")%$OPTIFEM_MAX_ARRAY"
  else
    SPEC="0-$((OPTIFEM_SAMPLES - 1))%$OPTIFEM_MAX_ARRAY"
  fi
  ARRAY="$(submit array ${DEP[@]+"${DEP[@]}"} --array="$SPEC" "$KIT/slurm/doe_array.sbatch")"
  optifem_say "DOE array job $ARRAY (--array=$SPEC: ${#MISSING[@]} of $OPTIFEM_SAMPLES samples)"
  GDEP=(--dependency="afterany:$ARRAY" --kill-on-invalid-dep=yes)
else
  optifem_say "every DOE task is complete; only the gather runs"
fi
GATHER="$(submit gather ${GDEP[@]+"${GDEP[@]}"} "$KIT/slurm/gather.sbatch")"
optifem_say "gather job $GATHER"
optifem_say "follow: squeue -u \$USER; logs in $LOGS"
