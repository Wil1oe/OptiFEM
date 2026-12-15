"""Apply Optimum toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_ApplyOptimum",
    menu_text="Apply Optimum",
    tooltip="Apply the selected optimum to a copy of the study.",
    icon="apply_optimum.svg",
)

MILESTONE = "outputs"  # outputs and report (the retired phase labels are gone, G-099)
__all__ = ["SPEC", "MILESTONE"]
