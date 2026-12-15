#!/usr/bin/env python3
"""Bundle completeness guard: every repo file the tests open must ship.

Scans tests/ for ROOT-relative path references. A reference that exists in the
repo must exist in the archive (a directory needs at least one entry). Paths
that do not exist in the repo are runtime-generated and are reported as
dynamic, not as failures. Also enforces the bash shebang / 0755 rule for every
operator script.
"""

import argparse
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH_RE = re.compile(r'ROOT((?:\s*/\s*"[^"]+")+)')
QUOTED_RE = re.compile(r'"([^"]+)"')
OPERATOR_SCRIPTS = ("run-s7.sh", "install-s7.sh", "uninstall-s7.sh", "runner/optifem-run")
# Build outputs and local test artifacts are deliberately not shipped.
EXCLUDED = ("dist", ".git", "media", "archive", "reports",
            "s1-results-testbox", "s2-results")
REQUIRED = ("run-s7.sh", "install-s7.sh", "uninstall-s7.sh", "RUN-S7.md",
            "tests/run_tests.py", "Mod/OptiFEM/package.xml",
            "schemas/report.schema.json")


def referenced_paths(root):
    paths = set()
    for test in sorted((Path(root) / "tests").rglob("*.py")):
        try:
            text = test.read_text(errors="replace")
        except OSError:
            continue
        for match in PATH_RE.finditer(text):
            parts = QUOTED_RE.findall(match.group(1))
            if not parts or "{" in "".join(parts) or "$" in "".join(parts):
                continue
            paths.add("/".join(parts))
    return sorted(paths)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", required=True)
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)

    archive = Path(args.zip)
    with zipfile.ZipFile(archive) as bundle:
        infos = {info.filename: info for info in bundle.infolist() if not info.is_dir()}
        payloads = {name: bundle.read(name) for name, info in infos.items()}
    prefix = next((name.split("/", 1)[0] for name in infos if "/" in name), "")
    names = {name[len(prefix) + 1:] for name in infos if name.startswith(prefix + "/")}
    problems, dynamic, checked = [], [], 0

    for relative in referenced_paths(args.root):
        top = relative.split("/", 1)[0]
        if top in EXCLUDED:
            dynamic.append(relative)
            continue
        repo_path = Path(args.root) / relative
        if repo_path.is_dir():
            if not any(name == relative or name.startswith(relative + "/") for name in names):
                problems.append("missing referenced directory: %s" % relative)
            checked += 1
        elif repo_path.exists():
            checked += 1
            if relative not in names:
                problems.append("missing referenced file: %s" % relative)
        else:
            dynamic.append(relative)

    for script in OPERATOR_SCRIPTS:
        key = (prefix + "/" + script) if prefix else script
        info = infos.get(key)
        relative = key[len(prefix) + 1:] if prefix else key
        if info is None:
            problems.append("missing operator script: %s" % script)
            continue
        mode = (info.external_attr >> 16) & 0o777
        if mode != 0o755:
            problems.append("%s mode is %o, expected 755" % (script, mode))
        body = payloads[key].decode("utf-8", "replace")
        first = body.splitlines()[0] if body else ""
        if first not in ("#!/usr/bin/env bash", "#!/bin/bash"):
            problems.append("%s shebang is %r" % (script, first))

    # Scope guard: the archive must be manifest-only, no historical extras.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "build_s7_bundle", Path(args.root) / "tools" / "build_s7_bundle.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    allow = builder.patterns()
    for relative in sorted(names):
        if relative == "SHA256SUMS":
            continue
        if not any(builder.matches(relative, pattern) for pattern in allow):
            problems.append("unlisted file in bundle: %s" % relative)
    for required in REQUIRED:
        if required not in names:
            problems.append("missing required file: %s" % required)

    for problem in problems:
        print("FAIL " + problem)
    if dynamic:
        print("dynamic (runtime-generated, not shipped): %s" % ", ".join(dynamic))
    print("bundle: %s (%d files, prefix %r), checked=%d, problems=%d"
          % (archive, len(names), prefix, checked, len(problems)))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
