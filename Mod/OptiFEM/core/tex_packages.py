"""Report-template package scan and tlmgr mapping (T-188).

The vendored TinyTeX base may lack packages the report template loads. Scan
the template, map LaTeX package names to tlmgr names, and let install.sh prove
a minimal document compiles before it reports PDF available.
"""

import argparse
import json
import re
import sys
from pathlib import Path

PACKAGE_RE = re.compile(r"\\(?:usepackage|RequirePackage)(?:\[[^\]]*\])?\{([^}]*)\}")

TLMGR_MAP = {
    "graphicx": "graphics",
    "longtable": "tools",
    "array": "tools",
    "tabularx": "tools",
    "booktabs": "booktabs",
    "geometry": "geometry",
    "hyperref": "hyperref",
    "xcolor": "xcolor",
    "amsmath": "amsmath",
    "amssymb": "amsfonts",
    "fontenc": "tools",
    "inputenc": "tools",
    "textcomp": "tools",
    "lmodern": "lm",
    "microtype": "microtype",
    "fancyhdr": "fancyhdr",
    "titlesec": "titlesec",
    "enumitem": "enumitem",
    "caption": "caption",
    "subcaption": "caption",
    "float": "float",
    "placeins": "placeins",
    "siunitx": "siunitx",
    "booktabs": "booktabs",
    "tcolorbox": "tcolorbox",
    "pgfplots": "pgfplots",
}


def scan(text):
    """Unique package names from \\usepackage/\\RequirePackage, no options."""
    text = re.sub(r"(?<!\\)%[^\n]*", "", text or "")
    names = []
    for match in PACKAGE_RE.finditer(text or ""):
        for name in match.group(1).split(","):
            name = name.strip()
            if not name:
                continue
            if name.endswith(".sty"):
                name = name[:-4]
            if name not in names:
                names.append(name)
    return names


def scan_file(path):
    return scan(Path(path).read_text(encoding="utf-8", errors="replace"))


def tlmgr_name(package):
    return TLMGR_MAP.get(package, package)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tex_packages")
    parser.add_argument("command", choices=("scan", "map"))
    parser.add_argument("--template", default="")
    parser.add_argument("--package", default="")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)
    if args.command == "scan":
        if not args.template:
            parser.error("scan needs --template")
        names = scan_file(args.template)
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps({"packages": names}, indent=2) + "\n",
                encoding="utf-8")
        for name in names:
            print(name)
        return 0
    if args.command == "map":
        print(tlmgr_name(args.package))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
