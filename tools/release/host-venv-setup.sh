#!/usr/bin/env bash
# OptiFEM installer: replaces only <FreeCAD appdata>/Mod/OptiFEM and creates a
# host-side venv for tooling. The workbench itself always runs in FreeCAD's
# embedded Python and never uses this venv.
set -u
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"

DRY=0
VENV=1
REQUIRE=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --venv) VENV=1 ;;
    --no-venv) VENV=0 ;;
    --require-venv) REQUIRE=1 ;;
    *) echo "ERROR: unknown option: $arg" >&2; exit 2 ;;
  esac
done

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
  for candidate in "$HOME/snap/freecad/common" \
                   "$HOME/snap/freecad/current/.local/share/FreeCAD" \
                   "$HOME/.local/share/FreeCAD" \
                   "$HOME/Library/Application Support/FreeCAD"; do
    [ -d "$candidate" ] && { APPDATA="$candidate"; break; }
  done
fi
if [ -z "$APPDATA" ]; then
  echo "ERROR: FreeCAD app data not found; set APPDATA=/path/to/FreeCAD"; exit 2
fi
case "$APPDATA" in
  ""|"/"|"$HOME") echo "REFUSE dangerous app data path: $APPDATA"; exit 2 ;;
esac
# FreeCAD sometimes returns a trailing slash; normalise so paths never contain
# a double slash (e.g. .../FreeCAD//Mod/OptiFEM).
if [ "$APPDATA" != "/" ]; then
  APPDATA="${APPDATA%/}"
fi

MODSRC="$ROOT/Mod/OptiFEM"
if [ ! -d "$MODSRC" ]; then
  MODSRC="$(cd -- "$ROOT/../.." && pwd)/Mod/OptiFEM"
fi
TARGET="$APPDATA/Mod/OptiFEM"
HOST_DIR="$APPDATA/OptiFEM"
VENV_DIR="$HOST_DIR/venv"
echo "app data: $APPDATA"
echo "target:   $TARGET"

STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$HOST_DIR/backups"

if [ "$DRY" -eq 1 ]; then
  echo "DRY-RUN: would replace only $TARGET from $MODSRC"
  echo "DRY-RUN: would back up an existing $TARGET to $BACKUP_DIR/OptiFEM-<stamp> (outside Mod)"
  for stale in "$APPDATA"/Mod/OptiFEM.backup*; do
    [ -e "$stale" ] && echo "DRY-RUN: would move stale backup $stale to $BACKUP_DIR"
  done
  if [ "$VENV" -eq 1 ]; then
    echo "DRY-RUN: would create $VENV_DIR and install $ROOT/requirements.lock"
  fi
  exit 0
fi

mkdir -p "$APPDATA/Mod"
# FreeCAD loads every directory inside Mod and resolves OptiFEM.backup as the
# package OptiFEM, so a backup left there shadows the new addon. Move any stale
# backup out of Mod before installing.
for stale in "$APPDATA"/Mod/OptiFEM.backup*; do
  [ -e "$stale" ] || continue
  mkdir -p "$BACKUP_DIR"
  dest="$BACKUP_DIR/$(basename "$stale")-$STAMP"
  if mv "$stale" "$dest"; then
    echo "moved stale backup: $stale -> $dest"
  else
    echo "WARN: could not move $stale; removing it" >&2
    rm -rf "$stale"
  fi
done
if [ -e "$TARGET" ]; then
  mkdir -p "$BACKUP_DIR"
  BACKUP="$BACKUP_DIR/OptiFEM-$STAMP"
  if cp -R "$TARGET" "$BACKUP"; then
    echo "backup: $TARGET -> $BACKUP"
  else
    echo "WARN: backup failed; replacing $TARGET anyway" >&2
  fi
  rm -rf "$TARGET"
fi
cp -R "$MODSRC" "$TARGET"
if [ ! -f "$TARGET/package.xml" ]; then
  echo "ERROR: install incomplete (package.xml missing)"; exit 1
fi
ADDOON_COUNT="$(find "$APPDATA/Mod" -mindepth 1 -maxdepth 1 -type d -name 'OptiFEM' | wc -l | tr -d ' ')"
if [ "$ADDOON_COUNT" != "1" ]; then
  echo "ERROR: expected exactly one OptiFEM directory in $APPDATA/Mod, found $ADDOON_COUNT" >&2
  find "$APPDATA/Mod" -mindepth 1 -maxdepth 1 -type d -name 'OptiFEM*' >&2
  exit 1
fi
echo "OK: installed $TARGET (one OptiFEM directory in Mod)"

venv_fail() {
  echo "WARN: host venv setup failed: $1" >&2
  if [ "$REQUIRE" -eq 1 ]; then
    echo "ERROR: --require-venv: command failed: $1" >&2
    exit 3
  fi
  return 0
}

