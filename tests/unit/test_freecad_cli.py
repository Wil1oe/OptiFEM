"""T-140: FreeCAD CLI selection order and OPTIFEM_FREECAD override."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import runner


class TestFreecadCli(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("OPTIFEM_FREECAD", None)

    def tearDown(self):
        self.env.stop()

    def which(self, table):
        def fake(name):
            return table.get(name)
        return mock.patch.object(runner.shutil, "which", side_effect=fake)

    def test_snap_entry_point_wins(self):
        table = {"freecad.cmd": "/snap/bin/freecad.cmd",
                 "freecadcmd": "/usr/bin/freecadcmd",
                 "FreeCADCmd": "/usr/bin/FreeCADCmd"}
        with self.which(table):
            self.assertEqual(runner.cli_command(),
                             ["/snap/bin/freecad.cmd", "-c"])
            self.assertEqual(runner.cli_path(), "/snap/bin/freecad.cmd")

    def test_falls_back_to_freecadcmd(self):
        table = {"freecadcmd": "/usr/bin/freecadcmd",
                 "FreeCADCmd": "/usr/bin/FreeCADCmd"}
        with self.which(table):
            self.assertEqual(runner.cli_command(), ["/usr/bin/freecadcmd", "-c"])

    def test_falls_back_to_FreeCADCmd(self):
        with self.which({"FreeCADCmd": "/opt/freecad/bin/FreeCADCmd"}):
            self.assertEqual(runner.cli_command(),
                             ["/opt/freecad/bin/FreeCADCmd", "-c"])

    def test_override_absolute_path_wins(self):
        tmp = Path(tempfile.mkdtemp(prefix="t140-"))
        binary = tmp / "myfreecad"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        os.environ["OPTIFEM_FREECAD"] = str(binary)
        with self.which({"freecad.cmd": "/snap/bin/freecad.cmd"}):
            self.assertEqual(runner.cli_command(), [str(binary), "-c"])

    def test_override_name_resolved_on_path(self):
        os.environ["OPTIFEM_FREECAD"] = "freecad.cmd"
        with self.which({"freecad.cmd": "/snap/bin/freecad.cmd",
                         "freecadcmd": "/usr/bin/freecadcmd"}):
            self.assertEqual(runner.cli_command(), ["/snap/bin/freecad.cmd", "-c"])

    def test_override_that_does_not_exist_raises(self):
        os.environ["OPTIFEM_FREECAD"] = "/nope/freecad"
        with self.which({"freecad.cmd": "/snap/bin/freecad.cmd"}):
            with self.assertRaises(RuntimeError) as ctx:
                runner.cli_command()
        self.assertIn("OPTIFEM_FREECAD", str(ctx.exception))

    def test_none_available_raises(self):
        with self.which({}):
            with self.assertRaises(RuntimeError) as ctx:
                runner.cli_command()
        message = str(ctx.exception)
        self.assertIn("freecad.cmd", message)
        self.assertIn("freecadcmd", message)
        self.assertIn("OPTIFEM_FREECAD", message)

    def test_launcher_script_prefers_snap_and_honours_override(self):
        text = (ROOT / "runner" / "optifem-run").read_text(encoding="utf-8")
        loop = text.split("for candidate in", 1)[1].split("; do", 1)[0]
        order = loop.split()
        self.assertEqual(order, ["freecad.cmd", "freecadcmd", "FreeCADCmd"])
        self.assertIn("OPTIFEM_FREECAD", text)
        self.assertLess(text.index("OPTIFEM_FREECAD"), text.index("for candidate in"))
        self.assertIn('echo "freecad: $CLI" >&2', text)


if __name__ == "__main__":
    unittest.main()
