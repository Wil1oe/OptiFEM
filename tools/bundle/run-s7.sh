#!/usr/bin/env bash
set -u
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
OUT="$ROOT/s7-run"
REPORT="$ROOT/S7-REPORT.md"
cd "$ROOT" || exit 2
rm -rf "$OUT"
mkdir -p "$OUT"
: > "$REPORT"
STATUS=0

CLI=""
for candidate in freecadcmd freecad.cmd FreeCADCmd; do
  if command -v "$candidate" >/dev/null 2>&1; then CLI="$candidate"; break; fi
done
if [ -z "$CLI" ]; then
  echo "# OptiFEM S7 self-test" > "$REPORT"
  echo "SKIP FreeCAD console not found (freecadcmd/freecad.cmd/FreeCADCmd)" >> "$REPORT"
  echo "RESULT: SKIP" >> "$REPORT"
  cat "$REPORT"; exit 3
fi

run_script() {
  name="$1"; shift
  script="$1"; shift
  args=""
  for arg in "$@"; do args="$args,'$arg'"; done
  log="$OUT/$name.log"
  "$CLI" -c "import sys,runpy; sys.path.insert(0,'$ROOT/Mod'); sys.path.insert(0,'$ROOT'); [sys.modules.pop(n) for n in list(sys.modules) if n=='OptiFEM' or n.startswith('OptiFEM.')]; sys.argv=['$script'$args]; runpy.run_path('$script',run_name='__main__')" >"$log" 2>&1
  code=$?
  {
    echo "## $name"
    echo "command: $CLI -c <runpy $script $*>"
    echo "exit: $code"
    echo '~~~'
    cat "$log"
    echo '~~~'
    echo
  } >> "$REPORT"
  return $code
}

run_python() {
  name="$1"; shift
  log="$OUT/$name.log"
  python3 "$@" >"$log" 2>&1
  code=$?
  {
    echo "## $name"
    echo "command: python3 $*"
    echo "exit: $code"
    echo '~~~'
    cat "$log"
    echo '~~~'
    echo
  } >> "$REPORT"
  return $code
}

{
  echo "# OptiFEM S7 self-test report"
  echo
  echo "- date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "- host: $(hostname)"
  echo "- bundle: $ROOT"
  echo "- CLI: $CLI"
  echo
} >> "$REPORT"

# T-220: the retired phase fixture tools are gone (T-206); the bamboo-joint fixture replaces them.
run_python fixture tests/fixtures/bamboo_joint/make.py --out "$OUT/fixture" || STATUS=1
run_script campaign run_study.py --study "$OUT/fixture/study.json" --samples 4 --workers 2 --workdir "$OUT/campaign" || STATUS=1
run_script optimum run_study.py --study "$OUT/fixture/study.json" --optimize --optimize-samples 12 --optimize-workers 2 --workdir "$OUT/campaign" || STATUS=1
run_script export run_study.py --study "$OUT/fixture/study.json" --export --workdir "$OUT/campaign" --export-dir "$OUT/export" || STATUS=1

if command -v pdflatex >/dev/null 2>&1; then
  run_python report run_study.py --report --export-dir "$OUT/export" --report-dir "$OUT/report" --report-backend latex || STATUS=1
else
  run_python report run_study.py --report --export-dir "$OUT/export" --report-dir "$OUT/report" --report-backend qt || STATUS=1
fi
run_python checks tools/check_s7_outputs.py --fixture "$OUT/fixture" --campaign "$OUT/campaign" --export "$OUT/export" --report "$OUT/report" || STATUS=1

{
  echo "## Artefact hashes"
  echo '~~~'
  find "$OUT" -type f | grep -E '\.(FCStd|csv|pvd|pdf|json)$' | sort | xargs sha256sum
  echo '~~~'
  echo
  echo "## Result"
  if [ "$STATUS" -eq 0 ]; then echo "RESULT: PASS"; else echo "RESULT: FAIL"; fi
} >> "$REPORT"
cat "$REPORT"
exit "$STATUS"
