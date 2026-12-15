"""Run Study toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_RunStudy",
    menu_text="Run Study",
    tooltip="Open the Study tab to run or export the campaign.",
    icon="run_study.svg",
)

MILESTONE = "S4"
__all__ = ["SPEC", "MILESTONE"]
