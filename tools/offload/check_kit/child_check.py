"""Check kit setup check (no solve): from inside FreeCAD (after
cgroup_guarded.prepare), print a non-ASCII line and start the same kind of
child make.cli_export starts (runner/childcmd.python_child -> runner/optifem-run
-> FreeCAD), with --help only."""
import subprocess
import sys
from pathlib import Path

root = Path.cwd()
sys.path.insert(0, str(root))
from runner.childcmd import python_child  # noqa: E402

print("utf-8 output: 2 per worker \u00d7 3 worker(s)", flush=True)
argv = python_child(root / "run_study.py", "--help")
proc = subprocess.run(argv, cwd=str(root), capture_output=True, text=True, timeout=300)
print("child argv: %s" % " ".join(argv[:3]))
print("child rc=%d; %s" % (proc.returncode, (proc.stdout.strip().splitlines() or [""])[0]))
if proc.returncode != 0:
    print(proc.stderr[-2000:])
sys.exit(proc.returncode)
