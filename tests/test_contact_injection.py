#!/usr/bin/env python3
"""S3 deck injection: *SURFACE, *CONTACT PAIR, *TIE, ignore handling."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts  # noqa: E402


def resolved(kind="contact", friction=0.2):
    return contacts.ResolvedContact(
        a="BlockA", b="BlockB", type=kind, master="BlockB", slave="BlockA",
        faces_master=[(3, 1)], faces_slave=[(1, 2)], friction=friction,
        node_pairs=[(1, 101)])


class TestCards(unittest.TestCase):
    def test_contact_cards(self):
        lines = contacts.contact_cards([resolved()])
        text = chr(10).join(lines)
        self.assertIn("*SURFACE, NAME=CT_1_MASTER, TYPE=ELEMENT", text)
        self.assertIn("3, S1", text)
        self.assertIn("*CONTACT PAIR, INTERACTION=CT_1_INT", text)
        self.assertIn("CT_1_SLAVE, CT_1_MASTER", text)
        self.assertIn("*FRICTION", text)
        self.assertIn("0.2", text)

    def test_tie_cards(self):
        text = chr(10).join(contacts.contact_cards([resolved("tie")]))
        self.assertIn("*TIE, NAME=CT_1", text)
        self.assertNotIn("*CONTACT PAIR", text)

    def test_ignore_is_excluded(self):
        self.assertEqual(contacts.contact_cards([]), [])

    def test_injection_goes_before_the_first_step(self):
        deck = "** deck\n*STEP\n*STATIC\n*END STEP\n"
        text = contacts.inject_contacts(deck, [resolved()])
        self.assertLess(text.index("*SURFACE"), text.index("*STEP"))
        self.assertIn("*END STEP", text)


if __name__ == "__main__":
    unittest.main()
