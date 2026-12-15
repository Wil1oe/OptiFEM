"""Contacts toolbar command."""

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_EditContacts",
    menu_text="Contacts",
    tooltip="Open the Contacts tab to review contact pairs.",
    icon="edit_contacts.svg",
)

MILESTONE = "S3"
__all__ = ["SPEC", "MILESTONE"]
