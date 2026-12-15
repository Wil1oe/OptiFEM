#!/usr/bin/env bash
# Build the OptiFEM offload toolchain folder and its tar (F-04, T-241).
#
#   tools/offload/build_toolchain.sh [--keep-tree] [--no-tar]
#
# Produces dist/offload/optifem-toolchain-<id>.tar.gz (+ .sha256 and
# optifem-toolchain-<id>.json = TOOLCHAIN.json + tar facts) from the SAME
# pinned inputs as image 0.1.1 (tools/offload/pins.sh):
#   freecad/   the official FreeCAD 1.1.4 AppImage, extracted (its own ccx
#              and gmsh removed, as in 0.1.x)
#   gmsh/      the official gmsh 4.13.1 Linux64 tarball
#   ccx/       ccx 2.21 from Ubuntu 24.04 apt calculix-ccx=2.21-1: the binary
#              plus every shared library it needs that the slim image does
#              not provide byte-identical (ccx/lib, PACKAGES.txt, LDD.txt)
#   bin/       gmsh -> ../gmsh/bin/gmsh, ccx (wrapper: LD_LIBRARY_PATH=ccx/lib)
#   versions.json, TOOLCHAIN.json, MANIFEST.sha256, LINKS.txt
# The tree works mounted read-only at /opt/toolchain (FreeCAD writes to HOME
# and /tmp only). Needs the slim image optifem-runner:<ver>
# (tools/offload/build_image.sh) for the library check and versions.json.
# Helper containers are named $OPTIFEM_CONTAINER_PREFIX-* (default
# optifem-build-*) and removed (--rm); no image is created or removed.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
HERE="$ROOT/tools/offload"
OUT="$ROOT/dist/offload"
CACHE="$OUT/cache"
# shellcheck source=pins.sh
. "$HERE/pins.sh"
KEEP_TREE=0
MAKE_TAR=1
for arg in "$@"; do
  case "$arg" in
    --keep-tree) KEEP_TREE=1 ;;
    --no-tar) MAKE_TAR=0; KEEP_TREE=1 ;;
    *) echo "build_toolchain: unknown option $arg" >&2; exit 2 ;;
  esac
done

VERSION="$(sed -n 's/^RUNNER_IMAGE_VERSION = "\(.*\)"/\1/p' "$ROOT/Mod/OptiFEM/core/offload.py")"
TOOLCHAIN_ID="$(sed -n 's/^TOOLCHAIN_ID = "\(.*\)"/\1/p' "$ROOT/Mod/OptiFEM/core/offload.py")"
[ -n "$TOOLCHAIN_ID" ] || { echo "build_toolchain: TOOLCHAIN_ID not found" >&2; exit 2; }
NAME="optifem-toolchain-$TOOLCHAIN_ID"
IMAGE="optifem-runner:$VERSION"
PREFIX="${OPTIFEM_CONTAINER_PREFIX:-optifem-build}"
WORK="${OPTIFEM_TOOLCHAIN_WORK:-$OUT/toolchain-build}"
TREE="$WORK/$NAME"
UIDGID="$(id -u):$(id -g)"
# Disk: the tree (~3.3 GB), the AppImage copy while extracting (0.8 GB) and
# the tar (~1.1 GB) must leave KEEP_GB free on the drive of dist/offload.
NEED_GB="${OPTIFEM_TOOLCHAIN_NEED_GB:-6}"
KEEP_GB="${OPTIFEM_BUILD_KEEP_GB:-3}"

say() { printf 'build_toolchain: %s\n' "$*"; }

docker image inspect "$IMAGE" >/dev/null 2>&1 || {
  say "the slim image $IMAGE is missing: run tools/offload/build_image.sh first"; exit 2; }
expected="$(docker run --rm --name "$PREFIX-expect-$$" --entrypoint cat "$IMAGE" /opt/optifem/expected-toolchain)"
[ "$expected" = "$TOOLCHAIN_ID" ] || {
  say "$IMAGE expects toolchain $expected, the source says $TOOLCHAIN_ID: rebuild the image"; exit 2; }

mkdir -p "$WORK"
avail_gb=$(( $(df -Pk "$WORK" | awk 'NR==2{print $4}') / 1024 / 1024 ))
if [ $((avail_gb - NEED_GB)) -lt "$KEEP_GB" ]; then
  say "refused: ${avail_gb} GB free under $WORK; needs ~${NEED_GB} GB and must leave ${KEEP_GB} GB"
  exit 2
