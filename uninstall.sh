#!/usr/bin/env bash
# Remove only files OptiFEM installed; other addons, user ParaView/TeX and
# system tools stay. Vendored components and backups are removed only on request.
set -u
usage() {
  cat <<'USAGE'
Usage: uninstall.sh [--dry-run] [--yes] [--remove-paraview=yes|no]
                    [--remove-tex=yes|no] [--remove-backups=yes|no]
  --dry-run               list what would be removed or kept; change nothing
  --yes                   remove files (required unless --dry-run)
  --remove-paraview=yes|no  remove the vendored ParaView (default: ask, no if non-interactive)
  --remove-tex=yes|no       remove the vendored TeX (default: ask, no if non-interactive)
  --remove-backups=yes|no   remove <appdata>/OptiFEM/backups (default: no; backups are kept)
USAGE
}
DRY=0
YES=0
REMOVE_PV="${OPTIFEM_REMOVE_PARAVIEW:-ask}"
REMOVE_TEX="${OPTIFEM_REMOVE_TEX:-ask}"
REMOVE_BACKUPS=no
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --yes) YES=1 ;;
    --remove-paraview=yes) REMOVE_PV=yes ;;
    --remove-paraview=no) REMOVE_PV=no ;;
    --remove-tex=yes) REMOVE_TEX=yes ;;
    --remove-tex=no) REMOVE_TEX=no ;;
    --remove-backups=yes) REMOVE_BACKUPS=yes ;;
    --remove-backups=no) REMOVE_BACKUPS=no ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown option: $arg" >&2; exit 2 ;;
  esac
done
for mode in "$REMOVE_PV" "$REMOVE_TEX"; do
  case "$mode" in ask|yes|no) ;; *) echo "ERROR: --remove-*= must be yes or no" >&2; exit 2 ;; esac
done
[ -n "${HOME:-}" ] && [ "$HOME" != "/" ] || { echo "REFUSE: HOME is empty or /"; exit 2; }
[ "$DRY" -eq 1 ] && echo "dry-run: --remove-backups=$REMOVE_BACKUPS"
if [ "$DRY" -eq 0 ] && [ "$YES" -eq 0 ]; then
  echo "ERROR: pass --yes to remove files (or --dry-run)"; exit 2
fi

json_field_file() {
  python3 - "$1" "$2" <<'PY' 2>/dev/null
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    raise SystemExit(0)
value = data.get(sys.argv[2])
if value:
    print(value)
PY
}

json_field() {
  kind="$1"; field="$2"; value=""
  [ -f "$CONFIG_DIR/$kind.json" ] && value="$(json_field_file "$CONFIG_DIR/$kind.json" "$field" || true)"
  if [ -z "$value" ] && [ -f "$LEGACY_CONFIG/$kind.json" ]; then
    value="$(json_field_file "$LEGACY_CONFIG/$kind.json" "$field" || true)"
  fi
  [ -n "$value" ] && printf '%s\n' "$value"
}

is_tty() { [ -t 0 ]; }

