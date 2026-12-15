"""Shared toolbar-command plumbing for the OptiFEM toolbar.

The modules in this package import without FreeCAD. FreeCAD is imported only
when a command is actually activated.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class CommandSpec:
    """Metadata for one toolbar command."""

    name: str
    menu_text: str
    tooltip: str
    icon: str
