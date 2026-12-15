#!/bin/bash
# Check kit (a) parity, inside the runner image: build a minimal tree from the
# image's addon plus the kit's launcher and bamboo-joint fixture, then measure
# the golden pair (make_golden.py --out; golden.json is only read) with the
# memory guard capped by the container cgroup. PARITY_SETUP_ONLY=1 stops
# before any solve (used to test the setup).
# Paths can be overridden for tests: PARITY_KIT, PARITY_ADDON, PARITY_OUT,
# PARITY_WORK.
set -u
KIT="${PARITY_KIT:-/kit}"
ADDON_MOD="${PARITY_ADDON:-/opt/optifem/addon/Mod}"
OUT="${PARITY_OUT:-/out}"
R="${PARITY_WORK:-/tmp/optifem-parity}"
# UTF-8 output for FreeCAD's python and every child (run_study prints '×');
# never hand FreeCAD's PYTHONHOME to /usr/bin/python3.
export PYTHONIOENCODING=utf-8 LANG=C.UTF-8 LC_ALL=C.UTF-8
unset PYTHONHOME PREFIX PATH_TO_FREECAD_LIBDIR
rm -rf "$R"; mkdir -p "$R/runner" "$R/tests/fixtures"
cp -a "$ADDON_MOD" "$R/Mod"
cp "$KIT/repo/run_study.py" "$R/"
cp "$KIT/repo/runner/optifem-run" "$KIT/repo/runner/childcmd.py" "$R/runner/"
chmod +x "$R/runner/optifem-run"
cp -a "$KIT/fixture/bamboo_joint" "$R/tests/fixtures/bamboo_joint"
cd "$R" || exit 3
G="$KIT/scripts/cgroup_guarded.py"
if [ "${PARITY_SETUP_ONLY:-0}" = 1 ]; then
  ./runner/optifem-run "$G" "$R" tests/fixtures/bamboo_joint/make.py --out "$R.copy" || exit $?
  ./runner/optifem-run "$G" "$R" "$KIT/scripts/child_check.py"
  exit $?
fi
./runner/optifem-run "$G" "$R" tests/fixtures/bamboo_joint/make_golden.py \
  --workdir "$R.work" --out "$OUT/container-measured.json" > "$OUT/container-measure.log" 2>&1
rc=$?
echo "measure rc=$rc" >> "$OUT/container-measure.log"
(cd "$R.work" 2>/dev/null && find . -name result.json -print0 | xargs -0 -r tar -cf "$OUT/parity-results.tar")
exit $rc
