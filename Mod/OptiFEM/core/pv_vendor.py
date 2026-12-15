"""Self-contained ParaView vendoring (T-187).

Computes the ELF NEEDED closure of the renderer and every vendored .so, copies
missing sonames (real file plus SONAME link) into the vendor lib directory from
the FreeCAD snap, the host multiarch directories, or another base snap, and
records where each came from. Also owns the exact minimal render environment and
the paraview.json fields the Run tab reads.

Runs as a script so install.sh needs only python3, never readelf or patchelf:

    python3 core/pv_vendor.py closure --binary ... --lib ... --source-dir ...
    python3 core/pv_vendor.py copy --soname ... --lib ... --source-dir ...
    python3 core/pv_vendor.py env --binary ...
    python3 core/pv_vendor.py record --path ... --binary ... ...
"""

import argparse
import glob
import json
import os
import shutil
import sys
from pathlib import Path

try:
    from OptiFEM.core import elf
except Exception:  # running as a script from the installed addon
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import elf  # type: ignore

# The snap base provides these; copying host copies under LD_LIBRARY_PATH
# makes the snap's pvbatch load host glibc and abort (T-189).
DENY_SONAMES = (
    "libc.so.6",
    "ld-linux-x86-64.so.2",
    "ld-linux-aarch64.so.1",
    "libm.so.6",
    "libpthread.so.0",
    "libdl.so.2",
    "librt.so.1",
    "libgcc_s.so.1",
    "libstdc++.so.6",
    "libcrypt.so.1",
    "libutil.so.1",
    "libnsl.so.1",
    "libresolv.so.2",
    "libanl.so.1",
)
DENY_PREFIXES = (
    "libc-", "ld-linux", "libm-", "libpthread-", "libdl-", "librt-",
    "libgcc_s-", "libstdc++-", "libcrypt-", "libutil-", "libnsl-",
    "libresolv-", "libanl-", "ld-",
)


def is_denied(name, source=None):
    """Snap-base libraries are never copied from the host.

    libstdc++ is the one exception: a newer one may come from the snap's own
    kf6 tree, never from the host (T-189 addendum).
    """
    name = str(name)
    text = str(source) if source else ""
    if name.startswith("libstdc++.") or name.startswith("libstdc++-"):
        return "/kf6/" not in text
    for soname in DENY_SONAMES:
        if name == soname or name.startswith(soname + ".") \
                or name.startswith(soname + "-"):
            return True
    return any(name.startswith(prefix) for prefix in DENY_PREFIXES)


CANDIDATE_SONAMES = (
    "libgomp.so.1",
    "libOSMesa.so.8",
    "libglapi.so.0",
    "libGLU.so.1",
    "libGL.so.1",
    "libGLX.so.0",
    "libGLdispatch.so.0",
    "libX11.so.6",
    "libxcb.so.1",
    "libXau.so.6",
    "libXdmcp.so.6",
    "libXext.so.6",
    "libXrender.so.1",
    "libXt.so.6",
    "libXfixes.so.3",
    "libXft.so.2",
    "libfontconfig.so.1",
    "libfreetype.so.6",
)

ENV_KEYS = ("HOME", "PATH", "LD_LIBRARY_PATH", "QT_QPA_PLATFORM",
            "LIBGL_ALWAYS_SOFTWARE")


def multiarch():
    try:
        import sysconfig
        value = sysconfig.get_config_var("MULTIARCH")
        if value:
            return value
    except Exception:
        pass
    machine = os.uname().machine
    return {"x86_64": "x86_64-linux-gnu", "aarch64": "aarch64-linux-gnu",
            "arm64": "aarch64-linux-gnu"}.get(machine, machine + "-linux-gnu")


def default_source_dirs(snap_root=None):
    """Host multiarch, FreeCAD snap libs, base/other snap libs."""
    triplet = multiarch()
    dirs = []
    for base in ("/usr/lib", "/lib", "/usr/lib64", "/lib64"):
        for candidate in (os.path.join(base, triplet), base):
            if os.path.isdir(candidate) and candidate not in dirs:
                dirs.append(candidate)
    root = snap_root or os.environ.get("SNAP")
    if root:
        for base in (os.path.join(root, "usr/lib"),
                     os.path.join(root, "lib")):
            for candidate in (os.path.join(base, triplet), base):
                if os.path.isdir(candidate) and candidate not in dirs:
                    dirs.append(candidate)
    for pattern in ("/snap/*/kf6/usr/lib/*-linux-gnu*",
                    "/snap/core*/current/lib/" + triplet,
                    "/snap/*/current/usr/lib/*-linux-gnu*"):
        for candidate in sorted(glob.glob(pattern)):
            if root and os.path.realpath(candidate).startswith(
                    os.path.realpath(root) + os.sep):
                continue
            if os.path.isdir(candidate) and candidate not in dirs:
                dirs.append(candidate)
    return dirs


