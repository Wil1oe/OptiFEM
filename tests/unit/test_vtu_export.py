"""T-135: VTU export must carry real FEA fields (G-020)."""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import vtk_export


MSH = """$MeshFormat
2.2 0 8
$EndMeshFormat
$Nodes
8
1 0 0 0
2 1 0 0
3 1 1 0
4 0 1 0
5 0 0 1
6 1 0 1
7 1 1 1
8 0 1 1
$EndNodes
$Elements
1
%(element)s
$EndElements
"""

FRD = """-4  DISP        4    1
-5  D1          1    2    1    0
-5  D2          1    2    2    0
-5  D3          1    2    3    0
-5  ALL         1    2    0    0
-1  %(node_a)d  0.300000  0.400000  0.000000
-1  %(node_b)d  0.000000  0.000000  1.000000
-3
-4  STRESS      6    1
-5  SXX         1    4    1    1
-5  SYY         1    4    2    2
-5  SZZ         1    4    3    3
-5  SXY         1    4    1    2
-5  SYZ         1    4    2    3
-5  SZX         1    4    3    1
-1  %(node_a)d  100.000  0.000000  0.000000  0.000000  0.000000  0.000000
-1  %(node_b)d  0.000000  200.000  0.000000  0.000000  0.000000  0.000000
-3
"""


def part(path, element_id):
    body = MSH % {"element": "%d 5 2 0 0 %s" % (element_id, " ".join(str(n) for n in range(1, 9)))}
    path.write_text(body, encoding="utf-8")
    return path


class TestVtuExport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vtu-"))

    def test_merged_parts_produce_real_ranges(self):
        first = part(self.tmp / "Tube.msh", 1)
        second = part(self.tmp / "Plug.msh", 2)
        # Merged node ids: part 1 keeps 1-8, part 2 becomes 9-16.
        frd = self.tmp / "job.frd"
        frd.write_text(FRD % {"node_a": 3, "node_b": 10}, encoding="utf-8")
        out = self.tmp / "optimum.vtu"
        meta = vtk_export.write_vtu([first, second], frd, out)
        self.assertEqual(meta["points"], 16)
        self.assertEqual(meta["cells"], 2)
        ranges = meta["scalar_range"]
        self.assertEqual(ranges["displacement_magnitude"], [0.0, 1.0])
        self.assertEqual(ranges["von_mises_stress"], [0.0, 200.0])
        ok, problems = vtk_export.validate_vtu(out)
        self.assertTrue(ok, problems)
        root = ElementTree.parse(str(out)).getroot()
        values = {}
        for array in root.iter("DataArray"):
            text = (array.text or "").split()
            if array.get("Name") == "displacement_magnitude":
                values["magnitude"] = [float(v) for v in text]
            elif array.get("Name") == "von_mises_stress":
                values["stress"] = [float(v) for v in text]
        self.assertEqual(len(values["magnitude"]), 16)
        self.assertAlmostEqual(max(values["magnitude"]), 1.0, places=12)
        self.assertAlmostEqual(max(values["stress"]), 200.0, places=9)
        self.assertGreater(max(values["magnitude"]), 0.0)

    def test_single_mesh_path_still_supported(self):
        single = part(self.tmp / "only.msh", 1)
        frd = self.tmp / "job.frd"
        frd.write_text(FRD % {"node_a": 3, "node_b": 8}, encoding="utf-8")
        out = self.tmp / "one.vtu"
        meta = vtk_export.write_vtu(single, frd, out)
        self.assertEqual(meta["points"], 8)
        self.assertEqual(meta["scalar_range"]["von_mises_stress"], [0.0, 200.0])


if __name__ == "__main__":
    unittest.main()
