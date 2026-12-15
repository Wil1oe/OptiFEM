#!/usr/bin/env bash
# OptiFEM offload check kit (T-239): parity, end-to-end and Stop/Resume of the
# runner image on the offload machine, in one command.
#
#   bash run_checks.sh <optifem-runner-<ver>.tar.gz> <DATA dir on a large drive>
#        [--toolchain <optifem-toolchain-<id>.tar.gz>] [--memory auto|<N>g] [--cpus N]
#        [--only plan,parity,e2e,stopresume] [--dry-run]
#
# Defaults: --memory auto = host MemAvailable minus max(1 GB, 10 %), rounded
# down to whole GB; --cpus = all host cores. Inside, the runner picks workers
# from the memory guard (min(cores - 2, budget / per-run estimate)) and
# threads = (cores - 2) / workers for every phase.
#
# Every solve runs inside the runner image through the OptiFEM memory guard
# (MemAvailable capped by the --memory limit, reserve unchanged); the guard is
# never bypassed. Only the runner image and containers named optifem-check-*
# are created; nothing else is touched or removed.
# T-241: the image is the slim runner; the FreeCAD/gmsh/ccx toolchain is the
# folder optifem-toolchain-<id>. It is unpacked ONCE into
# <DATA>/toolchain/<id> (via <id>.partial, full manifest verified inside the
# image, then renamed) and mounted read-only at /opt/toolchain in every run.
# Default toolchain tar: the one beside the image tar.
# Output: <DATA>/optifem-check-results-<host>-<UTC>.zip (copy it back).
set -u

KIT="$(cd -- "$(dirname -- "$0")" && pwd)"
IMAGE="$(cat "$KIT/IMAGE" 2>/dev/null || echo optifem-runner:0.2.1)"
TOOLCHAIN_ID="$(cat "$KIT/TOOLCHAIN_ID" 2>/dev/null || true)"
EXPECTED_ID="$(cat "$KIT/IMAGE_ID" 2>/dev/null || true)"
TCTAR=""
PACKAGE="$(cd "$KIT/package" 2>/dev/null && ls optifem-job-*.zip 2>/dev/null | head -1)"
MEMORY="auto"
CPUS=""
MEMINFO="/proc/meminfo"
ONLY="plan,parity,e2e,stopresume"
DRY=0
STOP_WAIT_S="${OPTIFEM_CHECK_STOP_WAIT_S:-3600}"
TRACE_S=15

usage() {
  sed -n '4,6p' "$0"
  exit 2
}

TAR=""
DATA=""
while [ $# -gt 0 ]; do
  case "$1" in
    --memory) MEMORY="$2"; shift 2 ;;
    --toolchain) TCTAR="$2"; shift 2 ;;
    --cpus) CPUS="$2"; shift 2 ;;
    --only) ONLY="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --meminfo-file) MEMINFO="$2"; MEMINFO_SET=1; shift 2 ;;
    -h|--help) usage ;;
    --allow-memory-overcommit) echo "run_checks: the memory guard is never bypassed" >&2; exit 2 ;;
    -*) echo "run_checks: unknown option $1" >&2; usage ;;
    *) if [ -z "$TAR" ]; then TAR="$1"; elif [ -z "$DATA" ]; then DATA="$1"; else usage; fi; shift ;;
  esac
done
[ -n "$TAR" ] && [ -n "$DATA" ] || usage
if [ -z "$TCTAR" ] && [ -n "$TOOLCHAIN_ID" ]; then
  TCTAR="$(dirname "$TAR")/optifem-toolchain-$TOOLCHAIN_ID.tar.gz"
fi
[ -n "$PACKAGE" ] || { echo "run_checks: no job package in $KIT/package" >&2; exit 2; }
if [ "${MEMINFO_SET:-0}" = 1 ] && [ "$DRY" != 1 ]; then
  echo "run_checks: --meminfo-file is only for --dry-run tests; real runs read /proc/meminfo" >&2
  exit 2
fi
# --memory auto: MemAvailable minus a host headroom of max(1 GB, 10 %),
# rounded down to whole GB (GiB).
auto_memory() {
  awk '/^MemAvailable:/{kb=$2} END{
    if (kb == "") { print ""; exit }
    head = kb * 0.10; if (head < 1048576) head = 1048576;
    gb = int((kb - head) / 1048576); if (gb < 1) { print ""; exit }
    print gb "g" }' "$MEMINFO"
}
if [ "$MEMORY" = "auto" ]; then
  MEMORY="$(auto_memory)"
  if [ -z "$MEMORY" ]; then
    echo "run_checks: --memory auto: less than 1 GB would be left after the host headroom ($MEMINFO); free memory or pass --memory" >&2
    exit 2
  fi
  MEMORY_SOURCE="auto: MemAvailable $(awk '/^MemAvailable:/{printf "%.1f GB", $2/1048576}' "$MEMINFO") minus max(1 GB, 10 %)"
