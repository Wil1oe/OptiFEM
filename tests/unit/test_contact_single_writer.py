"""T-111: one contact writer, operator schema accepted, D001 on deck errors."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts, deck, runner  # noqa: E402

OPERATOR_SCHEMA = {
    "accepted": ["CT1"],
    "pairs": [{"a": "Tube", "b": "Plug", "face_a": "Face2", "face_b": "Face6",
               "confidence": 0.93, "friction": 0.2, "type": "tie"}],
    "overrides": [],
}


def mesh():
    m = deck.Mesh(nodes={}, elements={})
    for index in range(8):
        m.nodes[index + 1] = deck.Node(index + 1, float(index), 0.0, 0.0)
    m.elements[1] = deck.Element(1, "C3D8", (1, 2, 3, 4, 5, 6, 7, 8))
    m.element_sets["Tube"] = {1}
    return m


class TestSingleWriter(unittest.TestCase):
    def test_deck_rejects_non_dict_contacts(self):
        # The operator bug: a dict of pairs was iterated as strings.
        with self.assertRaises(deck.DeckError) as caught:
            deck.build({"title": "t", "material": {"name": "Steel", "E": 210000, "nu": 0.3},
                        "contacts": ["pairs", "overrides"],
                        "steps": [{"loads": [], "boundaries": []}],
                        "pretensions": [], "surfaces": [], "beam_bolt": None},
                       mesh=mesh())
        self.assertIn("must be an object", str(caught.exception))

    def test_no_contacts_means_no_cards(self):
        text = deck.build({"title": "t", "material": {"name": "Steel", "E": 210000, "nu": 0.3},
                           "contacts": [],
                           "steps": [{"loads": [], "boundaries": []}],
                           "pretensions": [], "surfaces": [], "beam_bolt": None},
                          mesh=mesh())
        self.assertNotIn("*CONTACT PAIR", text)
        self.assertNotIn("*TIE", text)

    def test_operator_schema_pair_injects_one_card(self):
        pair = OPERATOR_SCHEMA["pairs"][0]
        resolved = [contacts.ResolvedContact(
            a=pair["a"], b=pair["b"], type=pair["type"], master=pair["a"],
            slave=pair["b"], faces_master=[(1, 2)], faces_slave=[(1, 6)],
            friction=pair["friction"], node_pairs=[])]
        text = contacts.inject_contacts("*NODE\n1, 0, 0, 0\n*STEP\n*END STEP\n", resolved)
        cards = [line for line in text.splitlines()
                 if line.strip().upper().startswith(("*CONTACT PAIR", "*TIE"))]
        self.assertEqual(len(cards), 1)
        self.assertLess(text.index("*TIE"), text.index("*STEP"))

    def test_d001_classification(self):
        self.assertEqual(runner.classify_failure("DeckError: contact 1 must be an object", 1),
                         "D001")
        self.assertIn("D001", runner.FAILURE_MESSAGES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