def lib_for_binary(binary):
    return Path(binary).resolve().parent.parent / "lib"


def render_env(binary):
    """Exactly the five keys T-187 allows; never inherit the caller's env."""
    lib = lib_for_binary(binary)
    return {
        "HOME": os.environ.get("HOME", ""),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LD_LIBRARY_PATH": str(lib),
        "QT_QPA_PLATFORM": "offscreen",
        "LIBGL_ALWAYS_SOFTWARE": "1",
    }


def find_library(soname, source_dirs):
    """First real file providing soname; exact name, then soname.*."""
    for directory in source_dirs:
        exact = Path(directory) / soname
        if exact.exists():
            real = exact.resolve()
            if real.is_file():
                return real
        for candidate in sorted(glob.glob(os.path.join(directory, soname + ".*"))):
            path = Path(candidate)
            if path.exists() and path.resolve().is_file():
                return path.resolve()
    return None


def has_library(soname, lib):
    path = Path(lib) / soname
    return path.exists() and path.resolve().is_file()


def purge_denied(lib):
    """Remove host glibc/loader copies that must come from the snap base."""
    lib = Path(lib)
    removed = []
    if not lib.is_dir():
        return removed
    for path in list(lib.iterdir()):
        name = path.name
        if not is_denied(name):
            continue
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
                removed.append(str(path))
                print("REMOVED " + str(path))
        except OSError:
            continue
    return removed


def copy_library(source, soname, lib):
    """Copy the real file (cp -L) and recreate the SONAME symlink."""
    if is_denied(soname, source) or is_denied(Path(source).name, source):
        raise ValueError("refusing to vendor snap-base library: %s" % soname)
    source = Path(source).resolve()
    lib = Path(lib)
    lib.mkdir(parents=True, exist_ok=True)
    target = lib / source.name
    if not target.exists() or target.stat().st_size != source.stat().st_size:
        shutil.copy2(source, target)
    link = lib / soname
    if soname != target.name:
        if link.is_symlink() or link.exists():
            if not link.is_symlink() or os.readlink(link) != target.name:
                if link.is_symlink() or link.is_file():
                    link.unlink()
        if not link.exists():
            os.symlink(target.name, link)
    return {"soname": soname, "source": str(source), "target": str(target),
            "symlink": str(link) if link.exists() else None,
            "bytes": target.stat().st_size}


def _targets(binary, lib):
    targets = [Path(binary)]
    lib = Path(lib)
    if lib.is_dir():
        for path in sorted(lib.iterdir()):
            name = path.name
            if ".so" in name and path.resolve().is_file():
                targets.append(path)
    seen, unique = set(), []
    for path in targets:
        real = path.resolve()
        if real not in seen:
            seen.add(real)
            unique.append(real)
    return unique


def missing_sonames(binary, lib):
    missing = []
    for target in _targets(binary, lib):
        try:
            names = elf.needed(target)
        except elf.ElfError:
            continue
        for name in names:
            if not has_library(name, lib) and name not in missing:
                missing.append(name)
    return missing


def closure_round(binary, lib, source_dirs, candidates=CANDIDATE_SONAMES,
                  seed_candidates=True):
    """Copy every NEEDED soname and the dlopen candidates that are missing.

    Returns {'copied': [...], 'missing': [...], 'candidates': [...]}. One round
    can reveal new NEEDED entries in a copied library; the installer loops.
    """
    copied, unresolved = [], []
    purge_denied(lib)
    wanted = []
    if seed_candidates:
        wanted.extend(candidates)
    for target in _targets(binary, lib):
        try:
            names = elf.needed(target)
        except elf.ElfError:
            continue
        for name in names:
            if name not in wanted:
                wanted.append(name)
    for soname in wanted:
        if is_denied(soname) and soname != "libstdc++.so.6":
            continue
        if has_library(soname, lib):
            continue
        if soname == "libstdc++.so.6":
            source = find_library(soname, [d for d in source_dirs
                                           if "/kf6/" in str(d)])
        else:
            source = find_library(soname, source_dirs)
        if source is not None and is_denied(Path(source).name, source):
            continue
        if source is None:
            if is_denied(soname):
                # Informational only: the snap base provides this one.
                continue
            if soname not in unresolved:
                unresolved.append(soname)
            continue
        record = copy_library(source, soname, lib)
        text = str(source)
        if "/snap/" in text and "/kf6/" not in text and "/freecad/" not in text:
            record["unstable"] = True
            print("WARNING: %s resolved from another snap (%s); marked unstable"
                  % (soname, source))
        copied.append(record)
    return {"copied": copied, "missing": unresolved,
            "candidates": list(candidates)}


