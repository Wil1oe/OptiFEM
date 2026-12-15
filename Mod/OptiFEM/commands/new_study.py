"""New Study toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_NewStudy",
    menu_text="New Study",
    tooltip="Create a new OptiFEM study with a base document.",
    icon="new_study.svg",
)

MILESTONE = "S2"
__all__ = ["SPEC", "MILESTONE"]
