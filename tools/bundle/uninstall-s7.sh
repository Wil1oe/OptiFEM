#!/usr/bin/env bash
set -u
DRY=0
YES=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --yes) YES=1 ;;
  esac
done
if [ -z "${HOME:-}" ] || [ "$HOME" = "/" ]; then echo "REFUSE: HOME is empty or /"; exit 2; fi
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
if [ "$DRY" -eq 0 ] && [ "$YES" -eq 0 ]; then
  echo "ERROR: pass --yes to remove files (or --dry-run)"; exit 2
fi
remove_path() {
  path="$1"
  case "$path" in
    ""|"/"|"$HOME"|"$HOME/Mod"|"$HOME/Mod/") echo "REFUSE dangerous path: $path"; return 1 ;;
  esac
  if [ ! -e "$path" ]; then return 0; fi
  if [ "$DRY" -eq 1 ]; then echo "would remove $path"; else rm -rf "$path"; echo "removed $path"; fi
  return 0
}
if [ -n "$APPDATA" ]; then
  case "$APPDATA" in
    ""|"/"|"$HOME") echo "REFUSE app data: $APPDATA" ;;
    *) remove_path "$APPDATA/Mod/OptiFEM" ;;
  esac
fi
for path in "$HOME/.config/OptiFEM" "$HOME/.local/share/OptiFEM" "$HOME/.cache/OptiFEM"; do
  remove_path "$path"
done
find "$HOME" -maxdepth 3 -type d -name 'optifem-s7*' 2>/dev/null | while read -r bundle; do
  remove_path "$bundle"
done
echo "uninstall: done (dry-run=$DRY)"
