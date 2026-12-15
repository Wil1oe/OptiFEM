#!/usr/bin/env bash
# Install OptiFEM plus a vendored ParaView/TeX toolchain inside the plugin
# space ($APPDATA/OptiFEM/vendor), which survives addon upgrades.
set -u
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
DRY=0
PARAVIEW_MODE="${OPTIFEM_PARAVIEW:-auto}"
TEX_MODE="${OPTIFEM_TEX:-auto}"
ADOPT="no"
VERIFY_PARAVIEW=0
AGENT_AUTOSTART=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --verify-paraview) VERIFY_PARAVIEW=1; PARAVIEW_MODE="verify" ;;
    --paraview=*) PARAVIEW_MODE="${arg#*=}" ;;
    --tex=*) TEX_MODE="${arg#*=}" ;;
    --adopt-existing=yes) ADOPT=yes ;;
    --adopt-existing=no) ADOPT=no ;;
    --offload-agent-autostart=yes) AGENT_AUTOSTART=yes ;;
    --offload-agent-autostart=no) AGENT_AUTOSTART=no ;;
    *) echo "ERROR: unknown option: $arg" >&2; exit 2 ;;
  esac
done
for mode in "$PARAVIEW_MODE" "$TEX_MODE"; do
  case "$mode" in auto|yes|no|required|verify) ;; *) echo "ERROR: mode must be auto|yes|no|required|verify: $mode" >&2; exit 2 ;; esac
done
[ "$PARAVIEW_MODE" = "verify" ] && VERIFY_PARAVIEW=1

OS="$(uname -s 2>/dev/null || echo unknown)"
ARCH="$(uname -m 2>/dev/null || echo unknown)"
LINUX_X64=0
[ "$OS" = "Linux" ] && case "$ARCH" in x86_64|amd64) LINUX_X64=1 ;; esac
PARAVIEW_VERSION="5.13.3"
PARAVIEW_URL="${OPTIFEM_PARAVIEW_URL:-https://www.paraview.org/files/v5.13/ParaView-5.13.3-osmesa-MPI-Linux-Python3.10-x86_64.tar.gz}"
TINYTEX_URL="${OPTIFEM_TINYTEX_URL:-https://yihui.org/tinytex/install-bin-unix.sh}"
TINYTEX_BUNDLE_URL="${OPTIFEM_TINYTEX_BUNDLE_URL:-https://github.com/rstudio/tinytex-releases/releases/download/daily/TinyTeX-1.tar.gz}"
TMP_DIR=""
# Official ParaView 5.13.3 OSMesa Linux x86_64 tarball, Content-Length
# 592767776, SHA-256 computed from the official HTTPS artifact on 2026-11-04
# (no .sha256 sidecar is published; see reports/T-174.json for provenance).
PARAVIEW_SHA256_DEFAULT="7c63b9aa349950358b8fd323b1dc0b8c7e6ad9439362dbbdd9a38180c92b4d77"
SNAP_WARNED=0
PROBE_TIMEOUT="${OPTIFEM_PROBE_TIMEOUT:-30}"
PV_SOURCE_ARGS=()

cleanup() { [ -n "$TMP_DIR" ] && rm -rf "$TMP_DIR"; }
trap cleanup EXIT

# G-122 (T-249): the FreeCAD snap cannot run ssh, so SSH offload needs the
# offload agent (run_study.py --offload-agent, system python3) running
# outside the snap. install.sh puts a desktop launcher "OptiFEM offload
# agent" in the applications menu (Terminal=true: the agent runs in a
# terminal window, Ctrl-C stops it). No systemd unit; starting it at login
# is opt-in only: --offload-agent-autostart=yes writes an autostart entry,
# =no removes OptiFEM's entry, and without the flag nothing is autostarted.
AGENT_DESKTOP_NAME="optifem-offload-agent.desktop"
AGENT_MARKER="X-OptiFEM-Launcher=offload-agent"
agent_launcher_path() { printf '%s/applications/%s\n' "${XDG_DATA_HOME:-$HOME/.local/share}" "$AGENT_DESKTOP_NAME"; }
agent_autostart_path() { printf '%s/autostart/%s\n' "${XDG_CONFIG_HOME:-$HOME/.config}" "$AGENT_DESKTOP_NAME"; }
desktop_exec_arg() {
  case "$1" in
    *[[:space:]\"\'\\\$\`]*) printf '"%s"' "$(printf '%s' "$1" | sed -e 's/[\\"`$]/\\&/g')" ;;
    *) printf '%s' "$1" ;;
  esac
}
write_agent_desktop() {
  local path="$1" script="$2" at_login="$3"
  mkdir -p "$(dirname "$path")" || return 1
  {
    echo "[Desktop Entry]"
    echo "Type=Application"
    echo "Version=1.0"
    echo "Name=OptiFEM offload agent"
    echo "GenericName=OptiFEM offload agent"
    echo "Comment=Runs ssh for the FreeCAD Run tab's Offload to SSH host (keep the window open; Ctrl-C stops it)"
    echo "Exec=python3 $(desktop_exec_arg "$script") --offload-agent"
    echo "Terminal=true"
    echo "Icon=utilities-terminal"
    echo "Categories=Development;"
    echo "StartupNotify=false"
    [ "$at_login" = yes ] && echo "X-GNOME-Autostart-enabled=true"
    echo "$AGENT_MARKER"
  } > "$path.tmp" && mv "$path.tmp" "$path"
}
install_agent_launcher() {
  local script="$TARGET/cli/run_study.py" launcher autostart
  launcher="$(agent_launcher_path)"
  if [ ! -f "$script" ]; then
    echo "offload agent launcher: skipped ($script missing)"
    return 0
  fi
  if write_agent_desktop "$launcher" "$script" no; then
    echo "offload agent launcher: $launcher (Exec=python3 $script --offload-agent, Terminal=true)"
  else
    echo "offload agent launcher: could not write $launcher; start the agent with: python3 $script --offload-agent"
  fi
  autostart="$(agent_autostart_path)"
  case "$AGENT_AUTOSTART" in
    yes)
      if write_agent_desktop "$autostart" "$script" yes; then
        echo "offload agent autostart: on ($autostart; remove it or reinstall with --offload-agent-autostart=no)"
      else
        echo "offload agent autostart: could not write $autostart"
      fi ;;
    no)
      if [ -f "$autostart" ] && grep -qxF "$AGENT_MARKER" "$autostart" 2>/dev/null; then
        rm -f "$autostart" && echo "offload agent autostart: off (removed $autostart)"
      else
        echo "offload agent autostart: off"
      fi ;;
    *)
      if [ -f "$autostart" ] && grep -qxF "$AGENT_MARKER" "$autostart" 2>/dev/null; then
        echo "offload agent autostart: kept existing $autostart (pass --offload-agent-autostart=no to remove)"
      else
        echo "offload agent autostart: off (opt in with --offload-agent-autostart=yes)"
      fi ;;
  esac
  return 0
}
is_tty() { [ -t 0 ]; }

multiarch_triplet() {
  local value="" path=""
  if command -v gcc >/dev/null 2>&1; then
    value="$(gcc -print-multiarch 2>/dev/null || true)"
  fi
  if [ -z "$value" ] && command -v dpkg-architecture >/dev/null 2>&1; then
    value="$(dpkg-architecture -qDEB_HOST_MULTIARCH 2>/dev/null || true)"
  fi
  if [ -z "$value" ]; then
    for path in /usr/lib/*-linux-gnu* /lib/*-linux-gnu*; do
      [ -d "$path" ] || continue
      value="${path##*/}"
      break
    done
  fi
  [ -n "$value" ] && printf '%s\n' "$value"
  return 0
}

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

find_freecad_cli() {
  local candidate
  for candidate in freecad.cmd freecadcmd FreeCADCmd; do
    if command -v "$candidate" >/dev/null 2>&1; then
      command -v "$candidate"; return 0
    fi
  done
  return 1
}

snap_validate() {
  local binary="$1" cli output resolved
  resolved="$(cd "$(dirname "$binary")" 2>/dev/null && pwd)/$(basename "$binary")"
  [ -n "$resolved" ] && binary="$resolved"
  cli="$(find_freecad_cli || true)"
  if [ -z "$cli" ]; then
    if [ "$SNAP_WARNED" -eq 0 ]; then
      echo "warning: freecad.cmd not found; using host path checks (snap visibility is unknown)" >&2
      SNAP_WARNED=1
    fi
    [ -x "$binary" ] && { printf '%s\n' "$binary"; return 0; }
    return 1
  fi
  output="$(OPTIFEM_CHECK_BIN="$binary" "$cli" -c 'import os; p = os.environ.get("OPTIFEM_CHECK_BIN", ""); print(p if p and os.path.isfile(p) and os.access(p, os.X_OK) else "")' 2>/dev/null | tail -1)"
  [ "$output" = "$binary" ]
}