record_versions() {
  python3 - "$HOST_DIR" "$VENV_DIR" "$ROOT/requirements.lock" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

host_dir, venv_dir, lock = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
payload = {"host_python": subprocess.run(
    ["python3", "-c", "import sys;print(sys.version.split()[0])"],
    capture_output=True, text=True).stdout.strip()}
venv_py = venv_dir / "bin" / "python"
payload["venv_python"] = subprocess.run(
    [str(venv_py), "-c", "import sys;print(sys.version.split()[0])"],
    capture_output=True, text=True).stdout.strip() if venv_py.is_file() else None
pins = [line.strip() for line in lock.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#") and "==" in line]
payload["pins"] = pins
installed = {}
for pin in pins:
    name, version = pin.split("==", 1)
    out = subprocess.run([str(venv_py), "-c",
                          "import importlib.metadata as m;print(m.version(%r))" % name],
                         capture_output=True, text=True)
    installed[name] = out.stdout.strip() if out.returncode == 0 else None
payload["installed"] = installed
host_dir.mkdir(parents=True, exist_ok=True)
(host_dir / "host-versions.json").write_text(json.dumps(payload, indent=2) + "\n")
PY
}

host_python_choice() {
  # The venv is host tooling only. numpy==1.26.4 has wheels for 3.11/3.12 and
  # none for 3.13/3.14, so never create the venv on a newer interpreter and
  # never let pip build from source.
  for candidate in python3.12 python3.11 python3; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    version="$("$candidate" -c 'import sys;print("%d.%d" % sys.version_info[:2])' 2>/dev/null)"
    case "$version" in
      3.11|3.12) echo "$candidate $version"; return 0 ;;
    esac
  done
  return 1
}

write_venv_status() {
  # state reason interpreter version -> <appdata>/OptiFEM/venv-status.json
  # Plain shell on purpose: the venv probes may have replaced "python3" on PATH.
  mkdir -p "$HOST_DIR"
  {
    printf '{\n'
    printf '  "state": "%s",\n' "$1"
    printf '  "reason": "%s",\n' "$2"
    printf '  "interpreter": "%s",\n' "$3"
    printf '  "version": "%s"\n' "$4"
    printf '}\n'
  } > "$HOST_DIR/venv-status.json"
}

if [ "$VENV" -eq 1 ]; then
  CHOICE="$(host_python_choice || true)"
  if [ -z "$CHOICE" ]; then
    SYSTEM_PY="$(command -v python3 || echo python3)"
    SYSTEM_VER="$("$SYSTEM_PY" -c 'import sys;print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo unknown)"
    REASON="no pinned wheel for this interpreter (python $SYSTEM_VER; numpy==1.26.4 needs 3.11 or 3.12)"
    echo "WARN: host venv skipped: $REASON" >&2
    echo "WARN: host tools (optifem-host, doctor, tests) fall back to system python3 ($SYSTEM_VER)" >&2
    write_venv_status skipped "$REASON" "$SYSTEM_PY" "$SYSTEM_VER" || true
    if [ "$REQUIRE" -eq 1 ]; then
      echo "ERROR: --require-venv: command failed: no 3.11/3.12 interpreter found" >&2
      exit 3
    fi
  else
    set -- $CHOICE
    PY="$1"
    PYVER="$2"
    mkdir -p "$HOST_DIR"
    rm -rf "$VENV_DIR"
    CREATE="$PY -m venv --system-site-packages $VENV_DIR"
    if "$PY" -m venv --system-site-packages "$VENV_DIR" >/tmp/optifem-venv.log 2>&1; then
      echo "OK: host venv $VENV_DIR ($PY $PYVER, --system-site-packages)"
      if "$VENV_DIR/bin/python" -c "import numpy" >/dev/null 2>&1; then
        echo "OK: numpy already importable from system site packages; skipping pip"
        write_venv_status present "numpy from system site packages" "$PY" "$PYVER" || true
        record_versions || true
      else
        PIP_CMD="$VENV_DIR/bin/python -m pip install --only-binary=:all: --disable-pip-version-check --timeout 15 --retries 0 -r $ROOT/requirements.lock"
        if "$VENV_DIR/bin/python" -m pip install --only-binary=:all: \
               --disable-pip-version-check --timeout 15 --retries 0 \
               -r "$ROOT/requirements.lock" >/tmp/optifem-pip.log 2>&1; then
          echo "OK: installed pinned host dependencies from $ROOT/requirements.lock"
          write_venv_status present "pinned wheels installed" "$PY" "$PYVER" || true
          record_versions || true
        else
          echo "WARN: host venv dependency install failed (no source build attempted)" >&2
          echo "WARN: command: $PIP_CMD" >&2
          echo "WARN: pip output (last 15 lines):" >&2
          tail -n 15 /tmp/optifem-pip.log >&2 || true
          write_venv_status present "pip failed (see warnings)" "$PY" "$PYVER" || true
          if [ "$REQUIRE" -eq 1 ]; then
            echo "ERROR: --require-venv: command failed: $PIP_CMD" >&2
            exit 3
          fi
        fi
      fi
    else
      tail -n 15 /tmp/optifem-venv.log >&2 || true
      venv_fail "$CREATE"
    fi
  fi
fi

echo "Restart FreeCAD to load the OptiFEM workbench."
exit 0
