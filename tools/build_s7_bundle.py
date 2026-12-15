#!/usr/bin/env python3
"""Build the S7 bundle from an explicit allowlist manifest."""

import argparse
import fnmatch
import hashlib
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tools" / "bundle_manifest.txt"


def patterns(path=MANIFEST):
    out = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def matches(relative, pattern):
    if pattern.endswith("/**"):
        return relative == pattern[:-3] or relative.startswith(pattern[:-2])
    return fnmatch.fnmatch(relative, pattern)


# Archive-root names that live under tools/bundle/ in the repo.
MAPPING = {
    "run-s7.sh": "tools/bundle/run-s7.sh",
    "install-s7.sh": "tools/bundle/install-s7.sh",
    "uninstall-s7.sh": "tools/bundle/uninstall-s7.sh",
    "RUN-S7.md": "tools/bundle/RUN-S7.md",
}


def selected_files(root, manifest=MANIFEST):
    pats = patterns(manifest)
    chosen = []
    names = set()
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if "__pycache__" in relative or relative.endswith(".pyc"):
            continue
        if any(matches(relative, pattern) for pattern in pats):
            chosen.append((path, relative))
            names.add(relative)
    for target, source in MAPPING.items():
        if target in names:
            continue
        if not any(matches(target, pattern) for pattern in pats):
            continue
        source_path = Path(root) / source
        if not source_path.is_file():
            continue
        chosen.append((source_path, target))
        names.add(target)
    missing = [p for p in pats if not any(matches(name, p) for name in names)]
    return chosen, missing


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "dist" / "optifem-s7-v3.zip"))
    parser.add_argument("--stage", default=str(ROOT / "dist" / "stage-s7" / "optifem-s7"))
    args = parser.parse_args(argv)

    files, missing = selected_files(ROOT)
    if missing:
        print("FAIL manifest patterns matched nothing: %s" % ", ".join(missing))
        return 1
    stage = Path(args.stage)
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    for path, relative in files:
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)

    sums = []
    for path in sorted(stage.rglob("*")):
        if path.is_file():
            sums.append("%s  %s" % (hashlib.sha256(path.read_bytes()).hexdigest(),
                                    path.relative_to(stage).as_posix()))
    (stage / "SHA256SUMS").write_text("\n".join(sums) + "\n")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(stage.rglob("*")):
            if not path.is_file():
                continue
            arc = "optifem-s7/" + path.relative_to(stage).as_posix()
            info = zipfile.ZipInfo(arc)
            info.date_time = (2026, 10, 30, 0, 0, 0)
            mode = 0o755 if (path.stat().st_mode & 0o111) or path.suffix == ".sh" else 0o644
            info.external_attr = mode << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, path.read_bytes())
    data = out.read_bytes()
    count = len([n for n in zipfile.ZipFile(out).namelist() if not n.endswith("/")])
    print("BUILT %s bytes=%d files=%d sha256=%s"
          % (out, len(data), count, hashlib.sha256(data).hexdigest()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
