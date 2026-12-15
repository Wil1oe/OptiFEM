# Pinned inputs of the OptiFEM offload runner image and toolchain folder
# (sourced by build_image.sh and build_toolchain.sh; T-241). The same pins
# as image 0.1.1: changing any of them means a new toolchain id.
BASE_IMAGE="ubuntu:24.04@sha256:73b999393d07f2bf65a40373778a44dc9a6d54ad7718d29247d8ff9413c4d6a8"
CCX_VERSION="2.21-1"
FREECAD_APPIMAGE="FreeCAD_1.1.4-Linux-x86_64-py311.AppImage"
FREECAD_URL="https://github.com/FreeCAD/FreeCAD/releases/download/1.1.4/$FREECAD_APPIMAGE"
FREECAD_SHA256="f6dc6ba676e5ac96a565ebc8d657232f94c6158e85b4352141bd1a46f6b43434"
GMSH_TGZ="gmsh-4.13.1-Linux64.tgz"
GMSH_URL="https://gmsh.info/bin/Linux/$GMSH_TGZ"
GMSH_SHA256="6c9f030d20388392968e40d15f6ebb5e1d46f29c92b7afb14cee728d30e8a08f"

# fetch <name> <url> <sha256> <cache dir>: download once, then check the pin.
fetch() {
  local name="$1" url="$2" sum="$3" cache="$4" path="$4/$1" got
  mkdir -p "$cache"
  if [ ! -f "$path" ]; then
    echo "pins: downloading $url"
    curl -fsSL --retry 3 -o "$path.part" "$url"
    mv "$path.part" "$path"
  fi
  got="$(sha256sum "$path" | awk '{print $1}')"
  if [ -z "$sum" ]; then
    echo "pins: no pinned sha256 for $name (got $got)" >&2; return 3
  fi
  if [ "$got" != "$sum" ]; then
    echo "pins: sha256 mismatch for $name: $got != $sum" >&2; return 3
  fi
  echo "pins: ok $name $got"
}

# docker_free_gb: whole GB free on the drive holding Docker's data root.
docker_free_gb() {
  local root probe kb
  root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)"
  probe="$root"; [ -e "$probe" ] || probe=/
  kb="$(df -Pk "$probe" 2>/dev/null | awk 'NR==2{print $4}')"
  [ -n "$kb" ] || kb="$(df -Pk / | awk 'NR==2{print $4}')"
  echo $((kb / 1024 / 1024))
}
