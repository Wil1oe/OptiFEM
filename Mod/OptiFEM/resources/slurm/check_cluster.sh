#!/bin/bash
# OptiFEM Slurm package @JOB_ID@: check that this cluster can run it.
# Run on a LOGIN node; it changes nothing (a build probe works in a
# temporary folder that is removed) and prints a PASS/FAIL list:
#   bash slurm/check_cluster.sh
# Then once inside a job, to see the cgroup memory limit the guard reads:
#   srun --mem=1G --time=5 bash slurm/check_cluster.sh --in-job
# NO CalculiX, gmsh or FreeCAD module is needed: the toolchain folder ships
# them. Only Apptainer (or Singularity) is needed. Exit 0: no FAIL.
set -u
KIT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OPTIFEM_KIT="$KIT"
# shellcheck source=common.sh
. "$KIT/slurm/common.sh"
IN_JOB=0
NO_PROBE=0
for arg in "$@"; do
  case "$arg" in
    --in-job) IN_JOB=1 ;;
    --no-build-probe) NO_PROBE=1 ;;
    -h|--help) sed -n '2,10p' "$KIT/slurm/check_cluster.sh"; exit 0 ;;
    *) printf 'check_cluster: unknown option %s\n' "$arg" >&2; exit 2 ;;
  esac
done
FAILS=0
pass() { printf 'PASS  %-22s %s\n' "$1" "$2"; }
fail() { printf 'FAIL  %-22s %s\n' "$1" "$2"; FAILS=$((FAILS + 1)); }
info() { printf 'INFO  %-22s %s\n' "$1" "$2"; }
# Need: SIF (~0.3 GB) + toolchain folder (3.3 GB) + its tar while unpacking.
NEED_SHARED_KB=$((5 * 1024 * 1024))
# Per job folder: ~2 GB margin + 64 MB per planned solve.
NEED_WORK_KB=$(( (2 * 1024 + 64 * (@SAMPLES@ * 3 / 2 + 10)) * 1024 ))

existing_parent() {  # the nearest existing folder of a path
  local path="$1"
  while [ ! -d "$path" ] && [ "$path" != "/" ]; do path="$(dirname -- "$path")"; done
  printf '%s' "$path"
}
free_kb() { df -Pk -- "$(existing_parent "$1")" 2>/dev/null | awk 'NR==2 {print $4}'; }

cgroup_limit() {  # this process' cgroup memory limit in bytes, or empty
  local rel line limit
  if [ -f /proc/self/cgroup ]; then
    rel="$(awk -F: '$1=="0" {print $3}' /proc/self/cgroup)"
    if [ -n "$rel" ] || [ -f /sys/fs/cgroup/memory.max ]; then
      while :; do
        if [ -f "/sys/fs/cgroup$rel/memory.max" ]; then
          line="$(cat "/sys/fs/cgroup$rel/memory.max")"
          if [ "$line" != "max" ]; then limit="$line"; break; fi
        fi
        [ -z "$rel" ] || [ "$rel" = "/" ] && break
        rel="$(dirname -- "$rel")"; [ "$rel" = "/" ] && rel=""
      done
    fi
    if [ -z "${limit:-}" ]; then
      rel="$(awk -F: '$2 ~ /(^|,)memory(,|$)/ {print $3}' /proc/self/cgroup)"
      for file in "/sys/fs/cgroup/memory$rel/memory.limit_in_bytes" \
                  /sys/fs/cgroup/memory/memory.limit_in_bytes; do
        if [ -f "$file" ]; then
          line="$(cat "$file")"
          if [ "$line" -lt 4611686018427387904 ] 2>/dev/null; then limit="$line"; break; fi
        fi
      done
    fi
  fi
  printf '%s' "${limit:-}"
}