else
  MEMORY_SOURCE="set"
fi
if [ -z "$CPUS" ]; then
  # All host cores: the cores - 2 rule is applied inside by the runner.
  CPUS="$(nproc 2>/dev/null || echo 4)"
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
HOSTNAME_SHORT="$(hostname -s 2>/dev/null || echo host)"
NAME="optifem-check-results-${HOSTNAME_SHORT}-${STAMP}"
mkdir -p "$DATA"
DATA="$(cd "$DATA" && pwd)"
OUT="$DATA/$NAME"
mkdir -p "$OUT/env" "$OUT/traces" "$OUT/parity" "$OUT/e2e" "$OUT/stopresume"
UIDGID="$(id -u):$(id -g)"
TAG="$$"
RESULTS="$OUT/steps.txt"
: > "$RESULTS"
FAILED=0

log() { printf '%s run_checks: %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$OUT/run_checks.log"; }
step() {  # name status detail
  printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$RESULTS"
  log "STEP $1: $2 $3"
  [ "$2" = "PASS" ] || [ "$2" = "SKIP" ] || [ "$2" = "DRY" ] || FAILED=1
}
run() {  # every docker command goes through here
  printf '+ %s\n' "$*" >> "$OUT/commands.txt"
  if [ "$DRY" = 1 ]; then
    printf 'DRY: %s\n' "$*"
    return 0
  fi
  "$@"
}
wanted() { case ",$ONLY," in *",$1,"*) return 0 ;; esac; return 1; }
TC=""
[ -n "$TOOLCHAIN_ID" ] && TC="$DATA/toolchain/$TOOLCHAIN_ID"
# The read-only toolchain mount of every solving container (none for a 0.1.x
# image without TOOLCHAIN_ID).
limits() {
  echo --memory "$MEMORY" --cpus "$CPUS" --user "$UIDGID"
  [ -n "$TC" ] && echo -v "$TC:/opt/toolchain:ro"
}

log "kit $KIT; image tar $TAR; data $DATA; dry-run $DRY"
log "limits: --memory $MEMORY ($MEMORY_SOURCE) --cpus $CPUS (all cores; the runner keeps 2 free) --user $UIDGID"
echo "--memory $MEMORY ($MEMORY_SOURCE); --cpus $CPUS" > "$OUT/env/limits.txt"

# ---------------------------------------------------------------- traces
TRACE_PID=""
start_traces() {
  [ "$DRY" = 1 ] && return 0
  (
    while [ ! -f "$OUT/traces/stop" ]; do
      t="$(date +%H:%M:%S)"
      free -m | awk -v t="$t" '/^Mem:/{m="used "$3" avail "$7} /^Swap:/{s="swap "$3} END{print t, m, s}' >> "$OUT/traces/mem-trace.txt"
      names="$(docker ps --filter "name=optifem-check-" --format '{{.Names}}' 2>/dev/null)"
      if [ -n "$names" ]; then
        # shellcheck disable=SC2086
        docker stats --no-stream --format "$t {{.Name}} cpu {{.CPUPerc}} mem {{.MemUsage}} ({{.MemPerc}})" $names >> "$OUT/traces/docker-stats.txt" 2>/dev/null
      fi
      sleep "$TRACE_S"
    done
  ) &
  TRACE_PID=$!
}
stop_traces() {
  touch "$OUT/traces/stop"
  [ -n "$TRACE_PID" ] && wait "$TRACE_PID" 2>/dev/null
}

# ---------------------------------------------------------------- environment
env_info() {
  { echo "date_utc: $STAMP"; uname -a; echo "nproc: $(nproc 2>/dev/null)"; } > "$OUT/env/host.txt"
  free -m > "$OUT/env/free.txt" 2>&1
  df -h / "$DATA" > "$OUT/env/df.txt" 2>&1
  if [ "$DRY" = 0 ]; then
    docker info > "$OUT/env/docker-info.txt" 2>&1
    docker version > "$OUT/env/docker-version.txt" 2>&1
  fi
  cp "$KIT/KIT_INFO.json" "$OUT/env/" 2>/dev/null || true
}

