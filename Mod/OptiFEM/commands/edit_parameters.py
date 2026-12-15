"""Parameters toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_EditParameters",
    menu_text="Parameters",
    tooltip="Open the Parameters tab to edit ranges and auto-fixed rows.",
    icon="edit_parameters.svg",
)

MILESTONE = "S2"
__all__ = ["SPEC", "MILESTONE"]
