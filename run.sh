#!/usr/bin/env bash
# optifem-v1.1 self-test: unit suite + (when FreeCAD exists) pilot/export/report.
set -u
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
OUT="$ROOT/optifem-v1.1-run"
REPORT="$ROOT/RUN-REPORT.md"
cd "$ROOT" || exit 2
rm -rf "$OUT"
mkdir -p "$OUT"
: > "$REPORT"
STATUS=0

{
  echo "# OptiFEM v1.1 run report"
  echo
  echo "- date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "- host: $(hostname)"
  echo "- bundle: $ROOT"
  echo "- Python: $(python3 --version 2>&1)"
  echo
} >> "$REPORT"

log_run() {
  name="$1"; shift
  log="$OUT/$name.log"
  "$@" >"$log" 2>&1
  code=$?
  {
    echo "## $name"
    echo "command: $*"
    echo "exit: $code"
    echo '~~~'
    cat "$log"
    echo '~~~'
    echo
  } >> "$REPORT"
  [ "$code" -eq 0 ] || STATUS=1
  return $code
}

log_run unit python3 tests/run_tests.py --unit --timeout-per-test 300
log_run paraview-tests python3 tests/unit/test_paraview_figures.py -v

CLI=""
for candidate in freecad.cmd freecadcmd FreeCADCmd; do
  if command -v "$candidate" >/dev/null 2>&1; then CLI="$candidate"; break; fi
done
if [ -z "$CLI" ]; then
  {
    echo "## FreeCAD steps"
    echo "SKIP: no FreeCAD console binary (freecad.cmd/freecadcmd/FreeCADCmd)"
    echo "The ParaView tests above are the renderer evidence on this host."
    echo
  } >> "$REPORT"
else
  log_run full-suite python3 tests/run_tests.py --all --timeout-per-test 300
  log_run pilot ./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json --samples 8 --workers 2 --workdir "$OUT/run"
  log_run campaign ./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json --samples 8 --workers 2 --workdir "$OUT/run" --optimize --optimize-samples 8 --optimize-workers 2
  log_run export ./runner/optifem-run run_study.py --study tests/fixtures/study_small/study.json --workdir "$OUT/run" --export --export-dir "$OUT/export"
  log_run report ./runner/optifem-run run_study.py --report --export-dir "$OUT/export" --report-dir "$OUT/report" --report-backend html --paraview auto
  if [ -f "$OUT/report/report_manifest.json" ]; then
    python3 - "$OUT/report/report_manifest.json" >> "$REPORT" 2>&1 <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
print("paraview:", json.dumps(data.get("paraview"), indent=2)[:4000])
PY
  fi
fi

{
  echo "## Result"
  if [ "$STATUS" -eq 0 ]; then echo "RESULT: PASS"; else echo "RESULT: FAIL"; fi
} >> "$REPORT"
cat "$REPORT"
exit "$STATUS"
