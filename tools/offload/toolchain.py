#!/usr/bin/env python3
"""OptiFEM offload toolchain folder: manifest build and verification (T-241).

The FreeCAD 1.1.4 / gmsh 4.13.1 / ccx 2.21 toolchain lives OUTSIDE the slim
runner image, in a folder `optifem-toolchain-<id>` that is mounted read-only
at /opt/toolchain. The folder carries:

  TOOLCHAIN.json    id, versions, build time, file/link counts, the sha256 of
                    MANIFEST.sha256 and LINKS.txt, and the key binaries
  MANIFEST.sha256   `sha256sum` lines of every regular file (sorted)
  LINKS.txt         `<path>\\t<target>` of every symbolic link (sorted)

Commands (stdlib only; the image runs it as /opt/optifem/toolchain.py):

  toolchain.py build  --root DIR --id ID [--versions FILE] [--key name=relpath ...]
  toolchain.py check  --root DIR --expect ID        quick: id + key binaries
  toolchain.py verify --root DIR --expect ID [--full] [--json]

check/verify print ONE line and exit 0 (ok) or 2 (refused: missing, wrong id,
damaged). The runner's entry point (optifem-job) runs `check` before every
run/resume/plan, so a missing, foreign or damaged toolchain is never used.
"""

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

SCHEMA = "optifem/toolchain/v1"
META_FILES = ("TOOLCHAIN.json", "MANIFEST.sha256", "LINKS.txt")
# The binaries checked on every start (sha256 against MANIFEST.sha256).
DEFAULT_KEYS = {"freecadcmd": "freecad/usr/bin/freecadcmd",
                "gmsh": "gmsh/bin/gmsh",
                "ccx": "ccx/bin/ccx"}
MOUNT = "/opt/toolchain"
PREFIX = "optifem-job: refused: "


class ToolchainError(Exception):
    """A refusal with one clear line."""


def sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def walk(root):
    """(files, links): sorted relative POSIX paths of the regular files and
    the symbolic links below root, without the meta files at the top."""
    root = Path(root)
    files, links = [], []
    for base, dirs, names in os.walk(str(root)):
        base_path = Path(base)
        keep = []
        for name in dirs:
            path = base_path / name
            if path.is_symlink():
                links.append(path.relative_to(root).as_posix())
            else:
                keep.append(name)
        dirs[:] = sorted(keep)
        for name in names:
            path = base_path / name
            relative = path.relative_to(root).as_posix()
            if base_path == root and name in META_FILES:
                continue
            if path.is_symlink():
                links.append(relative)
            elif path.is_file():
                files.append(relative)
    return sorted(files), sorted(links)


def manifest_lines(root, files):
    return ["%s  %s" % (sha256_file(Path(root) / name), name) for name in files]


def read_manifest(text):
    """{relpath: sha256} of MANIFEST.sha256 text."""
    entries = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        digest, sep, name = line.partition("  ")
        if not sep or len(digest) != 64:
            raise ToolchainError("MANIFEST.sha256 has a bad line: %r" % line[:120])
        entries[name] = digest
    return entries


def read_links(text):
    links = {}
    for line in text.splitlines():
        if line.strip():
            name, _sep, target = line.partition("\t")
            links[name] = target
    return links