fi
say "disk: ${avail_gb} GB free; ~${NEED_GB} GB needed; ${KEEP_GB} GB kept"

fetch "$FREECAD_APPIMAGE" "$FREECAD_URL" "$FREECAD_SHA256" "$CACHE"
fetch "$GMSH_TGZ" "$GMSH_URL" "$GMSH_SHA256" "$CACHE"

started=$(date +%s)
rm -rf "$TREE" "$WORK/ccx-all"
mkdir -p "$TREE/bin" "$TREE/ccx/bin" "$TREE/ccx/lib" "$TREE/gmsh" "$WORK/ccx-all"

# 1. ccx 2.21 from the pinned apt package (helper container from the base
#    image, root inside, output owned by the invoking user).
say "ccx: apt calculix-ccx=$CCX_VERSION in $BASE_IMAGE"
docker run --rm --name "$PREFIX-ccx-$$" --network bridge \
  -v "$WORK/ccx-all:/out" "$BASE_IMAGE" sh -euc '
    export DEBIAN_FRONTEND=noninteractive
    apt-get update >/dev/null
    apt-get install -y --no-install-recommends calculix-ccx='"$CCX_VERSION"' >/out/apt.log 2>&1
    cp /usr/bin/ccx /out/ccx
    ldd /usr/bin/ccx > /out/ldd-apt.txt
    : > /out/libs.txt
    for lib in $(ldd /usr/bin/ccx | awk "/=> \\//{print \$3}"); do
      real=$(readlink -f "$lib")
      soname=$(basename "$lib")
      cp "$real" "/out/$soname"
      pkg=$(dpkg -S "$real" 2>/dev/null | head -1 | cut -d: -f1 || true)
      [ -n "$pkg" ] || pkg=$(dpkg -S "$lib" 2>/dev/null | head -1 | cut -d: -f1 || true)
      echo "$soname $pkg" >> /out/libs.txt
    done
    for pkg in calculix-ccx $(cut -d" " -f2 /out/libs.txt | sort -u); do
      dpkg-query -W -f="\${Package} \${Version}\n" "$pkg" 2>/dev/null || true
    done | sort -u > /out/PACKAGES.txt
    chown -R '"$UIDGID"' /out'
cp "$WORK/ccx-all/ccx" "$TREE/ccx/bin/ccx"
chmod 0755 "$TREE/ccx/bin/ccx"
cp "$WORK/ccx-all/PACKAGES.txt" "$TREE/ccx/PACKAGES.txt"

# 2. Keep only the libraries the slim image lacks (or has with other bytes);
#    glibc itself always comes from the image.
say "ccx: library check inside $IMAGE"
docker run --rm --name "$PREFIX-ccxlibs-$$" --user "$UIDGID" --entrypoint sh \
  -v "$WORK/ccx-all:/all:ro" -v "$TREE:/tc" "$IMAGE" -euc '
    : > /tc/ccx/LIBS.txt
    while read -r soname pkg; do
      case "$soname" in
        libc.so.*|libm.so.*|ld-linux*|libpthread.so.*|libdl.so.*|librt.so.*)
          echo "$soname system (glibc)" >> /tc/ccx/LIBS.txt; continue ;;
      esac
      mine=$(sha256sum "/all/$soname" | cut -d" " -f1)
      have=""
      for dir in /lib/x86_64-linux-gnu /usr/lib/x86_64-linux-gnu; do
        if [ -e "$dir/$soname" ]; then have=$(sha256sum "$(readlink -f "$dir/$soname")" | cut -d" " -f1); break; fi
      done
      if [ -n "$have" ] && [ "$have" = "$mine" ]; then
        echo "$soname system (identical, $pkg)" >> /tc/ccx/LIBS.txt
      else
        cp "/all/$soname" "/tc/ccx/lib/$soname"
        echo "$soname toolchain ($pkg)" >> /tc/ccx/LIBS.txt
      fi
    done < /all/libs.txt'
cat > "$TREE/bin/ccx" <<'EOF'
#!/bin/sh
# ccx 2.21 of the OptiFEM toolchain with the libraries shipped beside it.
HERE="$(dirname -- "$(readlink -f -- "$0")")/.."
LD_LIBRARY_PATH="$HERE/ccx/lib"
export LD_LIBRARY_PATH
exec "$HERE/ccx/bin/ccx" "$@"
EOF
chmod 0755 "$TREE/bin/ccx"