snap_blocked_message() {
  echo "$1 is not visible to the FreeCAD snap; continuing with snap-visible candidates." >&2
}
config_file() { printf '%s/%s.json\n' "$CONFIG_DIR" "$1"; }
legacy_file() { printf '%s/%s.json\n' "$LEGACY_CONFIG" "$1"; }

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
  local kind="$1" field="$2" value
  value="$(json_field_file "$(config_file "$kind")" "$field" || true)"
  if [ -z "$value" ]; then
    value="$(json_field_file "$(legacy_file "$kind")" "$field" || true)"
  fi
  [ -n "$value" ] && printf '%s\n' "$value"
}

write_json() {
  local kind="$1" field="$2" value="$3" version="$4" by="$5"
  mkdir -p "$CONFIG_DIR" || return 1
  python3 - "$(config_file "$kind")" "$field" "$value" "$version" "$by" <<'PY' 2>/dev/null
import json, sys
path, field, value, version, by = sys.argv[1:6]
data = {field: value, "version": version, "installed_by": by}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")
PY
}

write_discovered() {
  local kind="$1" field="$2" value="$3" file
  file="$CONFIG_DIR/discovered.json"
  mkdir -p "$CONFIG_DIR" || return 1
  python3 - "$file" "$kind" "$field" "$value" <<'PY' 2>/dev/null
import json, sys
path, kind, field, value = sys.argv[1:5]
try:
    data = json.load(open(path, encoding="utf-8"))
except Exception:
    data = {}
entry = data.get(kind) or {}
entry[field] = value
data[kind] = entry
with open(path, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
}

under_vendor() {
  case "$(cd "$(dirname "$1")" 2>/dev/null && pwd)/$(basename "$1")" in
    "$VENDOR"/*) return 0 ;;
  esac
  return 1
}

find_paraview() {
  local path configured candidates=()
  configured="$(json_field paraview binary || true)"
  [ -n "$configured" ] && candidates+=("$configured")
  for path in "$VENDOR"/paraview/ParaView-*/bin/pvbatch "$VENDOR"/paraview/ParaView-*/bin/pvpython; do
    [ -e "$path" ] && candidates+=("$path")
  done
  [ -n "${PARAVIEW_BIN:-}" ] && candidates+=("${PARAVIEW_BIN}")
  for path in pvbatch pvpython; do
    path="$(command -v "$path" 2>/dev/null || true)"
    [ -n "$path" ] && candidates+=("$path")
  done
  for path in "${candidates[@]}"; do
    [ -n "$path" ] || continue
    if snap_validate "$path"; then
      printf '%s\n' "$path"; return 0
    fi
    snap_blocked_message "$path"
  done
  return 1
}

find_pdflatex() {
  local path configured candidates=()
  configured="$(json_field tex pdflatex || true)"
  [ -n "$configured" ] && candidates+=("$configured")
  for path in "$VENDOR"/tex/bin/*/pdflatex; do
    [ -e "$path" ] && candidates+=("$path")
  done
  path="$(command -v pdflatex 2>/dev/null || true)"
  [ -n "$path" ] && candidates+=("$path")
  for path in "${candidates[@]}"; do
    [ -n "$path" ] || continue
    [ -x "$path" ] && { printf '%s\n' "$path"; return 0; }
  done
  return 1
}

pv_lib_dir() { printf '%s/lib\n' "$1"; }

repair_pv_links() {
  local lib="$1" link
  [ -d "$lib" ] || return 0
  for link in "$lib"/*; do
    [ -L "$link" ] || continue
    if [ ! -e "$link" ]; then
      echo "removing broken library link: $link" >&2
      rm -f "$link"
    fi
  done
}

freecad_snap_root() {
  local cli value
  if [ -n "${SNAP:-}" ]; then printf '%s\n' "$SNAP"; return 0; fi
  cli="$(find_freecad_cli || true)"
  [ -n "$cli" ] || return 1
  value="$("$cli" -c 'import os; print(os.environ.get("SNAP", ""))' 2>/dev/null | grep '^/' | tail -1)"
  [ -n "$value" ] && printf '%s\n' "$value"
}

freecad_snap_lib_dirs() {
  local root="${FC_SNAP_ROOT:-${SNAP:-}}" dir
  [ -n "$root" ] || return 0
  for dir in "$root"/usr/lib/*-linux-gnu* "$root"/usr/lib \
             "$root"/lib/*-linux-gnu*; do
    [ -d "$dir" ] && printf '%s\n' "$dir"
  done
  return 0
}

host_lib_dirs() {
  local triplet base
  triplet="$(multiarch_triplet || true)"
  for base in ${OPTIFEM_LIB_DIRS:-/usr/lib /lib /usr/lib64 /lib64}; do
    if [ -n "$triplet" ] && [ -d "$base/$triplet" ]; then
      printf '%s\n' "$base/$triplet"
    fi
    [ -d "$base" ] && printf '%s\n' "$base"
  done
  return 0
}

snap_kf6_lib_dirs() {
  local dir
  for dir in /snap/*/kf6/usr/lib/*-linux-gnu*; do
    [ -d "$dir" ] && printf '%s\n' "$dir"
  done
  return 0
}

other_snap_lib_dirs() {
  local dir root="${FC_SNAP_ROOT:-${SNAP:-}}"
  for dir in ${OPTIFEM_OTHER_SNAP_DIRS:-} /snap/*/current/usr/lib/*-linux-gnu*; do
    [ -d "$dir" ] || continue
    case "$root" in
      "") printf '%s\n' "$dir" ;;
      *) case "$dir" in "$root"/*) ;; *) printf '%s\n' "$dir" ;; esac ;;
    esac
  done
  return 0
}

find_soname() {
  local soname="$1" dir file real
  while IFS= read -r dir; do
    for file in "$dir/$soname" "$dir/$soname".*; do
      [ -e "$file" ] || continue
      real="$(readlink -f "$file" 2>/dev/null || true)"
      [ -n "$real" ] && [ -f "$real" ] && { printf '%s\n' "$real"; return 0; }
    done
  done
  return 1
}

copy_real_lib() {
  local source="$1" soname="$2" lib="$3" real base
  real="$(readlink -f "$source" 2>/dev/null || true)"
  [ -n "$real" ] && [ -f "$real" ] || return 1
  base="$(basename "$real")"
  cp -f "$real" "$lib/$base" || return 1
  [ "$base" != "$soname" ] && ln -sfn "$base" "$lib/$soname"
  return 0
}

soname_package() {
  case "$1" in
    libgomp.so.1) echo libgomp1 ;;
    libglapi.so.0) echo libglapi-mesa ;;
    libOSMesa.so.8) echo libosmesa6 ;;
    libGLU.so.1) echo libglu1-mesa ;;
    libGL.so.1) echo libgl1 ;;
    libX11.so.6) echo libx11-6 ;;
    libxext.so.6) echo libxext6 ;;
    libxrender.so.1) echo libxrender1 ;;
    libxt.so.6) echo libxt6 ;;
    libxfixes.so.3) echo libxfixes3 ;;
    libxft.so.2) echo libxft2 ;;
    libfontconfig.so.1) echo libfontconfig1 ;;
    libfreetype.so.6) echo libfreetype6 ;;
    *) return 1 ;;
  esac
}

download_soname() {
  local soname="$1" lib="$2" pkg tmp root file extracted
  pkg="$(soname_package "$soname" || true)"
  if [ -z "$pkg" ]; then
    echo "unknown shared library: $soname (no package mapping)" >&2
    return 1
  fi
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/optifem-lib.XXXXXX")" || return 1
  root="$tmp/root"; mkdir -p "$root"
  if command -v apt-get >/dev/null 2>&1 && command -v dpkg-deb >/dev/null 2>&1; then
    (cd "$tmp" && apt-get download "$pkg") >/dev/null 2>&1 || true
    extracted="$(find "$tmp" -maxdepth 1 -name '*.deb' | head -1)"
    [ -n "$extracted" ] && dpkg-deb -x "$extracted" "$root" >/dev/null 2>&1
  elif command -v dnf >/dev/null 2>&1 && command -v rpm2cpio >/dev/null 2>&1; then
    dnf download --destdir "$tmp" "$pkg" >/dev/null 2>&1 || true
    extracted="$(find "$tmp" -maxdepth 1 -name '*.rpm' | head -1)"
    [ -n "$extracted" ] && (cd "$root" && rpm2cpio "$extracted" | cpio -idm) >/dev/null 2>&1
  elif command -v pacman >/dev/null 2>&1; then
    pacman -Sw --noconfirm --cachedir "$tmp" "$pkg" >/dev/null 2>&1 || true
    extracted="$(find "$tmp" -maxdepth 1 -name '*.pkg.tar*' | head -1)"
    [ -n "$extracted" ] && tar -xf "$extracted" -C "$root" >/dev/null 2>&1
  else
    echo "no package downloader available for $soname ($pkg)" >&2
    rm -rf "$tmp"; return 1
  fi
  file="$(find "$root" -name "$soname" -o -name "$soname.*" | head -1)"
  if [ -n "$file" ] && copy_real_lib "$file" "$soname" "$lib"; then
    echo "$soname <- package $pkg"
    rm -rf "$tmp"
    return 0
  fi
  echo "missing shared library: $soname (package $pkg did not provide it)" >&2
  rm -rf "$tmp"
  return 1
}

record_lib() {
  [ -n "${RESOLVED_TABLE:-}" ] || return 0
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" >> "$RESOLVED_TABLE"
}

resolve_soname() {
  local soname="$1" lib="$2" envname="$3" source
  source="$(freecad_snap_lib_dirs | find_soname "$soname" || true)"
  if [ -n "$source" ]; then
    copy_real_lib "$source" "$soname" "$lib" || return 1
    record_lib "$soname" "$source" "stable" "$envname"
    echo "$soname <- FreeCAD snap: $source"
    return 0
  fi
  if download_soname "$soname" "$lib"; then
    record_lib "$soname" "package extract" "stable" "$envname"
    return 0
  fi
  source="$(host_lib_dirs | find_soname "$soname" || true)"
  if [ -n "$source" ]; then
    copy_real_lib "$source" "$soname" "$lib" || return 1
    record_lib "$soname" "$source" "stable" "$envname"
    echo "$soname <- host: $source"
    return 0
  fi
  source="$(other_snap_lib_dirs | find_soname "$soname" || true)"
  if [ -n "$source" ]; then
    echo "WARNING: $soname resolved from another snap ($source); marked unstable" >&2
    copy_real_lib "$source" "$soname" "$lib" || return 1
    record_lib "$soname" "$source" "unstable" "$envname"
    return 0
  fi
  return 1
}

print_resolved_table() {
  [ -n "${RESOLVED_TABLE:-}" ] && [ -s "$RESOLVED_TABLE" ] || return 0
  echo "resolved libraries (soname | source | stability | env):"
  awk -F'\t' '{printf "  %-26s | %-48s | %-8s | %s\n", $1, $2, $3, $4}' "$RESOLVED_TABLE"
}

pv_error_soname() {
  sed -n 's/.*error while loading shared libraries: \([^:]*\):.*/\1/p' | head -1
}

host_pv_output() {
  local binary="$1" lib="$2" name
  (
    for name in PYTHONPATH PYTHONHOME LD_LIBRARY_PATH QML2_IMPORT_PATH QT_PLUGIN_PATH; do
      unset "$name"
    done
    for name in $(env | sed -n 's/^\(SNAP[^=]*\)=.*/\1/p'); do unset "$name"; done
    export LD_LIBRARY_PATH="$lib" QT_QPA_PLATFORM=offscreen LIBGL_ALWAYS_SOFTWARE=1
    "$binary" --version 2>&1
  )
}

snap_pv_output() {
  local cli="$1" binary="$2" lib="$3"
  OPTIFEM_CHECK_BIN="$binary" OPTIFEM_LIB="$lib" "$cli" -c 'import os, subprocess
env = {"HOME": os.environ.get("HOME", ""), "PATH": os.environ.get("PATH", "")}
env["LD_LIBRARY_PATH"] = os.environ["OPTIFEM_LIB"]
env["QT_QPA_PLATFORM"] = "offscreen"
env["LIBGL_ALWAYS_SOFTWARE"] = "1"
r = subprocess.run([os.environ["OPTIFEM_CHECK_BIN"], "--version"], capture_output=True, text=True, env=env)
print("RC=" + str(r.returncode)); print(r.stdout); print(r.stderr)' 2>&1
}

resolve_env_libs() {
  local envname="$1" lib="$2" runner="$3" i soname out
  for i in $(seq 1 25); do
    out="$($runner)"
    soname="$(printf '%s\n' "$out" | pv_error_soname)"
    if [ -z "$soname" ]; then
      echo "deps $envname: $(printf '%s\n' "$out" | tail -1)"
      return 0
    fi
    echo "deps $envname: missing $soname"
    if ! resolve_soname "$soname" "$lib" "$envname"; then
      echo "unresolved shared libraries ($envname): $soname" >&2
      echo "suggested packages: $(soname_package "$soname" || echo unknown)" >&2
      return 1
    fi
  done
  echo "dependency resolution exceeded 25 steps ($envname)" >&2
  return 1
}

snap_pv_ok() {
  local cli="$1" binary="$2" lib="$3" probe="$HOST_DIR/pv_probe.py"
  local out="$HOST_DIR/pv_snap_out.txt" err="$HOST_DIR/pv_snap_err.txt" rc
  cat > "$probe" <<'PY'
import os
keys = [k for k in ("PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH",
                    "QT_QPA_PLATFORM", "QML2_IMPORT_PATH", "QT_PLUGIN_PATH")
        if k in os.environ]
keys += sorted(k for k in os.environ if k.startswith("SNAP"))
print("PV_ENV_KEYS=" + ",".join(keys))
print("PV_OK")
PY
  [ -s "$probe" ] || return 1
  : > "$out" 2>/dev/null || true
  : > "$err" 2>/dev/null || true
  OPTIFEM_CHECK_BIN="$binary" OPTIFEM_PROBE="$probe" OPTIFEM_LIB="$lib" \
  OPTIFEM_OUT="$out" OPTIFEM_ERR="$err" OPTIFEM_TIMEOUT="$PROBE_TIMEOUT" \
    "$cli" -c 'import os, signal, subprocess, time
env = {"HOME": os.environ.get("HOME", ""), "PATH": os.environ.get("PATH", "")}
env["LD_LIBRARY_PATH"] = os.environ["OPTIFEM_LIB"]
env["QT_QPA_PLATFORM"] = "offscreen"
env["LIBGL_ALWAYS_SOFTWARE"] = "1"
out_path = os.environ["OPTIFEM_OUT"]; err_path = os.environ["OPTIFEM_ERR"]
start = time.monotonic()
with open(out_path, "w") as out_handle, open(err_path, "w") as err_handle:
    p = subprocess.Popen([os.environ["OPTIFEM_CHECK_BIN"], "--force-offscreen-rendering", os.environ["OPTIFEM_PROBE"]], env=env, start_new_session=True, stdout=out_handle, stderr=err_handle)
    code = None
    while time.monotonic() - start < float(os.environ["OPTIFEM_TIMEOUT"]):
        code = p.poll()
        if code is not None: break
        time.sleep(0.05)
    timed_out = code is None
    if timed_out:
        child_pgid = parent_pgid = None
        try:
            child_pgid = os.getpgid(p.pid); parent_pgid = os.getpgid(0)
        except Exception: pass
        try:
            if child_pgid is not None and parent_pgid is not None and child_pgid != parent_pgid:
                os.killpg(child_pgid, signal.SIGKILL)
            else:
                p.kill()
        except Exception: pass
        try: p.wait(timeout=5)
        except Exception: pass
out = open(out_path, errors="replace").read()
seen = "PV_OK" in out
print("snap pvbatch: PV_OK=%d exit=%s wall=%.2fs" % (1 if seen else 0, "timeout" if timed_out else str(code), time.monotonic() - start))
if seen and timed_out:
    print("PV_OK seen, child hung on exit")
print(out, end="")
raise SystemExit(0 if seen else 1)' 2>&1
  rc=$?
  if [ "$rc" -ne 0 ] && [ -s "$err" ]; then
    echo "snap pvbatch stderr (last 40 lines):" >&2
    tail -40 "$err" >&2
  fi
  rm -f "$probe" "$out" "$err"
  return $rc
}

pv_tool() {
  local tool="$TARGET/core/pv_vendor.py"
  [ -f "$tool" ] || tool="$MODSRC/core/pv_vendor.py"
  python3 "$tool" "$@"
}

pv_collect_sources() {
  local dir
  PV_SOURCE_ARGS=()
  while IFS= read -r dir; do
    [ -n "$dir" ] && [ -d "$dir" ] && PV_SOURCE_ARGS+=(--source-dir "$dir")
  done < <({ host_lib_dirs; snap_kf6_lib_dirs; freecad_snap_lib_dirs; other_snap_lib_dirs; } | awk '!seen[$0]++')
}

pv_merge_libs() {
  local round="$1" all="$2"
  python3 - "$round" "$all" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    data = {}
with open(sys.argv[2], "a", encoding="utf-8") as handle:
    for item in data.get("copied") or []:
        handle.write(json.dumps(item, sort_keys=True) + "\n")
PY
}

pv_libs_json() {
  local lines="$1" out="$2"
  python3 - "$lines" "$out" <<'PY'
import json, sys
rows, seen = [], set()
try:
    handle = open(sys.argv[1], encoding="utf-8")
except OSError:
    handle = []
for line in handle:
    line = line.strip()
    if not line:
        continue
    item = json.loads(line)
    key = item.get("soname") or item.get("target")
    if key in seen:
        continue
    seen.add(key)
    rows.append(item)
json.dump({"libraries": rows, "copied": rows},
          open(sys.argv[2], "w", encoding="utf-8"), indent=2)
PY
}

host_selftest() {
  local binary="$1" lib="$2" script="$3" out err rc
  out="$(mktemp)"; err="$(mktemp)"
  (
    for name in PYTHONPATH PYTHONHOME LD_LIBRARY_PATH QML2_IMPORT_PATH QT_PLUGIN_PATH DISPLAY; do
      unset "$name"
    done
    export LD_LIBRARY_PATH="$lib" QT_QPA_PLATFORM=offscreen LIBGL_ALWAYS_SOFTWARE=1
    "$binary" --force-offscreen-rendering "$script" --selftest
  ) >"$out" 2>"$err"
  rc=$?
  cat "$out" >> "$PV_SELFTEST_LOG"
  cat "$err" >> "$PV_SELFTEST_LOG"
  cp "$err" "$HOST_DIR/pv_selftest.err" 2>/dev/null || true
  if [ "$rc" -eq 0 ] && grep -q "SELFTEST_OK" "$out"; then
    rm -f "$out" "$err"; return 0
  fi
  rm -f "$out" "$err"; return 1
}

snap_selftest() {
  local cli="$1" binary="$2" lib="$3" script="$4"
  local probe="$HOST_DIR/pv_selftest.py"
  local out="$HOST_DIR/pv_selftest.out" err="$HOST_DIR/pv_selftest.err"
  local result="$HOST_DIR/pv_selftest.json"
  local rc attempt=0
  cp -f "$MODSRC/resources/pv_selftest.py" "$probe" || return 3
  : > "$out" 2>/dev/null || true
  : > "$err" 2>/dev/null || true
  rm -f "$result"
  while [ "$attempt" -lt 2 ]; do
    attempt=$((attempt + 1))
    if [ "$attempt" -eq 1 ]; then
      OPTIFEM_PROBE="$probe" OPTIFEM_CHECK_BIN="$binary" OPTIFEM_LIB="$lib" \
      OPTIFEM_SCRIPT="$script" OPTIFEM_OUT="$out" OPTIFEM_ERR="$err" \
      OPTIFEM_RESULT="$result" OPTIFEM_TIMEOUT="${OPTIFEM_SELFTEST_TIMEOUT:-180}" \
        "$cli" -c 'import os, runpy; runpy.run_path(os.environ["OPTIFEM_PROBE"])' \
        >> "$PV_SELFTEST_LOG" 2>&1
    else
      OPTIFEM_PROBE="$probe" OPTIFEM_CHECK_BIN="$binary" OPTIFEM_LIB="$lib" \
      OPTIFEM_SCRIPT="$script" OPTIFEM_OUT="$out" OPTIFEM_ERR="$err" \
      OPTIFEM_RESULT="$result" OPTIFEM_TIMEOUT="${OPTIFEM_SELFTEST_TIMEOUT:-180}" \
        env -u PYTHONPATH LC_ALL=C \
        "$cli" -c 'import os, runpy; runpy.run_path(os.environ["OPTIFEM_PROBE"])' \
        >> "$PV_SELFTEST_LOG" 2>&1
    fi
    rc=$?
    [ -f "$result" ] && break
    echo "harness attempt $attempt exited rc=$rc without a selftest result" >> "$PV_SELFTEST_LOG"
  done
  if [ ! -f "$result" ]; then
    python3 - "$result" "$rc" "$cli" "$probe" "$binary" "$script" <<'PY' 2>/dev/null
import json, sys, time
path, rc, cli, probe, binary, script = sys.argv[1:7]
json.dump({
    "ok": False,
    "harness_crash": True,
    "rc": int(rc) if str(rc).lstrip("-").isdigit() else None,
    "reason": "FreeCAD exited before the selftest probe produced a result",
    "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "installer_command": " ".join([cli, "-c",
        "import os, runpy; runpy.run_path(os.environ['OPTIFEM_PROBE'])" ]),
    "manual_command": " ".join([binary, "--force-offscreen-rendering", script,
                                "--selftest"]),
}, open(path, "w", encoding="utf-8"), indent=2)
PY
    PV_SELFTEST_OK=0
    PV_SELFTEST_REASON="harness crashed before the selftest probe ran"
    PV_HARNESS_CRASH=1
    echo "harness crashed before the selftest probe ran (freecad.cmd rc=$rc)"
    echo "installer command: $cli -c 'import os, runpy; runpy.run_path(os.environ["OPTIFEM_PROBE"])'"
    echo "manual command: $binary --force-offscreen-rendering $script --selftest"
    return 3
  fi
  PV_SELFTEST_OK="$(python3 - "$result" <<'PY' 2>/dev/null
