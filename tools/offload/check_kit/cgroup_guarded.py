"""T-239 check kit: run a script inside FreeCADCmd with the memory guard's
meminfo capped by the container cgroup (core.hardware.install_cgroup_guard),
the same cap the offload stage child installs.

    cgroup_guarded.py <tree root> <script> [args...]     (via runner/optifem-run)

It also makes the process safe for the children it starts:
- stdout/stderr are UTF-8 with errors='replace' (run_study prints '×');
- PYTHONIOENCODING=utf-8 and a C.UTF-8 locale for every child;
- FreeCAD's PYTHONHOME/PREFIX are dropped from os.environ: the FreeCAD wrapper
  sets them again for FreeCAD children, and /usr/bin/python3 (the launcher's
  argument helper) must not inherit them ('No module named encodings').
"""
import os
import runpy
import sys

FREECAD_ONLY_ENV = ("PYTHONHOME", "PREFIX", "PATH_TO_FREECAD_LIBDIR")


def prepare(environ=None, streams=None):
    """Child environment and output streams; returns the removed keys."""
    environ = os.environ if environ is None else environ
    removed = [key for key in FREECAD_ONLY_ENV if environ.pop(key, None) is not None]
    environ["PYTHONIOENCODING"] = "utf-8"
    environ["LANG"] = "C.UTF-8"
    environ["LC_ALL"] = "C.UTF-8"
    for stream in (streams if streams is not None else (sys.stdout, sys.stderr)):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    return removed


def main(argv):
    root = argv[1]
    sys.path.insert(0, root + "/Mod")
    sys.path.insert(0, root)
    removed = prepare()
    from OptiFEM.core import hardware, mesh_advisor
    print("cgroup guard installed: %s; meminfo now %s; cgroup %s; child env: "
          "PYTHONIOENCODING=utf-8, LC_ALL=C.UTF-8, removed %s" % (
              hardware.install_cgroup_guard(mesh_advisor), mesh_advisor.meminfo(),
              hardware.cgroup_memory(), ", ".join(removed) or "nothing"), flush=True)
    script = argv[2]
    sys.argv = [script] + argv[3:]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main(sys.argv)