if [ "$IN_JOB" -eq 1 ]; then
  printf 'OptiFEM cluster check, inside a job (%s, node %s)\n' \
    "${SLURM_JOB_ID:-no SLURM_JOB_ID}" "${SLURMD_NODENAME:-$(hostname)}"
  LIMIT="$(cgroup_limit)"
  if [ -n "$LIMIT" ]; then
    MB=$((LIMIT / 1024 / 1024))
    if [ -n "${SLURM_MEM_PER_NODE:-}" ] && [ "$MB" -gt $((SLURM_MEM_PER_NODE * 2)) ]; then
      fail "cgroup memory limit" "$MB MB is much more than --mem=${SLURM_MEM_PER_NODE}M: the guard would plan with too much (ask your admins about ConstrainRAMSpace)"
    else
      pass "cgroup memory limit" "$MB MB visible (--mem=${SLURM_MEM_PER_NODE:-?}M); the memory guard reads it"
    fi
  else
    fail "cgroup memory limit" "none visible in this job: the guard would see the whole node's RAM (ask your admins: ConstrainRAMSpace=yes in cgroup.conf)"
  fi
  CPUS="$(nproc 2>/dev/null || echo ?)"
  info "cpus" "$CPUS usable (--cpus-per-task=${SLURM_CPUS_PER_TASK:-?})"
  printf '%d FAIL\n' "$FAILS"
  [ "$FAILS" -eq 0 ]
  exit $?
fi

printf 'OptiFEM cluster check (login node %s); package @JOB_ID@, %s mode\n' "$(hostname)" "$OPTIFEM_MODE"
info "not needed" "no CalculiX, gmsh or FreeCAD module: the toolchain folder ships ccx 2.21, gmsh 4.13.1, FreeCAD 1.1.4"

# 1. architecture and glibc
ARCH="$(uname -m)"
if [ "$ARCH" = "x86_64" ]; then pass "architecture" "$ARCH"; else fail "architecture" "$ARCH (the runner image and toolchain are x86_64)"; fi
GLIBC="$(getconf GNU_LIBC_VERSION 2>/dev/null || ldd --version 2>/dev/null | head -n 1)"
info "glibc (host)" "${GLIBC:-unknown} (the container brings its own; the host's only matters to Apptainer)"

# 2. apptainer / singularity (PATH, else the module)
RT=""
for candidate in apptainer singularity; do
  if command -v "$candidate" >/dev/null 2>&1; then RT="$candidate"; break; fi
done
if [ -z "$RT" ]; then
  if OPTIFEM_RUNTIME=apptainer optifem_load_runtime 2>/dev/null; then
    RT=apptainer
  fi
fi
if [ -n "$RT" ]; then
  VERSION="$("$RT" --version 2>&1 | head -n 1)"
  if [ -n "${OPTIFEM_APPTAINER_LOADED:-}" ]; then
    pass "$RT" "$VERSION (loaded module $OPTIFEM_APPTAINER_LOADED; $(command -v "$RT"))"
  else
    pass "$RT" "$VERSION (on PATH: $(command -v "$RT"))"
  fi
  NUM="$(printf '%s' "$VERSION" | grep -oE '[0-9]+\.[0-9]+' | head -n 1)"
  MAJOR="${NUM%%.*}"; MINOR="${NUM#*.}"
  if [ "$RT" = "apptainer" ] && [ -n "$NUM" ] && { [ "$MAJOR" -gt 1 ] || { [ "$MAJOR" -eq 1 ] && [ "$MINOR" -ge 2 ]; }; }; then
    pass "apptainer version" "$NUM >= 1.2"
  elif [ "$RT" = "apptainer" ]; then
    fail "apptainer version" "${NUM:-unknown} (need >= 1.2; set OPTIFEM_APPTAINER_MODULE in slurm/env.sh)"
  else
    info "singularity version" "${NUM:-unknown} (SingularityCE >= 3.6 has the --env option used here)"
  fi
else
  MODS=""
  if type module >/dev/null 2>&1; then
    MODS="$(module -t avail apptainer singularity 2>&1 | grep -iE '^(apptainer|singularity)' | tr '\n' ' ')"
  fi
  if [ -n "$MODS" ]; then
    fail "apptainer" "not on PATH and 'module load ${OPTIFEM_APPTAINER_MODULE:-}' failed; modules seen: $MODS(set OPTIFEM_APPTAINER_MODULE in slurm/env.sh)"
  else
    fail "apptainer" "no apptainer or singularity on PATH and no module for it (OPTIFEM_APPTAINER_MODULE=${OPTIFEM_APPTAINER_MODULE:-empty}); ask your admins for Apptainer >= 1.2"
  fi