import json, sys
try:
    print(1 if json.load(open(sys.argv[1])).get("ok") else 0)
except Exception:
    print(0)
PY
)"
  PV_SELFTEST_REASON="$(python3 - "$result" <<'PY' 2>/dev/null
import json, sys
try:
    print(json.load(open(sys.argv[1])).get("reason") or "")
except Exception:
    print("")
PY
)"
  PV_HARNESS_CRASH=0
  python3 - "$result" <<'PY' 2>/dev/null
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    data = {}
print("RC=%s" % ("timeout" if data.get("timed_out") else data.get("rc")))
print("STDOUT_TAIL:")
print(data.get("stdout_tail") or "")
print("STDERR_TAIL:")
print(data.get("stderr_tail") or "")
PY
  if [ "$PV_SELFTEST_OK" -eq 1 ]; then
    return 0
  fi
  return 1
}

pv_prepare_libs() {
  local binary="$1" lib="$2" cli="$3" script="$4"
  local round=0 soname round_json="$HOST_DIR/pv_closure_round.json"
  PV_LIBS_JSONL="$HOST_DIR/pv_libs.jsonl"
  : > "$PV_LIBS_JSONL"
  : > "$PV_SELFTEST_LOG"
  pv_collect_sources
  PV_SELFTEST_OK=0
  PV_HARNESS_CRASH=0
  PV_SELFTEST_REASON=""
  # One copy pass. Later rounds are error-driven; this removes the duplicate
  # COPIED block the operator saw (T-191).
  pv_tool closure --binary "$binary" --lib "$lib" \
    "${PV_SOURCE_ARGS[@]}" --json-out "$round_json" 2>&1 | tee -a "$PV_SELFTEST_LOG"
  pv_merge_libs "$round_json" "$PV_LIBS_JSONL"
  if [ -n "$cli" ]; then
    while [ "$round" -lt 10 ]; do
      round=$((round + 1))
      snap_selftest "$cli" "$binary" "$lib" "$script"
      local snap_rc=$?
      if [ "$snap_rc" -eq 0 ]; then
        PV_SELFTEST_OK=1
        break
      fi
      if [ "$snap_rc" -eq 3 ]; then
        PV_HARNESS_CRASH=1
        break
      fi
      soname=""
      [ -f "$HOST_DIR/pv_selftest.err" ] && soname="$(pv_error_soname < "$HOST_DIR/pv_selftest.err")"
      if [ -n "$soname" ] && pv_tool copy --soname "$soname" --lib "$lib" \
           "${PV_SOURCE_ARGS[@]}" >> "$PV_SELFTEST_LOG" 2>&1; then
        continue
      fi
      break
    done
  fi
  PV_ROUNDS="$round"
  if [ "$PV_SELFTEST_OK" -eq 1 ]; then
    PV_SELFTEST_REASON=""
  fi
}

