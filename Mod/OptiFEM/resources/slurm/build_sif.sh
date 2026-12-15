#!/bin/bash
# OptiFEM Slurm package @JOB_ID@: build the runner image @IMAGE_TAG@ as an
# Apptainer SIF ONCE per cluster (login node; no root needed for a
# docker-archive source on Apptainer >= 1.2):
#   bash slurm/build_sif.sh [optifem-runner-@IMAGE_VERSION@.tar.gz] [--force]
# The tar (and its .sha256 file) come from the OptiFEM computer's
# <app data>/OptiFEM/offload/ folder; default: next to OPTIFEM_SIF.
# Checks the tar's sha256, then:
#   apptainer build <OPTIFEM_SIF> docker-archive://optifem-runner-@IMAGE_VERSION@.tar.gz
set -eu
KIT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OPTIFEM_KIT="$KIT"
# shellcheck source=common.sh
. "$KIT/slurm/common.sh"
TAR=""
FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,10p' "$KIT/slurm/build_sif.sh"; exit 0 ;;
    *) TAR="$arg" ;;
  esac
done
NAME="optifem-runner-$OPTIFEM_IMAGE_VERSION.tar.gz"
TAR="${TAR:-$(dirname -- "$OPTIFEM_SIF")/$NAME}"
[ -f "$TAR" ] || optifem_die "no image tar $TAR (copy $NAME and $NAME.sha256 from <app data>/OptiFEM/offload/)"
[ -f "$TAR.sha256" ] || optifem_die "no $TAR.sha256 next to the tar (copy it too)"
EXPECTED="$(cut -d' ' -f1 < "$TAR.sha256")"
ACTUAL="$(sha256sum "$TAR" | cut -d' ' -f1)"
[ "$EXPECTED" = "$ACTUAL" ] || optifem_die "sha256 of $TAR is $ACTUAL, expected $EXPECTED (copy it again)"
optifem_say "image tar sha256 ok ($ACTUAL)"
case "$OPTIFEM_RUNTIME" in
  docker)
    # Testing only: the image is loaded in docker; there is no SIF.
    docker image inspect "$OPTIFEM_IMAGE" >/dev/null 2>&1 \
      || optifem_die "docker runtime (testing): image $OPTIFEM_IMAGE not loaded"
    optifem_say "docker runtime (testing): image $OPTIFEM_IMAGE present; no SIF built"
    exit 0
    ;;
esac
if [ -f "$OPTIFEM_SIF" ] && [ "$FORCE" -eq 0 ]; then
  optifem_say "SIF exists: $OPTIFEM_SIF (--force rebuilds it)"
  exit 0
fi
optifem_load_runtime || exit 2
[ -n "${OPTIFEM_APPTAINER_LOADED:-}" ] && optifem_say "loaded module $OPTIFEM_APPTAINER_LOADED"
optifem_say "$("$OPTIFEM_RUNTIME" --version 2>&1 | head -n 1)"
mkdir -p -- "$(dirname -- "$OPTIFEM_SIF")"
PART="${OPTIFEM_SIF%.sif}.partial.sif"
rm -f -- "$PART"
if ! "$OPTIFEM_RUNTIME" build "$PART" "docker-archive://$TAR"; then
  # Some builds read only an uncompressed archive: retry with one.
  optifem_say "retrying with an uncompressed copy of the tar"
  RAW="$(mktemp -d "${TMPDIR:-/tmp}/optifem-sif-XXXXXX")"
  gunzip -c "$TAR" > "$RAW/image.tar" || { rm -rf -- "$RAW"; optifem_die "cannot unpack $TAR"; }
  if ! "$OPTIFEM_RUNTIME" build "$PART" "docker-archive://$RAW/image.tar"; then
    rm -rf -- "$RAW" "$PART"
    optifem_die "apptainer build failed (see slurm/check_cluster.sh for fakeroot/remote build options)"
  fi
  rm -rf -- "$RAW"
fi
mv -f -- "$PART" "$OPTIFEM_SIF"
optifem_say "SIF built: $OPTIFEM_SIF ($(du -h "$OPTIFEM_SIF" | cut -f1))"
