#!/usr/bin/env python3
"""Build the operator release archive (dist/optifem-v1.zip): runtime only."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "tools" / "release"

ALLOW = [
    "Mod/OptiFEM/Init.py", "Mod/OptiFEM/InitGui.py", "Mod/OptiFEM/LICENSE",
    "Mod/OptiFEM/__init__.py", "Mod/OptiFEM/package.xml", "Mod/OptiFEM/worker.py",
    "Mod/OptiFEM/cli/**", "Mod/OptiFEM/commands/**", "Mod/OptiFEM/core/**",
    "Mod/OptiFEM/gui/**",
    "Mod/OptiFEM/libs/**",
    "Mod/OptiFEM/resources/**", "Mod/OptiFEM/ui/**",
    "run_study.py", "worker.py", "runner/optifem-run", "runner/childcmd.py",
    "runner/optifem-host", "tools/compile_latex.py", "tools/optifem-doctor.py",
    "tools/offload/**",
    "requirements.lock",
    "install.sh", "uninstall.sh", "README.md", "RUN.md",
]
REQUIRED = [
    "Mod/OptiFEM/package.xml", "Mod/OptiFEM/Init.py", "Mod/OptiFEM/InitGui.py",
    "Mod/OptiFEM/__init__.py", "Mod/OptiFEM/worker.py", "run_study.py",
    "worker.py", "runner/optifem-run", "runner/childcmd.py",
    "runner/optifem-host", "Mod/OptiFEM/cli/optifem-run",
    "Mod/OptiFEM/cli/run_study.py", "Mod/OptiFEM/cli/childcmd.py",
    "tools/compile_latex.py", "tools/optifem-doctor.py",
    "requirements.lock", "install.sh", "uninstall.sh", "README.md", "RUN.md",
]
FORBIDDEN = re.compile(
    r"(^|/)(tests|reports|dist|fixtures|study_medium)(/|$)"
    r"|__pycache__|\.pyc$|T-0\d\d|optifem-s[1-6]")
ABS_PATH = re.compile(r"(/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:\\\\)")


def matches(relative, pattern):
    if pattern.endswith("/**"):
        return relative == pattern[:-3] or relative.startswith(pattern[:-2])
    return relative == pattern


def collect():
    chosen = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(ROOT).as_posix()
        if "__pycache__" in relative or relative.endswith(".pyc"):
            continue
        if relative.startswith("Mod/OptiFEM/") and relative.endswith("/result.json"):
            continue
        if any(matches(relative, pattern) for pattern in ALLOW):
            chosen.append((path, relative))
    # release-side files live under tools/release and map to the archive root
    for name in ("install.sh", "uninstall.sh", "README.md", "requirements.lock"):
        source = RELEASE / name
        if source.is_file():
            chosen.append((source, name))
    return chosen


def check_release(out, report=None):
    """Verify SHA256SUMS, the artifact and the report package block agree."""
    out = Path(out)
    sums = out.parent / "SHA256SUMS"
    data = out.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if not sums.is_file():
        raise SystemExit("FAIL missing %s" % sums)
    lines = [line.strip() for line in sums.read_text().splitlines() if line.strip()]
    if not lines:
        raise SystemExit("FAIL empty %s" % sums)
    parts = lines[0].split(None, 1)
    recorded = parts[0]
    listed_path = parts[1] if len(parts) > 1 else ""
    if recorded != sha:
        raise SystemExit("FAIL SHA256SUMS hash %s != artifact %s" % (recorded, sha))
    if listed_path and Path(listed_path).name != out.name:
        raise SystemExit("FAIL SHA256SUMS names %s, artifact is %s"
                         % (listed_path, out.name))
    cwd = out.parent if listed_path and Path(listed_path).is_absolute() else ROOT
    checked = subprocess.run(["sha256sum", "-c", str(sums)], cwd=str(cwd),
                             capture_output=True, text=True)
    if checked.returncode != 0:
        raise SystemExit("FAIL sha256sum -c: %s"
                         % (checked.stderr or checked.stdout).strip())
    if report:
        payload = json.loads(Path(report).read_text(encoding="utf-8"))
        package = payload.get("package") or {}
        if package.get("sha256") != sha:
            raise SystemExit("FAIL report package.sha256 %s != artifact %s"
                             % (package.get("sha256"), sha))
        if int(package.get("bytes", -1)) != len(data):
            raise SystemExit("FAIL report package.bytes %s != %d"
                             % (package.get("bytes"), len(data)))
        files = len([n for n in zipfile.ZipFile(out).namelist() if not n.endswith("/")])
        if int(package.get("files", -1)) != files:
            raise SystemExit("FAIL report package.files %s != %d"
                             % (package.get("files"), files))
    print("CHECK OK %s" % out)
    return sha


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "dist" / "optifem-v1.zip"))
    parser.add_argument("--stage", default=str(ROOT / "dist" / "stage-release" / "optifem"))
    parser.add_argument("--check", action="store_true",
                        help="verify an existing artifact instead of building")
    parser.add_argument("--report", default=None,
                        help="report JSON whose package block must match")
    args = parser.parse_args(argv)
    if args.check:
        try:
            check_release(args.out, args.report)
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0

    chosen = collect()
    names = [relative for _path, relative in chosen]
    problems = []
    for required in REQUIRED:
        if required not in names:
            problems.append("missing required file: %s" % required)
    for relative in names:
        if FORBIDDEN.search(relative):
            problems.append("forbidden path in archive: %s" % relative)
        path = dict((rel, p) for p, rel in chosen)[relative]
        if path.suffix in (".py", ".md", ".sh", ".xml", ".svg", ".txt"):
            text = path.read_text(errors="replace")
            match = ABS_PATH.search(text)
            if match:
                problems.append("absolute machine path in %s: %s" % (relative, match.group(1)))
    if problems:
        for problem in problems:
            print("FAIL " + problem)
        return 1

    stage = Path(args.stage)
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    for path, relative in chosen:
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    sums = []
    for path in sorted(stage.rglob("*")):
        if path.is_file():
            sums.append("%s  %s" % (hashlib.sha256(path.read_bytes()).hexdigest(),
                                    path.relative_to(stage).as_posix()))
    stage.joinpath("SHA256SUMS").write_text("\n".join(sums) + "\n")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(stage.rglob("*")):
            if not path.is_file():
                continue
            arc = "optifem-v1/" + path.relative_to(stage).as_posix()
            info = zipfile.ZipInfo(arc)
            info.date_time = (2026, 10, 30, 0, 0, 0)
            executable = path.suffix == ".sh" or path.name == "optifem-run"
            info.external_attr = (0o755 if executable else 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, path.read_bytes())

    data = out.read_bytes()
    listed = [n for n in zipfile.ZipFile(out).namelist() if not n.endswith("/")]
    print("ARCHIVE %s" % out)
    print("BYTES %d" % len(data))
    print("FILES %d" % len(listed))
    sha = hashlib.sha256(data).hexdigest()
    (out.parent / "SHA256SUMS").write_text("%s  %s\n" % (sha, out),
                                           encoding="utf-8")
    print("SHA256 %s" % sha)
    if args.report:
        try:
            check_release(out, args.report)
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
            return 1
    for name in listed:
        print("  " + name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