pv_write_config() {
  local binary="$1" version="$2" in_ok="$3" reason="$4" rounds="$5" self="$6"
  pv_libs_json "$PV_LIBS_JSONL" "$HOST_DIR/pv_libs.json"
  pv_tool record --path "$(config_file paraview)" --binary "$binary" \
    --version "${version:-unknown}" --self-contained "$self" \
    --in-snap-ok "$in_ok" --in-snap-reason "$reason" --rounds "$rounds" \
    --in-snap-json "$HOST_DIR/pv_selftest.json" \
    --verified-at "$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)" \
    --libraries-file "$HOST_DIR/pv_libs.json" \
    --env-json '["HOME","PATH","LD_LIBRARY_PATH","QT_QPA_PLATFORM","LIBGL_ALWAYS_SOFTWARE"]'
}

verify_paraview_binary() {
  local binary="$1" dir="$2" lib cli version="" self=0 in_ok=skip in_reason=""
  local result=0
  lib="$(pv_lib_dir "$dir")"
  mkdir -p "$lib" || return 1
  repair_pv_links "$lib"
  PV_SELFTEST_LOG="$HOST_DIR/pv_selftest.log"
  FC_SNAP_ROOT="$(freecad_snap_root || true)"
  cli="$(find_freecad_cli || true)"
  local script="$TARGET/resources/paraview_render.py"
  [ -f "$script" ] || script="$MODSRC/resources/paraview_render.py"
  pv_prepare_libs "$binary" "$lib" "$cli" "$script"
  if [ -z "$cli" ]; then
    self=0; in_ok=skip
    in_reason="no freecad.cmd; cannot verify inside the snap"
    echo "$in_reason"
  elif [ "$PV_SELFTEST_OK" -eq 1 ]; then
    self=1; in_ok=1
    echo "in_snap_selftest ok"
  else
    self=0; in_ok=0; result=2
    in_reason="$PV_SELFTEST_REASON"
    echo "in_snap_selftest failed: $in_reason"
    echo "ParaView is not self-contained; the Run tab will report that reason and still build HTML."
    if [ -f "$HOST_DIR/pv_selftest.err" ]; then
      echo "in-snap selftest stderr (last 20 lines):"
      tail -20 "$HOST_DIR/pv_selftest.err"
    fi
  fi
  version="$("$binary" --version 2>/dev/null | head -1 || true)"
  pv_write_config "$binary" "$version" "$in_ok" "$in_reason" "$PV_ROUNDS" "$self"
  print_resolved_table
  echo "ParaView self-contained: $self ($PV_ROUNDS closure round(s), $(wc -l < "$PV_LIBS_JSONL") copied library record(s))"
  return $result
}

