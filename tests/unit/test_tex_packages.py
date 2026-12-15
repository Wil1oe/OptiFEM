"""T-188: report-template package scan and tlmgr mapping."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import tex_packages


class TestScan(unittest.TestCase):
    def test_options_and_comma_lists(self):
        text = ("\\usepackage[margin=18mm]{geometry}\n"
                "\\RequirePackage{amsmath,amssymb}\n"
                "\\usepackage{foo.sty}\n"
                "% \\usepackage{commented}\n")
        self.assertEqual(tex_packages.scan(text),
                         ["geometry", "amsmath", "amssymb", "foo"])

    def test_report_template_packages(self):
        names = tex_packages.scan_file(ROOT / "Mod" / "OptiFEM"
                                       / "resources" / "report_template.tex")
        for expected in ("geometry", "graphicx", "booktabs", "longtable",
                         "array", "hyperref"):
            self.assertIn(expected, names)

    def test_tlmgr_mapping(self):
        self.assertEqual(tex_packages.tlmgr_name("graphicx"), "graphics")
        self.assertEqual(tex_packages.tlmgr_name("longtable"), "tools")
        self.assertEqual(tex_packages.tlmgr_name("hyperref"), "hyperref")
        self.assertEqual(tex_packages.tlmgr_name("mystery"), "mystery")


if __name__ == "__main__":
    unittest.main()
