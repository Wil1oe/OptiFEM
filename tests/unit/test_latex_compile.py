"""S7h: multi-pass LaTeX compile pipeline (tools/compile_latex.py)."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import latex_compile  # noqa: E402

CLI = ROOT / "tools" / "compile_latex.py"
HAS_PDFLATEX = latex_compile._which("pdflatex") is not None
HAS_BIBER = latex_compile._which("biber") is not None

DOC = r"""\documentclass{article}
\begin{document}
\section{Intro}\label{sec:intro}
See Section~\ref{sec:result}.
\section{Result}\label{sec:result}
Done.
\end{document}
"""

BAD = r"""\documentclass{article}
\begin{document}
\input{definitely-missing-file}
\end{document}
"""

BIB = r"""\documentclass{article}
\usepackage{biblatex}
\addbibresource{refs.bib}
\begin{document}
Cite~\cite{key}.
\printbibliography
\end{document}
"""


class CompileCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def tex(self, name, body):
        path = self.dir / name
        path.write_text(body)
        return path


@unittest.skipUnless(HAS_PDFLATEX, "pdflatex not available")
class TestCompile(CompileCase):
    def test_two_pass_cross_reference_and_pages(self):
        tex = self.tex("doc.tex", DOC)
        out = self.dir / "doc.pdf"
        result = latex_compile.compile_tex(tex, out=out)
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(result["passes"], 2)
        self.assertTrue(out.is_file())
        self.assertGreaterEqual(latex_compile.pdf_pages(out), 1)
        tail = " ".join(result["log_tail"])
        self.assertNotIn("Rerun to get cross-references right", tail)

    def test_cli_compiles_and_writes_pdf(self):
        tex = self.tex("cli.tex", DOC)
        out = self.dir / "cli.pdf"
        proc = subprocess.run([sys.executable, str(CLI), "--tex", str(tex),
                               "-o", str(out)],
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertTrue(out.is_file())
        self.assertIn("pages", proc.stdout)

    def test_final_pass_failure_emits_log_tail(self):
        tex = self.tex("bad.tex", BAD)
        result = latex_compile.compile_tex(tex, out=self.dir / "bad.pdf")
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["log_tail"], result)
        self.assertIn("final pass", result["error"])

    def test_cli_failure_exit_code(self):
        tex = self.tex("bad2.tex", BAD)
        proc = subprocess.run([sys.executable, str(CLI), "--tex", str(tex),
                               "-o", str(self.dir / "bad2.pdf")],
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 1, proc.stderr[-2000:])
        self.assertTrue(proc.stderr.strip(), "expected a log tail on stderr")


@unittest.skipUnless(HAS_PDFLATEX and HAS_BIBER, "pdflatex+biber not available")
class TestBibliography(CompileCase):
    def test_biber_runs_between_passes(self):
        (self.dir / "refs.bib").write_text(
            "@article{key, author={A. Author}, title={T}, journal={J}, year={2020}}\n")
        tex = self.tex("bib.tex", BIB)
        result = latex_compile.compile_tex(tex, out=self.dir / "bib.pdf")
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(result["passes"], 3)


class TestStructuredErrors(CompileCase):
    def test_engine_missing(self):
        tex = self.tex("doc.tex", DOC)
        with mock.patch.object(latex_compile, "_which",
                               side_effect=lambda name: None):
            with self.assertRaises(latex_compile.CompileError) as caught:
                latex_compile.compile_tex(tex, out=self.dir / "x.pdf")
        self.assertEqual(caught.exception.code, 3)
        self.assertIn("not found", str(caught.exception))
        self.assertIn("TeX Live", str(caught.exception))

    def test_biber_missing_with_bibliography(self):
        (self.dir / "refs.bib").write_text("@article{key, title={T}, year={2020}}\n")
        tex = self.tex("bib.tex", BIB)

        def which(name):
            return "/usr/bin/pdflatex" if name == "pdflatex" else None

        with mock.patch.object(latex_compile, "_which", side_effect=which):
            with self.assertRaises(latex_compile.CompileError) as caught:
                latex_compile.compile_tex(tex, out=self.dir / "x.pdf")
        self.assertEqual(caught.exception.code, 4)
        self.assertIn("biber unavailable", str(caught.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