# ---------------------------------------------------------------- image
load_image() {
  local have=""
  if [ "$DRY" = 0 ]; then
    have="$(docker image inspect "$IMAGE" --format '{{.Id}}' 2>/dev/null || true)"
  fi
  if [ -n "$EXPECTED_ID" ] && [ "$have" = "$EXPECTED_ID" ]; then
    step load PASS "$IMAGE already loaded with id $have (load skipped)"
    return 0
  fi
  if [ -f "$TAR.sha256" ]; then
    if (cd "$(dirname "$TAR")" && sha256sum -c "$(basename "$TAR").sha256") > "$OUT/env/tar-sha256.txt" 2>&1; then
      log "tar sha256 ok"
    else
      step load FAIL "sha256 check of $TAR failed (env/tar-sha256.txt)"; return 1
    fi
  else
    sha256sum "$TAR" > "$OUT/env/tar-sha256.txt" 2>&1
    log "no $TAR.sha256 beside the tar; recorded the sha256 only"
  fi
  if [ -n "$have" ] && [ "$have" != "$EXPECTED_ID" ]; then
    step load FAIL "$IMAGE exists with another id ($have, expected $EXPECTED_ID); not replaced. Remove or retag it yourself, then rerun"
    return 1
  fi
  run docker load -i "$TAR" > "$OUT/env/docker-load.txt" 2>&1 || { step load FAIL "docker load failed (env/docker-load.txt)"; return 1; }
  [ "$DRY" = 1 ] && { step load DRY "dry run: command printed only"; return 0; }
  have="$(docker image inspect "$IMAGE" --format '{{.Id}}' 2>/dev/null || true)"
  if [ -n "$EXPECTED_ID" ] && [ "$have" != "$EXPECTED_ID" ]; then
    step load FAIL "loaded id $have differs from the kit's $EXPECTED_ID"; return 1
  fi
  step load PASS "loaded $IMAGE id $have"
}

# ---------------------------------------------------------------- toolchain
toolchain() {
  [ -n "$TOOLCHAIN_ID" ] || { step toolchain SKIP "image $IMAGE carries its toolchain"; return 0; }
  local parent="$DATA/toolchain" mark="$TC.verified" have=""
  if [ -f "$mark" ] && [ -f "$TC/MANIFEST.sha256" ]; then
    have="$(sha256sum "$TC/MANIFEST.sha256" | cut -d' ' -f1)"
    if [ "$have" = "$(cat "$mark")" ]; then
      step toolchain PASS "$TOOLCHAIN_ID already unpacked and verified in $TC (unpack skipped)"
      return 0
    fi
  fi
  if [ ! -f "$TCTAR" ] && [ "$DRY" != 1 ]; then
    step toolchain FAIL "no toolchain tar $TCTAR (pass --toolchain <optifem-toolchain-$TOOLCHAIN_ID.tar.gz>)"
    return 1
  fi
  if [ -f "$TCTAR.sha256" ] && [ "$DRY" != 1 ]; then
    if ! (cd "$(dirname "$TCTAR")" && sha256sum -c "$(basename "$TCTAR").sha256") > "$OUT/env/toolchain-sha256.txt" 2>&1; then
      step toolchain FAIL "sha256 check of $TCTAR failed (env/toolchain-sha256.txt)"; return 1
    fi
  fi
  mkdir -p "$parent"
  run rm -rf "$TC.partial"
  run mkdir -p "$TC.partial"
  run tar -xzf "$TCTAR" -C "$TC.partial" --strip-components=1 --no-same-owner \
    || { step toolchain FAIL "unpack of $TCTAR failed"; run rm -rf "$TC.partial"; return 1; }
  # shellcheck disable=SC2046
  run docker run --rm --name "optifem-check-verify-$TAG" $(echo --memory "$MEMORY" --cpus "$CPUS" --user "$UIDGID") \
    --network none -v "$TC.partial:/opt/toolchain:ro" "$IMAGE" verify-toolchain --full \
    > "$OUT/env/toolchain-verify.txt" 2>&1
  local rc=$?
  if [ "$DRY" = 1 ]; then step toolchain DRY "dry run: commands printed only"; return 0; fi
  if [ $rc -ne 0 ]; then
    step toolchain FAIL "full manifest check failed: $(tail -n 1 "$OUT/env/toolchain-verify.txt")"
    rm -rf "$TC.partial"; return 1
  fi
  [ -e "$TC" ] && mv -T "$TC" "$TC.damaged-$STAMP"
  mv -T "$TC.partial" "$TC" && sha256sum "$TC/MANIFEST.sha256" | cut -d' ' -f1 > "$mark"
  step toolchain PASS "$(tail -n 1 "$OUT/env/toolchain-verify.txt") -> $TC"
}

