"""Constraints toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_EditConstraints",
    menu_text="Constraints",
    tooltip="Open the Constraints tab to set the displacement and stress limits.",
    icon="edit_constraints.svg",
)

MILESTONE = "S3"
__all__ = ["SPEC", "MILESTONE"]