pvbatch_ok() {
  local binary="$1" lib="$2" probe_dir script rc=1
  probe_dir="$(mktemp -d "${TMPDIR:-/tmp}/optifem-pvprobe.XXXXXX")" || {
    echo "probe temp dir failed: ${TMPDIR:-/tmp}: $?" >&2
    return 1
  }
  script="$probe_dir/pv_probe.py"
  cat > "$script" <<'PY'
import os
keys = [k for k in ("PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH",
                    "QT_QPA_PLATFORM", "QML2_IMPORT_PATH", "QT_PLUGIN_PATH")
        if k in os.environ]
keys += sorted(k for k in os.environ if k.startswith("SNAP"))
print("PV_ENV_KEYS=" + ",".join(keys))
print("PV_OK")
PY
  if [ ! -s "$script" ]; then
    echo "probe write failed: $script is empty" >&2
    rm -rf "$probe_dir"
    return 1
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$binary" "$script" "$lib" "$probe_dir" "$PROBE_TIMEOUT" <<'PY'
import os, signal, subprocess, sys, time
binary, script, lib, probe_dir, timeout = sys.argv[1:6]
timeout = float(timeout)
env = {"HOME": os.environ.get("HOME", ""), "PATH": os.environ.get("PATH", "")}
env["LD_LIBRARY_PATH"] = lib
env["QT_QPA_PLATFORM"] = "offscreen"
env["LIBGL_ALWAYS_SOFTWARE"] = "1"
out_path = os.path.join(probe_dir, "stdout")
err_path = os.path.join(probe_dir, "stderr")
start = time.monotonic()
with open(out_path, "w", encoding="utf-8") as out_handle, \
     open(err_path, "w", encoding="utf-8") as err_handle:
    process = subprocess.Popen([binary, "--force-offscreen-rendering", script],
                               env=env, start_new_session=True,
                               stdout=out_handle, stderr=err_handle)
    code = None
    while time.monotonic() - start < timeout:
        code = process.poll()
        if code is not None:
            break
        time.sleep(0.05)
    timed_out = code is None
    if timed_out:
        child_pgid = parent_pgid = None
        try:
            child_pgid = os.getpgid(process.pid)
            parent_pgid = os.getpgid(0)
        except Exception:
            pass
        try:
            if child_pgid is not None and parent_pgid is not None \
                    and child_pgid != parent_pgid:
                os.killpg(child_pgid, signal.SIGKILL)
            else:
                process.kill()
        except Exception:
            pass
        try:
            process.wait(timeout=5)
        except Exception:
            pass
out = open(out_path, encoding="utf-8", errors="replace").read()
seen = "PV_OK" in out
wall = time.monotonic() - start
print("pvbatch: PV_OK=%d exit=%s wall=%.2fs" % (
    1 if seen else 0, "timeout" if timed_out else str(code), wall))
if seen and timed_out:
    print("PV_OK seen, child hung on exit")
print(out, end="")
sys.exit(0 if seen else 1)
PY
    rc=$?
  else
    (
      for name in PYTHONPATH PYTHONHOME LD_LIBRARY_PATH QML2_IMPORT_PATH QT_PLUGIN_PATH; do
        unset "$name"
      done
      export LD_LIBRARY_PATH="$lib" QT_QPA_PLATFORM=offscreen LIBGL_ALWAYS_SOFTWARE=1
      "$binary" --force-offscreen-rendering "$script" 2>"$probe_dir/stderr"
    ) | grep -q PV_OK && rc=0
  fi
  if [ "$rc" -ne 0 ] && [ -s "$probe_dir/stderr" ]; then
    echo "pvbatch stderr (last 40 lines):" >&2
    tail -40 "$probe_dir/stderr" >&2
  fi
  rm -rf "$probe_dir"
  return $rc
}

manual_paraview() {
  case "$OS" in
    Darwin) echo "ParaView not found. Install ParaView $PARAVIEW_VERSION for macOS from https://www.paraview.org/download/ and point PARAVIEW_BIN at .../bin/pvbatch." ;;
    MINGW*|MSYS*|CYGWIN*) echo "ParaView not found. Install ParaView $PARAVIEW_VERSION for Windows from https://www.paraview.org/download/ and point PARAVIEW_BIN at ...\\bin\\pvbatch.exe." ;;
    *) echo "ParaView not found. Install ParaView $PARAVIEW_VERSION from https://www.paraview.org/download/ and point PARAVIEW_BIN at pvbatch." ;;
  esac
}

adopt_component() {
  local kind="$1" path="$2" field="$3" label="$4"
  [ "$ADOPT" = "yes" ] && return 0
  if is_tty; then
    printf 'Move OptiFEM-installed %s into the plugin space? [y/N] ' "$label"
    read -r answer || answer=""
    case "$answer" in y|Y|yes|YES) return 0 ;; esac
  fi
  echo "Keeping $label at $path (outside the plugin space)."
  return 1
}