# ---------------------------------------------------------------- resource plan
plan() {
  # shellcheck disable=SC2046
  run docker run --rm --name "optifem-check-plan-$TAG" $(limits) \
    -v "$KIT/package:/job:ro" "$IMAGE" plan "/job/$PACKAGE" > "$OUT/env/plan.txt" 2>&1
  local rc=$?
  if [ "$DRY" = 1 ]; then step plan DRY "dry run: command printed only"; return 0; fi
  cat "$OUT/env/plan.txt"
  if [ $rc -eq 0 ]; then
    step plan PASS "per-stage workers/threads in env/plan.txt"
  else
    step plan FAIL "optifem-job plan exit $rc (2 = a stage does not fit in memory); env/plan.txt"
  fi
}

# ---------------------------------------------------------------- (a) parity
parity() {
  # shellcheck disable=SC2046
  run docker run --rm --name "optifem-check-parity-$TAG" $(limits) \
    -v "$KIT:/kit:ro" -v "$OUT/parity:/out" --entrypoint /bin/bash "$IMAGE" \
    /kit/scripts/parity_container.sh > "$OUT/parity/docker-run.log" 2>&1
  local rc=$?
  if [ "$DRY" = 1 ]; then step parity DRY "dry run: command printed only"; return 0; fi
  if [ $rc -eq 0 ] && [ -s "$OUT/parity/container-measured.json" ]; then
    step parity PASS "container-measured.json written (compared by the hub against golden.json)"
  else
    step parity FAIL "exit $rc; see parity/docker-run.log and parity/container-measure.log"
  fi
}

copy_zip() {  # src_dir dest_name
  local found
  found="$(ls "$1"/optifem-results-*.zip 2>/dev/null | head -1)"
  [ -n "$found" ] && cp "$found" "$2" && return 0
  return 1
}

# ---------------------------------------------------------------- (b) e2e
e2e() {
  local dir="$DATA/e2e-$STAMP"
  mkdir -p "$dir"
  # shellcheck disable=SC2046
  run docker run --rm --name "optifem-check-e2e-$TAG" $(limits) \
    -v "$dir:/data" -v "$KIT/package:/job:ro" "$IMAGE" \
    run "/job/$PACKAGE" --workdir /data/job > "$OUT/e2e/run.log" 2>&1
  local rc=$?
  if [ "$DRY" = 1 ]; then step e2e DRY "dry run: command printed only"; return 0; fi
  copy_zip "$dir/job" "$OUT/e2e/e2e-result.zip" || true
  cp "$dir/job/offload/run.log" "$OUT/e2e/offload-run.log" 2>/dev/null
  if [ $rc -eq 0 ] && [ -f "$OUT/e2e/e2e-result.zip" ]; then
    step e2e PASS "completed; e2e/e2e-result.zip"
  else
    step e2e FAIL "optifem-job run exit $rc (0 completed, 1 failed, 2 refused, 3 stopped); see e2e/run.log"
  fi
}