def build(root, toolchain_id, versions=None, keys=None, now=None, extra=None):
    """Write MANIFEST.sha256, LINKS.txt and TOOLCHAIN.json into root; returns
    the TOOLCHAIN.json dict."""
    root = Path(root)
    keys = dict(keys or DEFAULT_KEYS)
    files, links = walk(root)
    lines = manifest_lines(root, files)
    manifest = ("\n".join(lines) + "\n").encode("utf-8") if lines else b""
    link_text = "".join("%s\t%s\n" % (name, os.readlink(str(root / name)))
                        for name in links).encode("utf-8")
    entries = read_manifest(manifest.decode("utf-8"))
    key_info = {}
    for name, relative in sorted(keys.items()):
        if relative not in entries:
            raise ToolchainError("key binary %s (%s) is not a regular file in %s"
                                 % (name, relative, root))
        key_info[name] = {"path": relative, "sha256": entries[relative]}
    total = sum((root / name).stat().st_size for name in files)
    info = {"schema": SCHEMA, "id": toolchain_id,
            "name": "optifem-toolchain-%s" % toolchain_id,
            "built_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime(time.time() if now is None else now)),
            "file_count": len(files), "link_count": len(links), "bytes": total,
            "manifest_sha256": sha256_bytes(manifest),
            "links_sha256": sha256_bytes(link_text), "keys": key_info,
            "mount": MOUNT}
    if versions:
        info["versions"] = versions
    if extra:
        info.update(extra)
    (root / "MANIFEST.sha256").write_bytes(manifest)
    (root / "LINKS.txt").write_bytes(link_text)
    (root / "TOOLCHAIN.json").write_text(json.dumps(info, indent=2, sort_keys=True) + "\n",
                                         encoding="utf-8")
    return info


def _load_info(root, expect):
    root = Path(root)
    if not root.is_dir():
        raise ToolchainError("no toolchain at %s (mount optifem-toolchain-%s read-only: "
                             "-v <folder>:%s:ro)" % (root, expect or "<id>", MOUNT))
    path = root / "TOOLCHAIN.json"
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise ToolchainError("no toolchain at %s: TOOLCHAIN.json is missing (mount "
                             "optifem-toolchain-%s read-only: -v <folder>:%s:ro)"
                             % (root, expect or "<id>", MOUNT))
    except ValueError:
        raise ToolchainError("toolchain at %s is damaged: TOOLCHAIN.json is not JSON"
                             % root)
    if not isinstance(info, dict) or info.get("schema") != SCHEMA:
        raise ToolchainError("toolchain at %s is damaged: TOOLCHAIN.json has no %s schema"
                             % (root, SCHEMA))
    if expect and info.get("id") != expect:
        raise ToolchainError("toolchain at %s is %s, this image needs %s"
                             % (root, info.get("id"), expect))
    return info


def _manifest(root, info):
    root = Path(root)
    try:
        data = (root / "MANIFEST.sha256").read_bytes()
    except OSError:
        raise ToolchainError("toolchain at %s is damaged: MANIFEST.sha256 is missing" % root)
    if sha256_bytes(data) != info.get("manifest_sha256"):
        raise ToolchainError("toolchain at %s is damaged: MANIFEST.sha256 does not match "
                             "TOOLCHAIN.json" % root)
    return read_manifest(data.decode("utf-8", "replace"))


def check(root, expect):
    """Quick check: id, the manifest's own sha256 and the key binaries."""
    info = _load_info(root, expect)
    entries = _manifest(root, info)
    root = Path(root)
    for name, key in sorted((info.get("keys") or {}).items()):
        relative = key.get("path")
        path = root / relative
        if not path.is_file():
            raise ToolchainError("toolchain at %s is damaged: %s (%s) is missing"
                                 % (root, relative, name))
        got = sha256_file(path)
        if got != entries.get(relative) or got != key.get("sha256"):
            raise ToolchainError("toolchain at %s is damaged: %s (%s) sha256 differs from "
                                 "MANIFEST.sha256 (run optifem-job verify-toolchain --full)"
                                 % (root, relative, name))
    if not info.get("keys"):
        raise ToolchainError("toolchain at %s is damaged: TOOLCHAIN.json lists no key "
                             "binaries" % root)
    return info


