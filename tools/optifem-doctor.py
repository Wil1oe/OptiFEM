#!/usr/bin/env python3
"""OptiFEM dependency doctor (host side).

Prints the FreeCAD interpreter vs the host interpreter, whether the host venv
exists, pinned vs installed versions, and the install command for anything
missing. Exits 0 with warnings unless --require-venv is given.

The venv is for host tooling only. The workbench always runs in FreeCAD's
embedded Python and never uses this venv.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK_CANDIDATES = (ROOT / "requirements.lock", ROOT / "tools" / "release" / "requirements.lock")


def resolve_appdata():
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        return appdata
    for candidate in ("freecad.cmd", "freecadcmd", "FreeCADCmd"):
        if shutil.which(candidate):
            try:
                out = subprocess.run([candidate, "-c",
                                      "import FreeCAD; print(FreeCAD.getUserAppDataDir())"],
                                     capture_output=True, text=True, timeout=20).stdout
            except Exception:
                out = ""
            for line in reversed(out.splitlines()):
                if line.startswith("/"):
                    return line.strip()
    home = os.environ.get("HOME", "")
    for candidate in (os.path.join(home, "snap/freecad/common"),
                      os.path.join(home, "snap/freecad/current/.local/share/FreeCAD"),
                      os.path.join(home, ".local/share/FreeCAD"),
                      os.path.join(home, "Library/Application Support/FreeCAD")):
        if os.path.isdir(candidate):
            return candidate
    return ""


def read_pins():
    for path in LOCK_CANDIDATES:
        if path.is_file():
            pins = {}
            for line in path.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "==" not in line:
                    continue
                name, version = line.split("==", 1)
                pins[name.strip()] = version.strip()
            return pins, str(path)
    return {}, ""


def venv_python(appdata):
    return Path(appdata) / "OptiFEM" / "venv" / "bin" / "python"


def python_version(python):
    try:
        out = subprocess.run([str(python), "-c",
                              "import sys;print(sys.version.split()[0])"],
                             capture_output=True, text=True, timeout=20)
    except Exception:
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def installed(venv_py, name):
    code = ("import importlib.metadata as m;"
            "print(m.version(%r))" % name)
    try:
        out = subprocess.run([str(venv_py), "-c", code], capture_output=True,
                             text=True, timeout=30)
    except Exception:
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def freecad_info():
    for candidate in ("freecadcmd", "freecad.cmd", "FreeCADCmd"):
        path = shutil.which(candidate)
        if not path:
            continue
        try:
            out = subprocess.run(
                [path, "-c",
                 "import sys,FreeCAD;print(FreeCAD.Version()[0]+'.'+FreeCAD.Version()[1]+'.'+FreeCAD.Version()[2]);print(sys.version.split()[0])"],
                capture_output=True, text=True, timeout=30)
        except Exception:
            continue
        lines = [line.strip() for line in out.stdout.splitlines() if line.strip()]
        if len(lines) >= 2:
            return {"cli": path, "version": lines[-2], "python": lines[-1]}
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="OptiFEM dependency doctor")
    parser.add_argument("--require-venv", action="store_true",
                        help="exit nonzero when the host venv is missing or incomplete")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    appdata = resolve_appdata()
    pins, lock_path = read_pins()
    venv = venv_python(appdata)
    venv_ok = venv.is_file() and python_version(venv) is not None
    host_python = sys.executable
    host_version = sys.version.split()[0]
    fc = freecad_info()

    status = {}
    status_path = Path(appdata) / "OptiFEM" / "venv-status.json" if appdata else None
    if status_path and status_path.is_file():
        try:
            status = json.loads(status_path.read_text())
        except Exception:
            status = {}
    numpy_source = "missing"
    for candidate, label in ((venv, "venv"), (Path(host_python), "system")):
        try:
            probe = subprocess.run([str(candidate), "-c", "import numpy"],
                                   capture_output=True, timeout=30)
        except Exception:
            continue
        if probe.returncode == 0:
            numpy_source = label
            break
    report = {
        "host_python": host_python,
        "host_version": host_version,
        "venv_state": "present" if venv.is_file() else status.get("state", "absent"),
        "venv_reason": "" if venv.is_file() else status.get("reason", ""),
        "numpy_source": numpy_source,
        "freecad": fc,
        "appdata": appdata,
        "venv": str(venv) if venv.is_file() else None,
        "venv_ok": venv_ok,
        "venv_python_version": python_version(venv) if venv_ok else None,
        "requirements": lock_path or None,
        "pins": pins,
        "installed": {},
        "missing": [],
        "warnings": [],
        "install_commands": [],
    }

    if fc is None:
        report["warnings"].append("FreeCAD CLI not found (freecadcmd/freecad.cmd); the workbench cannot run here")
    if not venv_ok:
        reason = report["venv_reason"]
        report["warnings"].append(
            "host venv %s at %s%s" % ("skipped" if reason else "not present",
                                      str(venv) if appdata else "<appdata>/OptiFEM/venv",
                                      (": " + reason) if reason else ""))
        if reason:
            report["install_commands"].append(
                "install python3.12 and rerun bash install.sh --venv (or keep host tools on system python3)")
    else:
        for name, pin in pins.items():
            have = installed(venv, name)
            report["installed"][name] = have
            if have != pin:
                report["missing"].append({"module": name, "pinned": pin, "installed": have})
                report["install_commands"].append("%s -m pip install %s==%s" % (venv, name, pin))
        if report["missing"]:
            report["warnings"].append("venv modules differ from the lock")

    fatal = args.require_venv and (not venv_ok or bool(report["missing"]))
    report["ok"] = not fatal

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("host python : %s (%s)" % (host_python, host_version))
        if fc:
            print("FreeCAD     : %s (%s, embedded Python %s)" % (fc["cli"], fc["version"], fc["python"]))
        else:
            print("FreeCAD     : not found")
        print("appdata     : %s" % (appdata or "not found"))
        print("interpret   : %s (Python %s)" % (host_python, host_version))
        print("venv        : %s" % (("%s (Python %s)" % (venv, report["venv_python_version"]))
                                    if venv_ok else
                                    ("skipped (%s)" % report["venv_reason"]
                                     if report["venv_reason"] else "absent")))
        print("numpy       : %s" % report["numpy_source"])
        if pins:
            print("requirements: %s" % lock_path)
            for name, pin in sorted(pins.items()):
                have = report["installed"].get(name) or "not installed"
                print("  %-12s pinned %-10s installed %s" % (name, pin, have))
        for warning in report["warnings"]:
            print("WARN: %s" % warning)
        for command in report["install_commands"]:
            print("FIX : %s" % command)
        if not report["warnings"]:
            print("OK: host tooling dependencies look complete")
    return 0 if not fatal else 1


if __name__ == "__main__":
    sys.exit(main())
