"""Loads toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_EditLoads",
    menu_text="Loads",
    tooltip="Open the Loads tab to define force, moment, weight and fixed cases.",
    icon="edit_loads.svg",
)

MILESTONE = "S2"
__all__ = ["SPEC", "MILESTONE"]