install_paraview() {
  local found configured_by version answer tarball checksum expected actual pvdir binary target
  found="$(find_paraview || true)"
  if [ -n "$found" ]; then
    echo "ParaView found: $found"
    if under_vendor "$found"; then
      echo "ParaView already installed: $found (re-verifying)"
      verify_paraview_binary "$found" "$(dirname "$(dirname "$found")")"
      local rc=$?
      [ "$rc" -eq 1 ] && return 1
      return 0
    fi
    configured_by="$(json_field paraview installed_by || true)"
    if [ "$configured_by" = "optifem" ]; then
      if adopt_component paraview "$found" binary "ParaView"; then
        mkdir -p "$VENDOR/paraview" || return 1
        target="$VENDOR/paraview/$(basename "$(dirname "$(dirname "$found")")")"
        [ -e "$target" ] && target="$target-optifem"
        if mv "$(dirname "$(dirname "$found")")" "$target"; then
          binary="$target/bin/$(basename "$found")"
          echo "ParaView moved: $binary"
          verify_paraview_binary "$binary" "$target"
          local rc=$?
          [ "$rc" -eq 1 ] && return 1
          return 0
        fi
        echo "ParaView adopt failed: could not move $found"
      fi
    fi
    write_discovered paraview binary "$found" || true
    echo "ParaView reused at $found (external; recorded in discovered.json, not removed by uninstall)"
    return 0
  fi
  if [ "$PARAVIEW_MODE" = "no" ]; then echo "ParaView not found; skipped with --paraview=no."; return 0; fi
  if [ "$LINUX_X64" -eq 0 ]; then manual_paraview; return 0; fi
  if [ "$PARAVIEW_MODE" = "auto" ]; then
    if is_tty; then
      printf 'Download ParaView %s OSMesa into the plugin space? [Y/n] ' "$PARAVIEW_VERSION"
      read -r answer || answer=""
      case "$answer" in n|N|no|NO) echo "ParaView download skipped."; return 0 ;; esac
    else
      echo "ParaView not found; non-interactive install skips the download (use --paraview=yes)."
      return 0
    fi
  fi
  expected="${OPTIFEM_PARAVIEW_SHA256:-$PARAVIEW_SHA256_DEFAULT}"
  if [ -z "$expected" ]; then
    echo "ParaView checksum not pinned; refusing to extract $PARAVIEW_URL"; return 1
  fi
  CACHE_DIR="$HOST_DIR/cache"
  CACHE="$CACHE_DIR/paraview-$PARAVIEW_VERSION.tar.gz"
  mkdir -p "$CACHE_DIR" || return 1
  tarball=""
  if [ -f "$CACHE" ]; then
    actual="$(sha256sum "$CACHE" | awk '{print $1}')"
    if [ "$actual" = "$expected" ]; then
      echo "using cached ParaView tarball: $CACHE ($(wc -c < "$CACHE") bytes)"
      tarball="$CACHE"
    else
      echo "cached ParaView checksum mismatch; deleting $CACHE"
      rm -f "$CACHE"
    fi
  fi
  if [ -z "$tarball" ]; then
    size="$(curl -sSI "$PARAVIEW_URL" 2>/dev/null | awk 'tolower($1)=="content-length:" {print $2}' | tr -d '\r' | tail -1)"
    if [ -n "$size" ]; then
      echo "ParaView not found; downloading ParaView $PARAVIEW_VERSION OSMesa ($size bytes) to $CACHE ..."
    else
      echo "ParaView not found; downloading ParaView $PARAVIEW_VERSION OSMesa to $CACHE ..."
    fi
    if ! curl --fail --retry 3 -L --progress-bar -o "$CACHE.part" "$PARAVIEW_URL"; then
      rm -f "$CACHE.part"
      echo "ParaView download failed: curl could not fetch $PARAVIEW_URL"; return 1
    fi
    actual="$(sha256sum "$CACHE.part" | awk '{print $1}')"
    if [ "$actual" != "$expected" ]; then
      rm -f "$CACHE.part"
      echo "ParaView checksum mismatch: expected $expected got $actual"; return 1
    fi
    mv "$CACHE.part" "$CACHE" || return 1
    tarball="$CACHE"
    echo "downloaded $(wc -c < "$CACHE") bytes"
  fi
  actual="$(sha256sum "$tarball" | awk '{print $1}')"
  if [ "$actual" != "$expected" ]; then
    rm -f "$CACHE" "$CACHE.part"
    echo "ParaView checksum mismatch: expected $expected got $actual"; return 1
  fi
  mkdir -p "$VENDOR/paraview" || return 1
  pvdir="$(tar -tzf "$tarball" | head -1 | cut -d/ -f1)"
  if ! tar -xzf "$tarball" -C "$VENDOR/paraview"; then
    echo "ParaView extraction failed: $tarball"; return 1
  fi
  binary="$VENDOR/paraview/$pvdir/bin/pvbatch"
  if [ ! -x "$binary" ]; then
    echo "ParaView extraction failed: $binary is missing"; return 1
  fi
  verify_paraview_binary "$binary" "$VENDOR/paraview/$pvdir"
  local vrc=$?
  if [ "$vrc" -eq 1 ]; then
    local tree="$VENDOR/paraview/$pvdir" freed
    freed="$(du -sh "$tree" 2>/dev/null | awk '{print $1}')"
    rm -rf "$tree"
    echo "ParaView verification failed: the host renderer did not pass PV_OK"
    echo "removed unverified ParaView tree: $tree (${freed:-unknown})"
    return 1
  fi
  # verify_paraview_binary already wrote the full T-187/T-188 config.
  echo "ParaView installed: $binary"
  return 0
}

snap_pdflatex_path() {
  local cli="$1"
  "$cli" -c 'import shutil; print(shutil.which("pdflatex") or "")' 2>/dev/null |
    grep '^/' | tail -1
}

snap_pdflatex_ok() {
  local cli="$1" path="$2"
  OPTIFEM_PDFLATEX="$path" "$cli" -c 'import os, subprocess
p = os.environ["OPTIFEM_PDFLATEX"]
try:
    r = subprocess.run([p, "--version"], capture_output=True, text=True, timeout=60)
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if r.returncode == 0 else 1)' >/dev/null 2>&1
}

snap_pdflatex_version() {
  local cli="$1" path="$2"
  OPTIFEM_PDFLATEX="$path" "$cli" -c 'import os, subprocess
p = os.environ["OPTIFEM_PDFLATEX"]
try:
    r = subprocess.run([p, "--version"], capture_output=True, text=True, timeout=60)
except Exception:
    raise SystemExit(0)
print((r.stdout or "").splitlines()[0] if r.stdout else "")' 2>/dev/null | tail -1
}

