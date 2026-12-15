#!/usr/bin/env bash
set -u
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
DRY=0
if [ "$#" -ge 1 ] && [ "$1" = "--dry-run" ]; then DRY=1; fi
APPDATA="${APPDATA:-}"
if [ -z "$APPDATA" ]; then
  for candidate in freecad.cmd freecadcmd FreeCADCmd; do
    if command -v "$candidate" >/dev/null 2>&1; then
      APPDATA="$("$candidate" -c "import FreeCAD; print(FreeCAD.getUserAppDataDir())" 2>/dev/null | grep '^/' | tail -n 1)"
      [ -n "$APPDATA" ] && break
    fi
  done
fi
if [ -z "$APPDATA" ]; then
  for candidate in "$HOME/snap/freecad/common" "$HOME/snap/freecad/current/.local/share/FreeCAD" "$HOME/.local/share/FreeCAD"; do
    [ -d "$candidate" ] && { APPDATA="$candidate"; break; }
  done
fi
if [ -z "$APPDATA" ]; then echo "ERROR: FreeCAD app data not found (set APPDATA=...)"; exit 2; fi
case "$APPDATA" in ""|"/"|"$HOME") echo "REFUSE dangerous app data path: $APPDATA"; exit 2;; esac
TARGET="$APPDATA/Mod/OptiFEM"
echo "app data: $APPDATA"
echo "target:   $TARGET"
if [ "$DRY" -eq 1 ]; then
  echo "DRY-RUN: would remove only $TARGET and copy $ROOT/Mod/OptiFEM"
  exit 0
fi
mkdir -p "$APPDATA/Mod"
if [ -e "$TARGET" ]; then rm -rf "$TARGET"; fi
cp -R "$ROOT/Mod/OptiFEM" "$TARGET"
if [ -f "$TARGET/package.xml" ]; then
  echo "OK: installed $TARGET"
  exit 0
fi
echo "ERROR: install incomplete (package.xml missing)"; exit 1
