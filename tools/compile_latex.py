#!/usr/bin/env python3
"""Compile a LaTeX document with the OptiFEM pipeline (temp dir, multi-pass, biber).

Usage:
    python3 tools/compile_latex.py report.tex -o report.pdf [--engine pdflatex]
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Mod"))

from OptiFEM.core import latex_compile  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compile a LaTeX document")
    parser.add_argument("--tex", required=True, help="path to the .tex file")
    parser.add_argument("--out", "-o", default=None, help="output PDF path")
    parser.add_argument("--engine", choices=latex_compile.ENGINES,
                        default="pdflatex")
    parser.add_argument("--bib", default=None,
                        help="force biber/bibtex when a bibliography is present")
    parser.add_argument("--passes", type=int, default=None,
                        help="override the number of engine passes (2-3 typical)")
    args = parser.parse_args(argv)
    try:
        result = latex_compile.compile_tex(args.tex, out=args.out,
                                           engine=args.engine, bib=args.bib,
                                           passes=args.passes)
    except latex_compile.CompileError as exc:
        print("compile_latex: %s" % exc, file=sys.stderr)
        for line in exc.log_tail:
            print(line, file=sys.stderr)
        return exc.code
    if not result["ok"]:
        print("compile_latex: %s" % result.get("error"), file=sys.stderr)
        for line in result.get("log_tail") or []:
            print(line, file=sys.stderr)
        return result.get("code", 1)
    print("OK: %s (%s pages, %s passes, assets %s)"
          % (result["pdf"], result.get("pages"), result.get("passes"),
             len(result.get("assets") or [])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