# ---------------------------------------------------------------- (c) stop/resume
json_int() {  # file key
  sed -n "s/^ *\"$2\": \([0-9]*\),*$/\1/p" "$1" 2>/dev/null | head -1
}
stopresume() {
  local dir="$DATA/stopresume-$STAMP" name="optifem-check-sr-$TAG"
  mkdir -p "$dir"
  # shellcheck disable=SC2046
  run docker run -d --name "$name" $(limits) \
    -v "$dir:/data" -v "$KIT/package:/job:ro" "$IMAGE" \
    run "/job/$PACKAGE" --workdir /data/job > "$OUT/stopresume/start.log" 2>&1 \
    || { step stopresume FAIL "detached start failed"; return 1; }
  if [ "$DRY" = 1 ]; then
    run docker stop -t 60 "$name"
    run docker logs "$name"
    run docker rm "$name"
    # shellcheck disable=SC2046
    run docker run --rm --name "optifem-check-sr-resume-$TAG" $(limits) \
      -v "$dir:/data" "$IMAGE" resume --workdir /data/job
    step stopresume DRY "dry run: command printed only"
    return 0
  fi
  local progress="$dir/job/work/doe/campaign/progress.json" waited=0 done total
  while :; do
    if [ -f "$progress" ]; then
      done="$(json_int "$progress" done)"; total="$(json_int "$progress" total)"
      if [ -n "$done" ] && [ -n "$total" ] && [ "$done" -ge 1 ] && [ "$done" -lt "$total" ]; then
        break
      fi
    fi
    if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != "true" ]; then
      docker logs "$name" > "$OUT/stopresume/first-run.log" 2>&1
      docker rm "$name" > /dev/null 2>&1
      step stopresume FAIL "the job ended before DOE had 1..total-1 samples done (done=${done:-?} total=${total:-?}); see stopresume/first-run.log"
      return 1
    fi
    sleep 1; waited=$((waited + 1))
    if [ "$waited" -ge "$STOP_WAIT_S" ]; then
      docker stop -t 60 "$name" > /dev/null 2>&1; docker rm "$name" > /dev/null 2>&1
      step stopresume FAIL "DOE did not reach 1 done sample within ${STOP_WAIT_S}s"
      return 1
    fi
  done
  log "DOE $done/$total done: docker stop -t 60 $name"
  cp "$progress" "$OUT/stopresume/progress-at-stop.json"
  run docker stop -t 60 "$name" >> "$OUT/stopresume/start.log" 2>&1
  local code
  code="$(docker inspect -f '{{.State.ExitCode}}' "$name" 2>/dev/null)"
  docker logs "$name" > "$OUT/stopresume/first-run.log" 2>&1
  run docker rm "$name" > /dev/null 2>&1
  copy_zip "$dir/job" "$OUT/stopresume/stopped-result.zip" || true
  echo "first run exit code $code (3 = stopped)" >> "$OUT/stopresume/start.log"
  # shellcheck disable=SC2046
  run docker run --rm --name "optifem-check-sr-resume-$TAG" $(limits) \
    -v "$dir:/data" "$IMAGE" resume --workdir /data/job > "$OUT/stopresume/resume.log" 2>&1
  local rc=$?
  copy_zip "$dir/job" "$OUT/stopresume/final-result.zip" || true
  cp "$dir/job/offload/run.log" "$OUT/stopresume/offload-run.log" 2>/dev/null
  if [ "$code" = "3" ] && [ -f "$OUT/stopresume/stopped-result.zip" ] && [ $rc -eq 0 ] \
      && [ -f "$OUT/stopresume/final-result.zip" ]; then
    step stopresume PASS "stopped at DOE $done/$total (exit 3), resume completed"
  else
    step stopresume FAIL "stop exit ${code:-?} (want 3), resume exit $rc (want 0); see stopresume/*.log"
  fi
}

# ---------------------------------------------------------------- output zip
pack_output() {
  stop_traces
  cp "$RESULTS" "$OUT/steps.tsv" 2>/dev/null
  local zip="$DATA/$NAME.zip"
  if [ "$DRY" = 1 ]; then
    run docker run --rm --name "optifem-check-pack-$TAG" --user "$UIDGID" -v "$DATA:/d" \
      --entrypoint python3 "$IMAGE" -c "<zip /d/$NAME into /d/$NAME.zip>"
    log "dry run: nothing written to $zip"
    return 0
  fi
  # The image's python3 writes the zip, so the host needs no zip tool.
  if ! docker run --rm --name "optifem-check-pack-$TAG" --user "$UIDGID" -v "$DATA:/d" \
      --entrypoint python3 "$IMAGE" -c "
import os, zipfile
root = '/d/$NAME'
with zipfile.ZipFile(root + '.zip', 'w', zipfile.ZIP_DEFLATED, allowZip64=True) as z:
    for base, _dirs, files in os.walk(root):
        for f in sorted(files):
            p = os.path.join(base, f)
            z.write(p, os.path.relpath(p, '/d'))
" > "$DATA/$NAME.pack.log" 2>&1; then
    if command -v zip > /dev/null 2>&1; then
      (cd "$DATA" && zip -qr "$NAME.zip" "$NAME")
    else
      (cd "$DATA" && tar -czf "$NAME.tar.gz" "$NAME")
      zip="$DATA/$NAME.tar.gz"
    fi
  fi
  echo
  echo "=================================================================="
  cat "$RESULTS"
  echo "------------------------------------------------------------------"
  echo "Output: $zip"
  echo "Copy this ONE file back to the laptop and give it to the OptiFEM hub:"
  echo "  $zip"
  echo "=================================================================="
}

trap 'log "interrupted"; pack_output; exit 130' INT TERM
start_traces
env_info
if load_image; then
  toolchain
  wanted plan && plan
  wanted parity && parity
  wanted e2e && e2e
  wanted stopresume && stopresume
else
  log "image not loaded; checks skipped"
fi
pack_output
if [ "$FAILED" != 0 ]; then
  echo "run_checks: one or more steps FAILED (see steps above); the output zip was still written" >&2
  exit 1
fi
if [ "$DRY" = 1 ]; then
  echo "run_checks: dry run only: the docker commands are in $OUT/commands.txt; nothing was run"
  exit 0
fi
echo "run_checks: all steps passed"
exit 0
