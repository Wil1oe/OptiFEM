#!/bin/bash
# OptiFEM Slurm package @JOB_ID@: set up the toolchain folder (FreeCAD,
# gmsh, ccx: @TOOLCHAIN_ID@) ONCE per cluster, the same rules as the SSH
# offload (T-241): unpack into <folder>.partial, verify the FULL manifest
# (every file's sha256, the links, the id) inside the runner image, then an
# atomic rename to <folder> and a <folder>.verified mark. A failed unpack or
# verify removes the .partial folder; a damaged folder is moved aside.
#   bash slurm/setup_toolchain.sh [@TOOLCHAIN_NAME@.tar.gz]
# The tar (and its .sha256 file) come from <app data>/OptiFEM/offload/;
# default: next to the folder. Needs the SIF (slurm/build_sif.sh) first.
set -eu
KIT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OPTIFEM_KIT="$KIT"
# shellcheck source=common.sh
. "$KIT/slurm/common.sh"
case "${1:-}" in -h|--help) sed -n '2,11p' "$KIT/slurm/setup_toolchain.sh"; exit 0 ;; esac
NAME="@TOOLCHAIN_NAME@.tar.gz"
DIR="$(dirname -- "$OPTIFEM_TOOLCHAIN")"
TAR="${1:-$DIR/$NAME}"
TC="$OPTIFEM_TOOLCHAIN"
if [ -f "$TC.verified" ] && [ -f "$TC/MANIFEST.sha256" ] \
    && [ "$(cut -d' ' -f1 < "$TC.verified")" = "$(sha256sum "$TC/MANIFEST.sha256" | cut -d' ' -f1)" ]; then
  optifem_say "toolchain ready (verified): $TC"
  exit 0
fi
[ -f "$TAR" ] || optifem_die "no toolchain tar $TAR (copy $NAME and $NAME.sha256 from <app data>/OptiFEM/offload/)"
[ -f "$TAR.sha256" ] || optifem_die "no $TAR.sha256 next to the tar (copy it too)"
EXPECTED="$(cut -d' ' -f1 < "$TAR.sha256")"
ACTUAL="$(sha256sum "$TAR" | cut -d' ' -f1)"
[ "$EXPECTED" = "$ACTUAL" ] || optifem_die "sha256 of $TAR is $ACTUAL, expected $EXPECTED (copy it again)"
optifem_say "toolchain tar sha256 ok"
optifem_load_runtime || exit 2
mkdir -p -- "$DIR" "$OPTIFEM_WORK"
PART="$TC.partial"
rm -rf -- "$PART"
mkdir -- "$PART"
optifem_say "unpacking into $PART"
if ! tar -xzf "$TAR" -C "$PART" --strip-components=1 --no-same-owner; then
  rm -rf -- "$PART"
  optifem_die "unpack of $TAR failed"
fi
optifem_say "verifying every file (inside the runner image)"
SAVED="$OPTIFEM_TOOLCHAIN"
OPTIFEM_TOOLCHAIN="$PART"
unset SLURM_JOB_ID
optifem_runtime_argv verify-toolchain --full
OPTIFEM_TOOLCHAIN="$SAVED"
set +e
"${OPTIFEM_ARGV[@]}"
RC=$?
set -e
if [ "$RC" -ne 0 ]; then
  rm -rf -- "$PART"
  optifem_die "toolchain verification failed (exit $RC); nothing kept"
fi
find "$PART" -type f -exec chmod a-w {} +
rm -f -- "$TC.verified"
if [ -e "$TC" ]; then
  ASIDE="$TC.damaged-$(date -u +%Y%m%dT%H%M%SZ)"
  mv -T -- "$TC" "$ASIDE"
  optifem_say "previous folder moved aside: $ASIDE"
fi
mv -T -- "$PART" "$TC"
sha256sum "$TC/MANIFEST.sha256" | cut -d' ' -f1 > "$TC.verified.tmp"
mv -f -- "$TC.verified.tmp" "$TC.verified"
optifem_say "toolchain ready: $TC"
