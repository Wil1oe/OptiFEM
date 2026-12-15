"""Parts and Materials toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_EditParts",
    menu_text="Parts and Materials",
    tooltip="Open the Parts tab to assign part roles and materials.",
    icon="edit_parts.svg",
)

MILESTONE = "S2"
__all__ = ["SPEC", "MILESTONE"]