fi

# 3. unprivileged build from a docker-archive (a tiny archive made here)
if [ -n "$RT" ] && [ "$NO_PROBE" -eq 0 ]; then
  PROBE="$(mktemp -d "${TMPDIR:-/tmp}/optifem-probe-XXXXXX")"
  (
    set -e
    cd "$PROBE"
    mkdir -p rootfs/etc
    printf 'probe\n' > rootfs/etc/optifem-probe
    tar -C rootfs -cf layer.tar etc
    LAYER="$(sha256sum layer.tar | cut -d' ' -f1)"
    printf '{"architecture":"amd64","os":"linux","config":{},"rootfs":{"type":"layers","diff_ids":["sha256:%s"]}}' "$LAYER" > config.json
    CONFIG="$(sha256sum config.json | cut -d' ' -f1)"
    mv config.json "$CONFIG.json"
    printf '[{"Config":"%s.json","RepoTags":["optifem-probe:1"],"Layers":["layer.tar"]}]' "$CONFIG" > manifest.json
    tar -cf probe.tar manifest.json "$CONFIG.json" layer.tar
  ) >/dev/null 2>&1
  if [ -f "$PROBE/probe.tar" ] && "$RT" build "$PROBE/probe.sif" "docker-archive://$PROBE/probe.tar" >"$PROBE/build.log" 2>&1; then
    pass "build (unprivileged)" "$RT build from a docker-archive works: slurm/build_sif.sh will work here"
  else
    fail "build (unprivileged)" "$RT build from a docker-archive failed ($(tail -n 1 "$PROBE/build.log" 2>/dev/null | cut -c1-160)). Options: '$RT build --fakeroot' (if your admins enabled fakeroot), build the SIF on another Linux machine with Apptainer >= 1.2 and copy it to OPTIFEM_SIF, or a remote builder"
  fi
  rm -rf -- "$PROBE"
elif [ -z "$RT" ]; then
  fail "build (unprivileged)" "not tried (no apptainer)"
fi

# 4. free space
for pair in "SIF folder:$(dirname -- "$OPTIFEM_SIF"):$NEED_SHARED_KB" \
            "toolchain folder:$(dirname -- "$OPTIFEM_TOOLCHAIN"):$NEED_SHARED_KB" \
            "work folder:$OPTIFEM_WORK:$NEED_WORK_KB"; do
  LABEL="${pair%%:*}"; REST="${pair#*:}"; DIR="${REST%:*}"; NEED="${REST##*:}"
  FREE="$(free_kb "$DIR")"
  if [ -z "$FREE" ]; then
    fail "$LABEL" "cannot read free space of $DIR"
  elif [ "$FREE" -ge "$NEED" ]; then
    pass "$LABEL" "$((FREE / 1024 / 1024)) GB free under $(existing_parent "$DIR") (needs ~$((NEED / 1024 / 1024)) GB)"
  else
    fail "$LABEL" "$((FREE / 1024)) MB free under $(existing_parent "$DIR"); needs ~$((NEED / 1024)) MB (edit slurm/env.sh)"
  fi
done

# 5. Slurm
for tool in sbatch squeue sinfo scancel sacct; do
  if command -v "$tool" >/dev/null 2>&1; then pass "$tool" "$(command -v "$tool")"; else
    if [ "$tool" = "sacct" ] || [ "$tool" = "sinfo" ]; then info "$tool" "not found (optional)"; else fail "$tool" "not on PATH"; fi
  fi
done
if command -v sinfo >/dev/null 2>&1; then
  info "partitions" "name / time limit / cpus per node / memory per node (MB) / nodes:"
  sinfo -h -o '%P %l %c %m %D' 2>/dev/null | sed 's/^/      /'
  info "requests" "this package asks (edit the #SBATCH lines to change):"
@README_RESOURCES_SH@
fi

# 6. cgroup memory inside a job
info "cgroup in a job" "run: srun --mem=1G --time=5 bash $KIT/slurm/check_cluster.sh --in-job"
printf '%d FAIL\n' "$FAILS"
[ "$FAILS" -eq 0 ]