write_tex_config() {
  local pdflatex="$1" version="$2" in_snap="$3" reason="$4"
  local pdf_ok="${5:-0}" installed="${6:-}" missing="${7:-}"
  mkdir -p "$CONFIG_DIR" || return 1
  python3 - "$(config_file tex)" "$pdflatex" "$version" "$in_snap" "$reason" \
    "$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)" "$pdf_ok" "$installed" "$missing" <<'PY' 2>/dev/null
import json, sys
(path, pdflatex, version, in_snap, reason, verified,
 pdf_ok, installed, missing) = sys.argv[1:10]
data = {"pdflatex": pdflatex, "version": version or "unknown",
        "installed_by": "optifem",
        "in_snap_ok": in_snap == "1",
        "pdf_ok": pdf_ok == "1",
        "packages_installed": [p for p in installed.split() if p],
        "verified_at": verified}
if reason:
    data["reason"] = reason
if missing:
    data["missing_package"] = missing
with open(path, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")
PY
}

tex_tool() {
  local tool="$TARGET/core/tex_packages.py"
  [ -f "$tool" ] || tool="$MODSRC/core/tex_packages.py"
  python3 "$tool" "$@"
}

snap_tex_compile() {
  local cli="$1" pdflatex="$2" texfile="$3" work="$4"
  OPTIFEM_PDFLATEX="$pdflatex" OPTIFEM_TEXFILE="$texfile" OPTIFEM_WORK="$work" \
  OPTIFEM_TEXMFHOME="$VENDOR/tex/texmf" OPTIFEM_TEXMFCONFIG="$VENDOR/tex/texmf-config" \
  OPTIFEM_TEXMFVAR="$VENDOR/tex/texmf-var" OPTIFEM_TEXMFSYSVAR="$VENDOR/tex/texmf-sysvar" \
    "$cli" -c 'import os, subprocess
env = {"HOME": os.environ.get("HOME", ""),
       "PATH": os.path.dirname(os.environ["OPTIFEM_PDFLATEX"]) + ":/usr/bin:/bin"}
for key in ("TEXMFHOME", "TEXMFCONFIG", "TEXMFVAR", "TEXMFSYSVAR"):
    value = os.environ.get("OPTIFEM_" + key)
    if value:
        env[key] = value
r = subprocess.run([os.environ["OPTIFEM_PDFLATEX"], "-interaction=nonstopmode",
                    os.environ["OPTIFEM_TEXFILE"]],
                   cwd=os.environ["OPTIFEM_WORK"], capture_output=True,
                   text=True, env=env, timeout=180)
open(os.path.join(os.environ["OPTIFEM_WORK"], "probe.log"), "w").write(
    (r.stdout or "") + (r.stderr or ""))
raise SystemExit(0 if r.returncode == 0 else 1)' >/dev/null 2>&1
}

snap_tlmgr_install() {
  local cli="$1" tlmgr="$2" package="$3" tex_dir="$4"
  OPTIFEM_TLMGR="$tlmgr" OPTIFEM_PKG="$package" OPTIFEM_TEXDIR="$tex_dir" \
    "$cli" -c 'import os, subprocess
tex = os.environ["OPTIFEM_TEXDIR"]
env = {"HOME": os.environ.get("HOME", ""),
       "PATH": os.path.dirname(os.environ["OPTIFEM_TLMGR"]) + ":/usr/bin:/bin",
       "TINYTEX_DIR": tex, "TEXMFHOME": tex + "/texmf",
       "TEXMFCONFIG": tex + "/texmf-config", "TEXMFVAR": tex + "/texmf-var",
       "TEXMFSYSVAR": tex + "/texmf-sysvar"}
r = subprocess.run([os.environ["OPTIFEM_TLMGR"], "install", os.environ["OPTIFEM_PKG"]],
                   capture_output=True, text=True, env=env, timeout=300)
raise SystemExit(0 if r.returncode == 0 else 1)' >/dev/null 2>&1
}

tex_compile_proof() {
  local pdflatex="$1" cli="$2" tex_dir="$3"
  local packages work="$HOST_DIR/tex_probe" missing="" installed="" pkg tlmgr round=0 ok=0
  rm -rf "$work"; mkdir -p "$work"
  packages="$(tex_tool scan --template "$MODSRC/resources/report_template.tex")"
  {
    echo '\documentclass{article}'
    for p in $packages; do echo "\\usepackage{$p}"; done
    echo '\begin{document}ok\end{document}'
  } > "$work/probe.tex"
  while [ "$round" -lt 3 ]; do
    round=$((round + 1))
    rm -f "$work/probe.log" "$work/probe.pdf"
    ok=0
    if [ -n "$cli" ]; then
      snap_tex_compile "$cli" "$pdflatex" "$work/probe.tex" "$work" && ok=1
    else
      ( cd "$work" && "$pdflatex" -interaction=nonstopmode probe.tex >probe.log 2>&1 ) && ok=1
    fi
    [ "$ok" -eq 1 ] && break
    missing="$(python3 - "$work/probe.log" <<'PY'
import re, sys
try:
    text = open(sys.argv[1], errors="replace").read()
except OSError:
    text = ""
m = re.search(r"File .([^']*)[.]sty' not found", text)
print(m.group(1) if m else "")
PY
)"
    [ -n "$missing" ] || break
    pkg="$(tex_tool map --package "$missing")"
    [ -n "$pkg" ] || pkg="$missing"
    if [ -n "$cli" ] && [ -n "$tex_dir" ]; then
      tlmgr="$(find "$tex_dir/bin" -name tlmgr \( -type f -o -type l \) 2>/dev/null | head -1)"
      [ -n "$tlmgr" ] || break
      snap_tlmgr_install "$cli" "$tlmgr" "$pkg" "$tex_dir" || break
      installed="$installed $pkg"
    else
      break
    fi
  done
  TEX_PDF_OK="$ok"
  TEX_PACKAGES_INSTALLED="$installed"
  TEX_MISSING_PACKAGE="$missing"
  if [ "$ok" -eq 1 ]; then
    echo "TeX PDF proof: ok"
  else
    echo "PDF unavailable: missing ${missing:-package}"
  fi
}