def verify(root, expect, full=False):
    """{id, files, links, full}; full: every file of the manifest, no file
    missing or extra, every link target as recorded."""
    info = check(root, expect)
    root = Path(root)
    summary = {"id": info["id"], "full": bool(full), "files": len(info.get("keys") or {}),
               "links": 0}
    if not full:
        return summary
    entries = _manifest(root, info)
    try:
        link_data = (root / "LINKS.txt").read_bytes()
    except OSError:
        raise ToolchainError("toolchain at %s is damaged: LINKS.txt is missing" % root)
    if sha256_bytes(link_data) != info.get("links_sha256"):
        raise ToolchainError("toolchain at %s is damaged: LINKS.txt does not match "
                             "TOOLCHAIN.json" % root)
    links = read_links(link_data.decode("utf-8", "replace"))
    files, found_links = walk(root)
    missing = sorted(set(entries) - set(files))
    extra = sorted(set(files) - set(entries))
    if missing:
        raise ToolchainError("toolchain at %s is damaged: %d file(s) missing, e.g. %s"
                             % (root, len(missing), missing[0]))
    if extra:
        raise ToolchainError("toolchain at %s is damaged: %d file(s) not in the manifest, "
                             "e.g. %s" % (root, len(extra), extra[0]))
    if len(entries) != int(info.get("file_count") or -1):
        raise ToolchainError("toolchain at %s is damaged: %d files, TOOLCHAIN.json says %s"
                             % (root, len(entries), info.get("file_count")))
    for name in files:
        if sha256_file(root / name) != entries[name]:
            raise ToolchainError("toolchain at %s is damaged: %s sha256 differs from "
                                 "MANIFEST.sha256" % (root, name))
    if sorted(found_links) != sorted(links):
        diff = sorted(set(found_links) ^ set(links))
        raise ToolchainError("toolchain at %s is damaged: links differ from LINKS.txt, "
                             "e.g. %s" % (root, diff[0] if diff else "?"))
    for name, target in links.items():
        if os.readlink(str(root / name)) != target:
            raise ToolchainError("toolchain at %s is damaged: link %s points elsewhere"
                                 % (root, name))
    summary.update(files=len(files), links=len(links))
    return summary


def _keys(values):
    keys = {}
    for item in values or []:
        name, _sep, relative = item.partition("=")
        keys[name] = relative
    return keys or None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="toolchain.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--root", required=True)
    b.add_argument("--id", required=True)
    b.add_argument("--versions", default=None)
    b.add_argument("--key", action="append", default=None)
    for name in ("check", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--root", default=MOUNT)
        p.add_argument("--expect", default=None)
        p.add_argument("--expect-file", default=None)
        p.add_argument("--json", action="store_true")
        if name == "verify":
            p.add_argument("--full", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "build":
        versions = None
        if args.versions:
            versions = json.loads(Path(args.versions).read_text(encoding="utf-8"))
        info = build(args.root, args.id, versions=versions, keys=_keys(args.key))
        print("toolchain %s: %d files, %d links, %d bytes, manifest %s"
              % (info["id"], info["file_count"], info["link_count"], info["bytes"],
                 info["manifest_sha256"]))
        return 0
    expect = args.expect
    if not expect and args.expect_file:
        try:
            expect = Path(args.expect_file).read_text(encoding="utf-8").strip()
        except OSError:
            expect = None
    started = time.time()
    try:
        if args.command == "check":
            info = check(args.root, expect)
            result = {"ok": True, "id": info["id"], "full": False,
                      "files": len(info.get("keys") or {})}
        else:
            result = dict(verify(args.root, expect, full=args.full), ok=True)
    except ToolchainError as exc:
        result = {"ok": False, "line": PREFIX + str(exc)}
    except OSError as exc:
        result = {"ok": False, "line": PREFIX + "toolchain at %s cannot be read: %s"
                  % (args.root, exc)}
    result["seconds"] = round(time.time() - started, 2)
    if result["ok"]:
        result["line"] = ("toolchain %s ok (%s%d files verified%s)"
                          % (result["id"], "full: " if result.get("full") else
                             "key binaries: ", result["files"],
                             ", %d links" % result["links"] if result.get("full") else ""))
    if args.json:
        print(json.dumps(result, sort_keys=True))
    elif result["ok"]:
        print(result["line"])
    else:
        print(result["line"], file=sys.stderr)
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
