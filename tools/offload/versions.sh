#!/bin/sh
# Prints the runner toolchain as JSON. T-241: run in the slim image with the
# toolchain folder mounted (build_toolchain.sh writes it as
# <toolchain>/versions.json); the ccx/SPOOLES package versions come from the
# toolchain's ccx/PACKAGES.txt when dpkg does not know them.
TC="${OPTIFEM_TOOLCHAIN_ROOT:-/opt/toolchain}"
fc="$(QT_QPA_PLATFORM=offscreen /usr/local/bin/freecadcmd -c 'import FreeCAD, sys; print("FCVER=" + ".".join(FreeCAD.Version()[:3])); print("FCPY=" + sys.version.split()[0]); import numpy; print("FCNUMPY=" + numpy.__version__)' 2>/dev/null)"
fcver="$(printf '%s\n' "$fc" | sed -n 's/^FCVER=//p' | head -1)"
fcpy="$(printf '%s\n' "$fc" | sed -n 's/^FCPY=//p' | head -1)"
fcnp="$(printf '%s\n' "$fc" | sed -n 's/^FCNUMPY=//p' | head -1)"
gm="$(gmsh --version 2>&1 | head -1)"
cx="$(ccx -v 2>&1 | grep -o 'Version [0-9.]*' | head -1 | sed 's/Version //')"
pkg() {  # name...: dpkg version, else the toolchain's PACKAGES.txt
  for name in "$@"; do
    v="$(dpkg-query -W -f='${Version}' "$name" 2>/dev/null)"
    [ -n "$v" ] && { echo "$v"; return; }
    v="$(awk -v n="$name" '$1 == n || $1 == n":amd64" {print $2; exit}' "$TC/ccx/PACKAGES.txt" 2>/dev/null)"
    [ -n "$v" ] && { echo "$v"; return; }
  done
}
cxpkg="$(pkg calculix-ccx)"
sp="$(pkg libspooles2.2t64 libspooles2.2)"
py="$(python3 -c 'import sys; print(sys.version.split()[0])')"
np="$(python3 -c 'import numpy; print(numpy.__version__)')"
os="$(. /etc/os-release; echo "$PRETTY_NAME")"
cat <<EOF
{
  "freecad": "$fcver",
  "freecad_python": "$fcpy",
  "freecad_numpy": "$fcnp",
  "gmsh": "$gm",
  "ccx": "$cx",
  "calculix_ccx_package": "$cxpkg",
  "spooles_package": "$sp",
  "python": "$py",
  "numpy": "$np",
  "os": "$os",
  "image": "${OPTIFEM_RUNNER_IMAGE:-}",
  "addon_tree_sha256": "${OPTIFEM_IMAGE_ADDON_SHA:-}",
  "toolchain": "${OPTIFEM_TOOLCHAIN_ID:-}"
}
EOF