freecad_data_dirs() {
  local candidate
  for candidate in "${SNAP_USER_COMMON:-}" "${SNAP_USER_DATA:-}"; do
    [ -n "$candidate" ] && [ -d "$candidate" ] && printf '%s\n' "$candidate"
  done
  [ -n "${XDG_DATA_HOME:-}" ] && [ -d "${XDG_DATA_HOME}/FreeCAD" ] && \
    printf '%s\n' "${XDG_DATA_HOME}/FreeCAD"
  for candidate in "$HOME/.local/share/FreeCAD" \
                   "$HOME/Library/Application Support/FreeCAD" \
                   "$HOME"/snap/*/common; do
    [ -d "$candidate" ] && printf '%s\n' "$candidate"
  done
  return 0
}

remove_path() {
  path="$1"
  case "$path" in
    ""|"/"|"$HOME"|"$HOME/Mod"|"$HOME/Mod/") echo "REFUSE dangerous path: $path"; return 1 ;;
  esac
  if [ ! -e "$path" ]; then return 0; fi
  if [ "$DRY" -eq 1 ]; then echo "would remove $path"; else rm -rf "$path"; echo "removed $path"; fi
}

handle_backups() {
  path="$1"
  [ -e "$path" ] || return 0
  if [ "$REMOVE_BACKUPS" = yes ]; then
    remove_path "$path"
    return
  fi
  count="$(find "$path" -type f 2>/dev/null | wc -l | tr -d ' ')"
  prefix="kept"
  [ "$DRY" -eq 1 ] && prefix="would keep"
  echo "$prefix $path ($count files); pass --remove-backups=yes to delete"
}

under_vendor() {
  case "$1" in
    "$VENDOR"/*) return 0 ;;
  esac
  return 1
}

component_root() {
  kind="$1"; path="$2"
  case "$kind" in
    paraview)
      case "$path" in
        "$VENDOR"/paraview/ParaView-*/bin/pvbatch|"$VENDOR"/paraview/ParaView-*/bin/pvpython)
          dirname "$(dirname "$path")" ;;
        *) printf '%s\n' "$path" ;;
      esac ;;
    tex)
      case "$path" in
        "$VENDOR"/tex/bin/*/pdflatex) printf '%s\n' "$VENDOR/tex" ;;
        *) printf '%s\n' "$path" ;;
      esac ;;
    *) printf '%s\n' "$path" ;;
  esac
}

remove_component() {
  kind="$1"; field="$2"; label="$3"; flag="$4"
  path="$(json_field "$kind" "$field" || true)"
  by="$(json_field "$kind" installed_by || true)"
  if [ -z "$path" ]; then
    [ "$DRY" -eq 1 ] || rm -f "$CONFIG_DIR/$kind.json" "$LEGACY_CONFIG/$kind.json"
    return 0
  fi
  root="$(component_root "$kind" "$path")"
  if [ "$by" != "optifem" ] || ! under_vendor "$root"; then
    [ "$DRY" -eq 1 ] || rm -f "$CONFIG_DIR/$kind.json" "$LEGACY_CONFIG/$kind.json"
    return 0
  fi
  do_remove=0
  case "$flag" in
    yes) do_remove=1 ;;
    no) do_remove=0 ;;
    ask)
      if is_tty; then
        printf 'Remove %s installed by OptiFEM at %s? [y/N] ' "$label" "$root"
        read -r answer || answer=""
        case "$answer" in y|Y|yes|YES) do_remove=1 ;; esac
      else
        echo "Keeping $label at $root (non-interactive; pass the matching --remove-*=yes to remove)."
      fi ;;
  esac
  if [ "$do_remove" -eq 1 ]; then
    remove_path "$root"
  else
    echo "Keeping $label at $root."
  fi
  [ "$DRY" -eq 1 ] || rm -f "$CONFIG_DIR/$kind.json" "$LEGACY_CONFIG/$kind.json"
}

sweep_vendor_dir() {
  kind="$1"; root="$2"; label="$3"; flag="$4"
  [ -n "$VENDOR" ] || return 0
  [ -n "$root" ] && [ -d "$root" ] || return 0
  do_remove=0
  case "$flag" in
    yes) do_remove=1 ;;
    no) do_remove=0 ;;
    ask)
      if is_tty; then
        printf 'Remove %s installed by OptiFEM at %s? [y/N] ' "$label" "$root"
        read -r answer || answer=""
        case "$answer" in y|Y|yes|YES) do_remove=1 ;; esac
      else
        echo "Keeping $label at $root (non-interactive; pass --remove-$kind=yes to remove)."
      fi ;;
  esac
  if [ "$do_remove" -eq 1 ]; then
    remove_path "$root"
    [ "$DRY" -eq 1 ] || {
      [ -n "${CONFIG_DIR:-}" ] && rm -f "$CONFIG_DIR/$kind.json"
      [ -n "${LEGACY_CONFIG:-}" ] && rm -f "$LEGACY_CONFIG/$kind.json"
    }
  fi
}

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
  while IFS= read -r candidate; do
    [ -n "$candidate" ] && [ -d "$candidate" ] && { APPDATA="$candidate"; break; }
  done < <(freecad_data_dirs)
fi
APPDATA="${APPDATA%/}"
HOST_DIR="${APPDATA:+$APPDATA/OptiFEM}"
VENDOR="${HOST_DIR:+$HOST_DIR/vendor}"
CONFIG_DIR="${HOST_DIR:+$HOST_DIR/config}"
LEGACY_CONFIG="$HOME/.config/OptiFEM"

if [ -n "$APPDATA" ]; then
  case "$APPDATA" in
    ""|"/"|"$HOME") echo "REFUSE app data: $APPDATA" ;;
    *) remove_path "$APPDATA/Mod/OptiFEM"
       for stale in "$APPDATA"/Mod/OptiFEM.backup*; do
         [ -e "$stale" ] && remove_path "$stale"
       done
       handle_backups "$APPDATA/OptiFEM/backups" ;;
  esac
fi

if [ -n "$APPDATA" ]; then
  remove_component paraview binary "ParaView" "$REMOVE_PV"
  remove_component tex pdflatex "TeX" "$REMOVE_TEX"
  sweep_vendor_dir paraview "$VENDOR/paraview" "ParaView" "$REMOVE_PV"
  sweep_vendor_dir tex "$VENDOR/tex" "TeX" "$REMOVE_TEX"
fi
for path in "$HOME/.local/share/OptiFEM" "$HOME/.cache/OptiFEM"; do
  remove_path "$path"
done
# G-122 (T-249): the "OptiFEM offload agent" launcher and the opt-in
# autostart entry install.sh wrote; only files carrying OptiFEM's marker.
AGENT_MARKER="X-OptiFEM-Launcher=offload-agent"
for path in "${XDG_DATA_HOME:-$HOME/.local/share}/applications/optifem-offload-agent.desktop" \
            "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/optifem-offload-agent.desktop"; do
  [ -f "$path" ] || continue
  if grep -qxF "$AGENT_MARKER" "$path" 2>/dev/null; then
    remove_path "$path"
  else
    echo "kept $path (not written by OptiFEM)"
  fi
done
find "$HOME" -maxdepth 3 -type d \( -name 'optifem-v1' -o -name 'optifem-v1.1*' \) 2>/dev/null | while read -r bundle; do
  remove_path "$bundle"
done
for path in "$CONFIG_DIR" "$LEGACY_CONFIG"; do
  [ -n "$path" ] && [ -d "$path" ] || continue
  if [ "$DRY" -eq 1 ]; then echo "would remove $path if empty"; else rmdir "$path" 2>/dev/null || true; fi
done
echo "uninstall: done (dry-run=$DRY)"