install_tex() {
  local found configured_by pdflatex version script bundle tex_dir cli snap_pdf
  local start size in_snap reason
  if [ "$TEX_MODE" = "no" ]; then
    echo "TeX skipped with --tex=no."
    return 0
  fi
  cli="$(find_freecad_cli || true)"
  if [ "$TEX_MODE" = "auto" ]; then
    if [ -n "$cli" ]; then
      snap_pdf="$(snap_pdflatex_path "$cli" || true)"
      if [ -n "$snap_pdf" ] && snap_pdflatex_ok "$cli" "$snap_pdf"; then
        version="$(snap_pdflatex_version "$cli" "$snap_pdf")"
        echo "TeX found in the FreeCAD snap: $snap_pdf"
        tex_compile_proof "$snap_pdf" "$cli" ""
        write_tex_config "$snap_pdf" "${version:-unknown}" 1 "$TEX_MISSING_PACKAGE" \
          "$TEX_PDF_OK" "$TEX_PACKAGES_INSTALLED" "$TEX_MISSING_PACKAGE"
        echo "TeX self-contained: 1 (snap-visible pdflatex)"
        if [ "$TEX_PDF_OK" -eq 1 ]; then
          echo "PDF available"
        else
          echo "PDF unavailable: missing ${TEX_MISSING_PACKAGE:-package}"
        fi
        return 0
      fi
    fi
    echo "No snap-visible pdflatex; installing TinyTeX into $VENDOR/tex by default."
  fi
  found="$(find "$VENDOR/tex/bin" -name pdflatex \( -type f -o -type l \) 2>/dev/null | head -1)"
  if [ -n "$found" ] && [ -x "$found" ]; then
    if [ -n "$cli" ] && snap_pdflatex_ok "$cli" "$found"; then
      version="$(snap_pdflatex_version "$cli" "$found")"
      tex_compile_proof "$found" "$cli" "$VENDOR/tex"
      write_tex_config "$found" "${version:-unknown}" 1 "$TEX_MISSING_PACKAGE" \
        "$TEX_PDF_OK" "$TEX_PACKAGES_INSTALLED" "$TEX_MISSING_PACKAGE"
      echo "TeX already installed: $found (verified in FreeCAD)"
      echo "TeX self-contained: 1 (vendored pdflatex)"
      if [ "$TEX_PDF_OK" -eq 1 ]; then
        echo "PDF available"
      else
        echo "PDF unavailable: missing ${TEX_MISSING_PACKAGE:-package}"
      fi
      return 0
    fi
    version="$("$found" --version 2>/dev/null | head -1 || true)"
    tex_compile_proof "$found" "" "$VENDOR/tex"
    write_tex_config "$found" "${version:-unknown}" 0 "pdflatex not visible inside FreeCAD" \
      "$TEX_PDF_OK" "$TEX_PACKAGES_INSTALLED" "$TEX_MISSING_PACKAGE"
    echo "TeX already installed: $found (host only; not visible inside FreeCAD)"
    echo "PDF unavailable: pdflatex not visible inside FreeCAD"
    return 0
  fi
  if [ "$LINUX_X64" -eq 0 ]; then
    echo "PDF unavailable: no TinyTeX build for $OS $ARCH"
    return 1
  fi
  echo "Installing TinyTeX into $VENDOR/tex (user-level, no sudo) ..."
  LOCAL_BIN="$HOME/.local/bin"
  LOCAL_BIN_BEFORE="$HOST_DIR/local-bin-before"
  : > "$LOCAL_BIN_BEFORE"
  [ -d "$LOCAL_BIN" ] && ls -A "$LOCAL_BIN" > "$LOCAL_BIN_BEFORE"
  start="$(date +%s)"
  TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/optifem-tex.XXXXXX")"
  script="$TMP_DIR/tinytex.sh"
  bundle="$TMP_DIR/tinytex.tar.gz"
  size=0
  if ! curl --fail --retry 3 -L -o "$script" "$TINYTEX_URL"; then
    echo "PDF unavailable: TeX installer download failed"
    return 1
  fi
  size=$((size + $(wc -c < "$script")))
  mkdir -p "$VENDOR" || return 1
  tex_dir="$(cd "$VENDOR" && pwd)"
  if ! TINYTEX_DIR="$tex_dir" TEXMFHOME="$VENDOR/tex/texmf" \
       TEXMFCONFIG="$VENDOR/tex/texmf-config" TEXMFVAR="$VENDOR/tex/texmf-var" \
       TEXMFSYSVAR="$VENDOR/tex/texmf-sysvar" sh "$script"; then
    echo "TinyTeX installer exited non-zero; falling back to bundle extraction"
    if ! curl --fail --retry 3 -L -o "$bundle" "$TINYTEX_BUNDLE_URL"; then
      echo "PDF unavailable: TeX bundle download failed"
      return 1
    fi
    size=$((size + $(wc -c < "$bundle")))
    mkdir -p "$VENDOR/tex" || return 1
    if ! tar -xzf "$bundle" -C "$VENDOR/tex" --strip-components=1; then
      echo "PDF unavailable: cannot extract the TeX bundle"
      return 1
    fi
  else
    :
  fi
  # TINYTEX_DIR=$VENDOR makes the installer write $VENDOR/.TinyTeX; some
  # versions nest it under $VENDOR/tex. Flatten both to $VENDOR/tex (T-189).
  if [ -d "$VENDOR/.TinyTeX" ]; then
    mkdir -p "$VENDOR/tex" || return 1
    cp -a "$VENDOR/.TinyTeX/." "$VENDOR/tex/" || return 1
    rm -rf "$VENDOR/.TinyTeX"
    echo "REMOVED $VENDOR/.TinyTeX"
  fi
  if [ -d "$VENDOR/tex/.TinyTeX" ]; then
    mv "$VENDOR/tex/.TinyTeX" "$VENDOR/tex-move" || return 1
    rm -rf "$VENDOR/tex"
    mv "$VENDOR/tex-move" "$VENDOR/tex" || return 1
    echo "REMOVED nested $VENDOR/tex/.TinyTeX"
  fi
  tex_dir="$(cd "$VENDOR/tex" && pwd)"
  tlmgr="$(find "$tex_dir/bin" -name tlmgr \( -type f -o -type l \) 2>/dev/null | head -1)"
  if [ -n "$tlmgr" ]; then
    TINYTEX_DIR="$tex_dir" TEXMFHOME="$tex_dir/texmf" \
    TEXMFCONFIG="$tex_dir/texmf-config" TEXMFVAR="$tex_dir/texmf-var" \
    TEXMFSYSVAR="$tex_dir/texmf-sysvar" \
      "$tlmgr" option sys_bin "$tex_dir/bin" >/dev/null 2>&1 || true
  fi
  if [ -d "$LOCAL_BIN" ]; then
    while IFS= read -r entry; do
      [ -n "$entry" ] || continue
      grep -qxF "$entry" "$LOCAL_BIN_BEFORE" 2>/dev/null && continue
      rm -f "$LOCAL_BIN/$entry" && echo "REMOVED $LOCAL_BIN/$entry"
    done < <(ls -A "$LOCAL_BIN")
  fi
  pdflatex="$(find "$tex_dir/bin" -name pdflatex \( -type f -o -type l \) 2>/dev/null | head -1)"
  if [ -z "$pdflatex" ]; then
    echo "PDF unavailable: pdflatex not found under $VENDOR/tex"
    return 1
  fi
  real="$(readlink -f "$pdflatex" 2>/dev/null || true)"
  [ -n "$real" ] || real="$pdflatex"
  case "$real" in
    "$tex_dir"/*) ;;
    *) echo "PDF unavailable: $pdflatex resolves outside $tex_dir"; return 1 ;;
  esac
  if [ -n "$cli" ] && snap_pdflatex_ok "$cli" "$pdflatex"; then
    version="$(snap_pdflatex_version "$cli" "$pdflatex")"
    in_snap=1; reason=""
  else
    if ! "$pdflatex" --version >/dev/null 2>&1; then
      echo "PDF unavailable: pdflatex --version failed"
      return 1
    fi
    version="$("$pdflatex" --version 2>/dev/null | head -1 || true)"
    in_snap=0
    if [ -n "$cli" ]; then
      reason="pdflatex not visible inside FreeCAD"
    else
      reason="no freecad.cmd; host pdflatex verified"
    fi
  fi
  tex_compile_proof "$pdflatex" "$cli" "$tex_dir"
  write_tex_config "$pdflatex" "${version:-unknown}" "$in_snap" "$reason" \
    "$TEX_PDF_OK" "$TEX_PACKAGES_INSTALLED" "$TEX_MISSING_PACKAGE"
  echo "TeX download: $size bytes in $(( $(date +%s) - start ))s"
  echo "TeX installed: $pdflatex"
  if [ "$in_snap" -eq 1 ]; then
    echo "TeX self-contained: 1 (vendored pdflatex)"
  fi
  if [ "$TEX_PDF_OK" -eq 1 ]; then
    echo "PDF available"
  else
    echo "PDF unavailable: missing ${TEX_MISSING_PACKAGE:-package}"
  fi
  return 0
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
if [ -z "$APPDATA" ]; then
  echo "ERROR: FreeCAD app data not found; set APPDATA=/path/to/FreeCAD"; exit 2
fi
case "$APPDATA" in
  ""|"/"|"$HOME") echo "REFUSE dangerous app data path: $APPDATA"; exit 2 ;;
esac
APPDATA="${APPDATA%/}"
HOST_DIR="$APPDATA/OptiFEM"
VENDOR="$HOST_DIR/vendor"
CONFIG_DIR="$HOST_DIR/config"
RESOLVED_TABLE="$HOST_DIR/resolved-libs.tsv"
mkdir -p "$HOST_DIR" 2>/dev/null || true
: > "$RESOLVED_TABLE" 2>/dev/null || true
LEGACY_CONFIG="$HOME/.config/OptiFEM"
MODSRC="$ROOT/Mod/OptiFEM"
[ -d "$MODSRC" ] || { echo "ERROR: Mod/OptiFEM missing from bundle"; exit 2; }
TARGET="$APPDATA/Mod/OptiFEM"
echo "app data: $APPDATA"
echo "target:   $TARGET"
echo "vendor:   $VENDOR"
if [ "$VERIFY_PARAVIEW" -eq 1 ]; then
  found="$(find_paraview || true)"
  if [ -z "$found" ]; then
    echo "verify: no ParaView binary found under $VENDOR"; exit 2
  fi
  if ! under_vendor "$found"; then
    echo "verify: $found is outside $VENDOR"; exit 2
  fi
  verify_paraview_binary "$found" "$(dirname "$(dirname "$found")")"
  rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "verify: ok ($found)"
    exit 0
  fi
  echo "verify: failed (rc=$rc)"
  exit 2
fi
if [ "$DRY" -eq 1 ]; then
  echo "DRY-RUN: would replace $TARGET from $MODSRC"
  echo "DRY-RUN: would write the offload agent launcher $(agent_launcher_path)"
  [ "$AGENT_AUTOSTART" = yes ] && echo "DRY-RUN: would write the offload agent autostart entry $(agent_autostart_path)"
  echo "DRY-RUN: vendor resolves to $VENDOR (ParaView $PARAVIEW_MODE, TeX $TEX_MODE)"
  exit 0
fi

FREE_KB="$(df -Pk "$APPDATA" 2>/dev/null | awk 'NR==2 {print $4}')"
FREE_KB="${FREE_KB:-0}"
FREE_MB=$((FREE_KB / 1024))
echo "free space under $APPDATA: ${FREE_MB} MB"
if [ "$FREE_KB" -lt 3145728 ]; then
  echo "ERROR: need at least 3 GB free under $APPDATA for the vendored ParaView/TeX toolchain (found ${FREE_MB} MB); free space and retry"
  exit 2
fi

mkdir -p "$APPDATA/Mod" "$HOST_DIR/backups" || exit 1
for stale in "$APPDATA"/Mod/OptiFEM.backup*; do
  [ -e "$stale" ] || continue
  mv "$stale" "$HOST_DIR/backups/$(basename "$stale")-$(date +%Y%m%d-%H%M%S)" || rm -rf "$stale"
done
if [ -e "$TARGET" ]; then
  cp -R "$TARGET" "$HOST_DIR/backups/OptiFEM-$(date +%Y%m%d-%H%M%S)" || true
  rm -rf "$TARGET"
fi
cp -R "$MODSRC" "$TARGET"
[ -f "$TARGET/package.xml" ] || { echo "ERROR: install incomplete"; exit 1; }
COUNT="$(find "$APPDATA/Mod" -mindepth 1 -maxdepth 1 -type d -name 'OptiFEM' | wc -l | tr -d ' ')"
[ "$COUNT" = "1" ] || { echo "ERROR: expected one OptiFEM dir in Mod, found $COUNT"; exit 1; }
echo "OK: installed $TARGET"
install_agent_launcher

# Vendored components survive the TARGET replacement above.
if ! install_paraview; then
  if [ "$PARAVIEW_MODE" = "required" ]; then echo "ERROR: --paraview=required failed"; exit 2; fi
  echo "ParaView setup skipped; OptiFEM is installed and the report will use its normal fallback."
fi
if ! install_tex; then
  if [ "$TEX_MODE" = "required" ]; then echo "ERROR: --tex=required failed"; exit 2; fi
  echo "PDF unavailable; the HTML report backend remains available."
fi
if [ -d "$VENDOR" ]; then
  echo "vendor size: $(du -sh "$VENDOR" 2>/dev/null | awk '{print $1}') ($VENDOR)"
fi
echo "install: done"
exit 0