# 3. FreeCAD (extracted AppImage) and gmsh, as in image 0.1.x.
say "FreeCAD: extracting $FREECAD_APPIMAGE"
docker run --rm --name "$PREFIX-freecad-$$" --user "$UIDGID" --entrypoint sh \
  -v "$CACHE:/cache:ro" -v "$TREE:/tc" "$IMAGE" -euc '
    cd /tc
    cp "/cache/'"$FREECAD_APPIMAGE"'" /tc/.FreeCAD.AppImage
    chmod +x /tc/.FreeCAD.AppImage
    /tc/.FreeCAD.AppImage --appimage-extract >/dev/null
    rm -f /tc/.FreeCAD.AppImage
    mv squashfs-root freecad
    find freecad -type f \( -name ccx -o -name "ccx_*" -o -name gmsh \) -path "*/bin/*" \
      -print -delete | sed "s,^freecad/,squashfs-root/," > /tc/freecad-removed-tools.txt
    tar -xzf "/cache/'"$GMSH_TGZ"'" -C /tc/gmsh --strip-components=1
    chmod -R a+rX /tc'
ln -s ../gmsh/bin/gmsh "$TREE/bin/gmsh"

# 4. versions.json and the ldd check, inside the slim image with the tree
#    mounted READ-ONLY (proves it works read-only).
say "versions.json and ldd inside $IMAGE (toolchain mounted :ro)"
docker run --rm --name "$PREFIX-tcver-$$" --user "$UIDGID" --entrypoint sh \
  -v "$TREE:/opt/toolchain:ro" "$IMAGE" /opt/optifem/versions.sh > "$WORK/versions.json"
python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$WORK/versions.json"
cp "$WORK/versions.json" "$TREE/versions.json"
docker run --rm --name "$PREFIX-tcldd-$$" --user "$UIDGID" --entrypoint sh \
  -v "$TREE:/opt/toolchain:ro" "$IMAGE" -c '
    echo "## ldd ccx/bin/ccx (LD_LIBRARY_PATH=/opt/toolchain/ccx/lib)"
    LD_LIBRARY_PATH=/opt/toolchain/ccx/lib ldd /opt/toolchain/ccx/bin/ccx
    echo "## ldd gmsh/bin/gmsh"; ldd /opt/toolchain/gmsh/bin/gmsh
    echo "## ldd freecad/usr/bin/freecadcmd (AppImage lib dir)"
    LD_LIBRARY_PATH=/opt/toolchain/freecad/usr/lib ldd /opt/toolchain/freecad/usr/bin/freecadcmd
  ' > "$WORK/LDD.txt" 2>&1
if grep -q "not found" "$WORK/LDD.txt"; then
  say "a library is missing in $IMAGE (see $WORK/LDD.txt):"; grep "not found" "$WORK/LDD.txt"; exit 4
fi
cp "$WORK/LDD.txt" "$TREE/ccx/LDD.txt"
cat "$TREE/versions.json"

# 5. Manifest and TOOLCHAIN.json.
python3 "$HERE/toolchain.py" build --root "$TREE" --id "$TOOLCHAIN_ID" \
  --versions "$TREE/versions.json"
python3 "$HERE/toolchain.py" verify --root "$TREE" --expect "$TOOLCHAIN_ID" --full
say "tree $TREE built in $(( $(date +%s) - started )) s ($(du -sh "$TREE" | cut -f1))"
rm -rf "$WORK/ccx-all"

if [ "$MAKE_TAR" = 1 ]; then
  tar_path="$OUT/$NAME.tar.gz"
  say "packing $tar_path"
  tar --sort=name --owner=0 --group=0 --numeric-owner -C "$WORK" -cf - "$NAME" \
    | gzip -6 > "$tar_path.part"
  mv "$tar_path.part" "$tar_path"
  ( cd "$OUT" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" )
  python3 - "$TREE/TOOLCHAIN.json" "$tar_path" "$OUT/$NAME.json" <<'PY'
import hashlib, json, os, sys
info = json.load(open(sys.argv[1]))
tar = sys.argv[2]
digest = hashlib.sha256()
with open(tar, "rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        digest.update(chunk)
info["tar"] = {"name": os.path.basename(tar), "bytes": os.path.getsize(tar),
               "sha256": digest.hexdigest()}
with open(sys.argv[3], "w") as handle:
    json.dump(info, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
  cat "$OUT/$NAME.tar.gz.sha256"
  if [ "$KEEP_TREE" = 0 ]; then rm -rf "$TREE"; fi
fi
say "done"
