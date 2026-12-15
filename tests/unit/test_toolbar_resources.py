"""T-099: every toolbar command has a real icon and a non-placeholder tooltip."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.commands import COMMAND_SPECS  # noqa: E402
from OptiFEM.commands.panel_command import PANEL_ACTIONS, PanelCommand  # noqa: E402

ICONS = ROOT / "Mod" / "OptiFEM" / "resources" / "icons"


class TestToolbarResources(unittest.TestCase):
    def test_every_spec_icon_exists(self):
        missing = [spec.icon for spec in COMMAND_SPECS
                   if not (ICONS / spec.icon).is_file()]
        self.assertEqual(missing, [], "missing toolbar icons: %s" % missing)

    def test_every_spec_has_a_real_tooltip(self):
        for spec in COMMAND_SPECS:
            self.assertTrue(spec.tooltip.strip(), "%s has no tooltip" % spec.name)
            self.assertNotIn("placeholder", spec.tooltip.lower(), spec.name)
            self.assertTrue(spec.menu_text.strip(), "%s has no menu text" % spec.name)

    def test_placeholder_command_is_gone(self):
        source = (ROOT / "Mod" / "OptiFEM" / "commands" / "base.py").read_text()
        self.assertNotIn("PlaceholderCommand", source)
        init = (ROOT / "Mod" / "OptiFEM" / "InitGui.py").read_text()
        self.assertNotIn("placeholder", init.lower())
        for module in (ROOT / "Mod" / "OptiFEM" / "commands").glob("*.py"):
            self.assertNotIn("placeholder", module.read_text().lower(),
                             "%s still mentions placeholders" % module.name)

    @staticmethod
    def panel_icons():
        """Read PANEL_ICONS from docks.py without importing FreeCADGui."""
        import ast
        source = (ROOT / "Mod" / "OptiFEM" / "ui" / "docks.py").read_text()
        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign) and any(
                    getattr(target, "id", "") == "PANEL_ICONS" for target in node.targets):
                return ast.literal_eval(node.value)
        return {}

    def test_panel_commands_have_distinct_icons(self):
        icons = [self.panel_icons()[key] for key in ("study", "parameters", "parts",
                                                     "loads", "contacts")]
        self.assertEqual(len(icons), len(set(icons)), "panel icons must be distinct")
        for icon in icons:
            self.assertTrue((ICONS / icon).is_file(), "missing panel icon %s" % icon)

    def test_panel_actions_cover_the_remaining_specs(self):
        names = {spec.name for spec in COMMAND_SPECS}
        covered = {"OptiFEM_NewStudy", "OptiFEM_EditParameters", "OptiFEM_EditParts"}
        remaining = names - covered
        self.assertEqual(remaining, set(PANEL_ACTIONS),
                         "every non-panel command needs a real panel action")

    def test_panel_command_resources(self):
        spec = next(item for item in COMMAND_SPECS if item.name == "OptiFEM_EditLoads")
        command = PanelCommand(spec, str(ICONS), "loads")
        resources = command.GetResources()
        self.assertTrue(Path(resources["Pixmap"]).is_file())
        self.assertNotIn("placeholder", resources["ToolTip"].lower())
        self.assertEqual(resources["MenuText"], "Loads")


if __name__ == "__main__":
    unittest.main(verbosity=2)
