#!/usr/bin/env bash
# Build the slim OptiFEM offload runner image and its tar (F-04, T-239/T-241).
#
#   tools/offload/build_image.sh            build, tag optifem-runner:<ver>, save the tar
#   tools/offload/build_image.sh --no-save  build and tag only
#
# T-241: the image holds the OS, the system libraries, python3/numpy, tini,
# optifem-job, the freecadcmd wrapper and the addon; the FreeCAD/gmsh/ccx
# toolchain is a separate folder (tools/offload/build_toolchain.sh) mounted
# read-only at /opt/toolchain. The image expects the toolchain id
# core/offload.py TOOLCHAIN_ID (label org.optifem.toolchain).
#
# Writes dist/offload/optifem-runner-<ver>.tar.gz, its .sha256 and
# optifem-runner-<ver>.versions.txt. Only images tagged optifem-runner:* are
# created; nothing is pruned or removed.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
HERE="$ROOT/tools/offload"
OUT="$ROOT/dist/offload"
CTX="$OUT/context"
SAVE=1
[ "${1:-}" = "--no-save" ] && SAVE=0
# shellcheck source=pins.sh
. "$HERE/pins.sh"

# The image version is core/offload.py RUNNER_IMAGE_VERSION (what job
# packages ask for), not the addon version; the toolchain id likewise.
VERSION="$(sed -n 's/^RUNNER_IMAGE_VERSION = "\(.*\)"/\1/p' "$ROOT/Mod/OptiFEM/core/offload.py")"
TOOLCHAIN_ID="$(sed -n 's/^TOOLCHAIN_ID = "\(.*\)"/\1/p' "$ROOT/Mod/OptiFEM/core/offload.py")"
[ -n "$VERSION" ] || { echo "build_image: RUNNER_IMAGE_VERSION not found" >&2; exit 2; }
[ -n "$TOOLCHAIN_ID" ] || { echo "build_image: TOOLCHAIN_ID not found" >&2; exit 2; }
# Helper containers are named $PREFIX-*; nothing else is created or removed.
PREFIX="${OPTIFEM_CONTAINER_PREFIX:-optifem-build}"
TAG="optifem-runner:$VERSION"
# Disk: the slim image (~0.7 GB), its tar (~0.3 GB) and the context must leave
# at least KEEP_GB free on the Docker drive.
NEED_GB="${OPTIFEM_BUILD_NEED_GB:-2}"
KEEP_GB="${OPTIFEM_BUILD_KEEP_GB:-5}"

say() { printf 'build_image: %s\n' "$*"; }

avail_gb="$(docker_free_gb)"
if [ $((avail_gb - NEED_GB)) -lt "$KEEP_GB" ]; then
  say "refused: ${avail_gb} GB free on the Docker drive; the build needs ~${NEED_GB} GB and must leave ${KEEP_GB} GB"
  exit 2
fi
say "disk: ${avail_gb} GB free; ~${NEED_GB} GB needed; ${KEEP_GB} GB kept"

# Build context: the scripts and the addon tree (no toolchain inputs).
rm -rf "$CTX"
mkdir -p "$CTX/addon/Mod"
cp "$HERE/Dockerfile" "$HERE/freecadcmd" "$HERE/optifem-job" "$HERE/versions.sh" \
   "$HERE/toolchain.py" "$CTX/"
( cd "$ROOT/Mod" && tar --exclude='__pycache__' --exclude='*.pyc' -cf - OptiFEM ) \
  | tar -xf - -C "$CTX/addon/Mod"
ADDON_SHA="$(cd "$ROOT/Mod" && python3 -c 'import sys; sys.path.insert(0, "."); from OptiFEM.core import offload; print(offload.addon_manifest(sys.argv[1])["tree_sha256"])' "$CTX/addon/Mod/OptiFEM")"
say "addon tree $ADDON_SHA; toolchain $TOOLCHAIN_ID"

started=$(date +%s)
docker build --pull=false -t "$TAG" \
  --build-arg BASE_IMAGE="$BASE_IMAGE" \
  --build-arg IMAGE_TAG="$TAG" --build-arg ADDON_SHA="$ADDON_SHA" \
  --build-arg TOOLCHAIN_ID="$TOOLCHAIN_ID" \
  --label org.optifem.addon_tree_sha256="$ADDON_SHA" \
  --label org.optifem.freecad_appimage_sha256="$FREECAD_SHA256" \
  --label org.optifem.gmsh_sha256="$GMSH_SHA256" \
  "$CTX"
say "built $TAG in $(( $(date +%s) - started )) s"
rm -rf "$CTX"

image_id="$(docker image inspect "$TAG" --format '{{.Id}}')"
image_size="$(docker image inspect "$TAG" --format '{{.Size}}')"
{
  echo "image: $TAG"
  echo "image_id: $image_id"
  echo "image_size_bytes: $image_size"
  echo "base_image: $BASE_IMAGE"
  echo "toolchain_id: $TOOLCHAIN_ID"
  echo "toolchain: optifem-toolchain-$TOOLCHAIN_ID (separate folder, mounted at /opt/toolchain:ro)"
  echo "addon_tree_sha256: $ADDON_SHA"
  echo "expected-toolchain:"
  docker run --rm --name "$PREFIX-versions-$$" --entrypoint cat "$TAG" /opt/optifem/expected-toolchain
} > "$OUT/versions.txt"
cat "$OUT/versions.txt"

if [ "$SAVE" = 1 ]; then
  tar_path="$OUT/optifem-runner-$VERSION.tar.gz"
  say "saving $TAG to $tar_path"
  docker save "$TAG" | gzip -6 > "$tar_path.part"
  mv "$tar_path.part" "$tar_path"
  ( cd "$OUT" && sha256sum "$(basename "$tar_path")" > "$(basename "$tar_path").sha256" )
  echo "tar_bytes: $(stat -c %s "$tar_path")" >> "$OUT/versions.txt"
  echo "tar_sha256: $(awk '{print $1}' "$tar_path.sha256")" >> "$OUT/versions.txt"
  cat "$tar_path.sha256"
fi
# A per-version copy next to the tar; the SSH offload reads its
# image_id/image_size_bytes to decide whether the remote needs the tar.
cp "$OUT/versions.txt" "$OUT/optifem-runner-$VERSION.versions.txt"
say "done"