def appdata_dir():
    value = os.environ.get("OPTIFEM_APPDATA") or os.environ.get("APPDATA")
    if value:
        return Path(os.path.expanduser(value))
    common = os.environ.get("SNAP_USER_COMMON")
    if common:
        return Path(os.path.expanduser(common))
    snap_common = Path.home() / "snap" / "freecad" / "common"
    if (snap_common / "OptiFEM").is_dir():
        return snap_common
    return Path.home() / ".local" / "share" / "FreeCAD"


def config_path():
    return appdata_dir() / "OptiFEM" / "config" / "paraview.json"


def read_config(path=None):
    path = Path(path) if path else config_path()
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record_config(path, binary, version="unknown", self_contained=False,
                  in_snap=None, libraries=None, rounds=0, env=None,
                  verified_at=None):
    """Merge the T-187 fields into paraview.json without dropping old keys."""
    path = Path(path)
    data = read_config(path)
    data.update({
        "binary": str(binary),
        "version": version or "unknown",
        "installed_by": data.get("installed_by") or "optifem",
        "self_contained": bool(self_contained),
        "in_snap_selftest": in_snap or {"ok": None, "reason": "not run"},
        "libraries": list(libraries or []),
        "env": list(env or ENV_KEYS),
        "rounds": int(rounds),
    })
    if verified_at:
        data["verified_at"] = verified_at
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def in_snap_status(path=None):
    data = read_config(path)
    status = data.get("in_snap_selftest")
    return status if isinstance(status, dict) else None


def _emit(text, stream=None):
    (stream or sys.stdout).write(text + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pv_vendor")
    parser.add_argument("command", choices=(
        "closure", "copy", "env", "missing", "record"))
    parser.add_argument("--binary", default="")
    parser.add_argument("--lib", default="")
    parser.add_argument("--soname", default="")
    parser.add_argument("--source-dir", action="append", default=[])
    parser.add_argument("--json-out", default="")
    parser.add_argument("--path", default="")
    parser.add_argument("--version", default="unknown")
    parser.add_argument("--self-contained", default="0")
    parser.add_argument("--in-snap-ok", default="skip")
    parser.add_argument("--in-snap-reason", default="")
    parser.add_argument("--rounds", default="0")
    parser.add_argument("--libraries-file", default="")
    parser.add_argument("--env-json", default="")
    parser.add_argument("--verified-at", default="")
    parser.add_argument("--in-snap-json", default="")
    args = parser.parse_args(argv)
    sources = args.source_dir or default_source_dirs()

    if args.command == "env":
        _emit(json.dumps(render_env(args.binary)))
        return 0

    if args.command == "missing":
        for name in missing_sonames(args.binary, args.lib):
            _emit("MISSING " + name)
        return 0

    if args.command == "closure":
        result = closure_round(args.binary, args.lib, sources)
        for item in result["copied"]:
            _emit("COPIED %s %s" % (item["soname"], item["source"]))
        for name in result["missing"]:
            _emit("MISSING " + name)
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return 0 if not result["missing"] else 3

    if args.command == "copy":
        source = find_library(args.soname, sources)
        if source is None:
            _emit("MISSING " + args.soname)
            return 3
        item = copy_library(source, args.soname, args.lib)
        _emit("COPIED %s %s" % (item["soname"], item["source"]))
        return 0

    if args.command == "record":
        libraries = []
        if args.libraries_file and Path(args.libraries_file).is_file():
            try:
                payload = json.loads(Path(args.libraries_file).read_text(
                    encoding="utf-8"))
                libraries = payload.get("copied") or payload.get("libraries") or []
            except ValueError:
                libraries = []
        ok = {"1": True, "0": False}.get(args.in_snap_ok, None)
        in_snap = {"ok": ok, "reason": args.in_snap_reason or None,
                   "rounds": int(args.rounds)}
        if args.in_snap_json and Path(args.in_snap_json).is_file():
            try:
                in_snap = json.loads(Path(args.in_snap_json).read_text(
                    encoding="utf-8"))
            except ValueError:
                pass
        env = json.loads(args.env_json) if args.env_json else list(ENV_KEYS)
        record_config(args.path or config_path(), args.binary, args.version,
                      args.self_contained == "1", in_snap, libraries,
                      int(args.rounds), env, args.verified_at or None)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
