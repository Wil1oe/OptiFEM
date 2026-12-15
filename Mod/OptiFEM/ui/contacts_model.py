"""Contact review model: rows, overrides, confidence, frozen graph.

Headless and Qt-free so the review behaviour is unit-testable. The panel in
ui/panels.py only renders this state.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from ..core import contacts as contacts_mod


class ContactsError(ValueError):
    pass


@dataclass
class ContactRow:
    a: str
    b: str
    detected_type: str = "contact"
    type: str = "contact"
    friction: Optional[float] = None
    confidence: float = 0.0
    face_a: str = ""
    face_b: str = ""
    reason: str = ""
    flagged: bool = False
    overridden: bool = False

    def status(self, threshold, frozen):
        if frozen:
            return "accepted"
        if self.flagged or self.confidence < threshold:
            return "flagged"
        return "proposed"

    def to_dict(self, threshold, frozen):
        return {"a": self.a, "b": self.b, "type": self.type,
                "friction": self.friction, "confidence": round(self.confidence, 4),
                "face_a": self.face_a, "face_b": self.face_b,
                "status": self.status(threshold, frozen),
                "overridden": self.overridden, "reason": self.reason}


class ContactsController:
    """Proposals plus user overrides and an accept/freeze state."""

    def __init__(self, threshold=None):
        self.rows: List[ContactRow] = []
        self.threshold = (contacts_mod.DEFAULT_MIN_CONFIDENCE if threshold is None
                          else float(threshold))
        self.overrides: List[dict] = []
        self.frozen = False
        self.frozen_at = ""
        self.extra: Dict = {}

    def get(self, a, b):
        for row in self.rows:
            if row.a == a and row.b == b:
                return row
        return None

    def from_graph(self, graph):
        if self.frozen:
            raise ContactsError("the part-pair graph is frozen; unlock before re-detecting")
        self.rows = []
        for pair in graph.pairs:
            a, b = sorted((pair.a, pair.b))
            face_a, face_b = pair.evidence.face_a, pair.evidence.face_b
            if (pair.a, pair.b) != (a, b):
                face_a, face_b = face_b, face_a
            self.rows.append(ContactRow(
                a=a, b=b, detected_type=pair.type,
                type=pair.type, confidence=float(pair.confidence),
                face_a=face_a, face_b=face_b,
                reason=pair.reason, flagged=bool(pair.flagged)))
        self.rows.sort(key=lambda row: (row.a, row.b))
        self._apply_overrides()
        return self.rows

    def _apply_overrides(self):
        for row in self.rows:
            row.type = row.detected_type
            row.overridden = False
        for override in self.overrides:
            row = self.get(override.get("a"), override.get("b"))
            if row is None:
                continue
            row.type = override.get("type", row.type)
            row.face_a = override.get("face_a", row.face_a)
            row.face_b = override.get("face_b", row.face_b)
            if "friction" in override:
                row.friction = override["friction"]
            row.overridden = True
        return self.rows

    def set_override(self, a, b, type=None, face_a=None, face_b=None, friction=None):
        if type is not None and type not in contacts_mod.CONTACT_TYPES:
            raise ContactsError("unknown contact type %r" % type)
        if a > b:
            a, b, face_a, face_b = b, a, face_b, face_a
        row = self.get(a, b)
        if row is None:
            raise ContactsError("no contact pair %s / %s" % (a, b))
        entry = {"a": a, "b": b}
        if type is not None:
            entry["type"] = type
        if face_a is not None:
            entry["face_a"] = face_a
        if face_b is not None:
            entry["face_b"] = face_b
        if friction is not None:
            entry["friction"] = float(friction)
        for existing in self.overrides:
            if existing.get("a") == a and existing.get("b") == b:
                existing.update(entry)
                break
        else:
            self.overrides.append(entry)
        self._apply_overrides()
        return row

    def accept(self, when=None):
        if not self.rows:
            raise ContactsError("nothing to accept")
        self.frozen = True
        self.frozen_at = when or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return self.frozen_at

    def unlock(self):
        self.frozen = False
        self.frozen_at = ""
        return True

    def redetect(self, graph):
        """Replace proposals from a fresh graph; gated while frozen."""
        if self.frozen:
            raise ContactsError("the part-pair graph is frozen; unlock before re-detecting")
        return self.from_graph(graph)

    def table(self):
        return [dict(row.to_dict(self.threshold, self.frozen), sort_key=(row.a, row.b))
                for row in sorted(self.rows, key=lambda item: (item.a, item.b))]

    def low_confidence(self):
        return [row for row in self.rows
                if row.flagged or row.confidence < self.threshold]

    def highlight_targets(self, row):
        targets = []
        if row.face_a:
            targets.append((row.a, row.face_a))
        if row.face_b:
            targets.append((row.b, row.face_b))
        return targets

    def to_contacts(self):
        data = {
            "pairs": [{"a": row.a, "b": row.b, "type": row.type,
                       "friction": row.friction, "confidence": round(row.confidence, 4),
                       "face_a": row.face_a, "face_b": row.face_b} for row in self.rows],
            "overrides": [dict(entry) for entry in self.overrides],
            "accepted": self.frozen,
            "frozen_at": self.frozen_at,
        }
        for key, value in self.extra.items():
            if key not in data:
                data[key] = value
        return data

    def from_study(self, contacts):
        contacts = contacts or {}
        self.extra = {key: value for key, value in contacts.items()
                      if key not in ("pairs", "overrides", "accepted", "frozen_at")}
        self.rows = []
        for item in contacts.get("pairs") or []:
            a, b = sorted((item.get("a", ""), item.get("b", "")))
            face_a, face_b = item.get("face_a", ""), item.get("face_b", "")
            if (a, b) != (item.get("a", ""), item.get("b", "")):
                face_a, face_b = face_b, face_a
            self.rows.append(ContactRow(
                a=a, b=b,
                detected_type=item.get("type", "contact"),
                type=item.get("type", "contact"),
                friction=item.get("friction"),
                confidence=float(item.get("confidence", 1.0)),
                face_a=face_a, face_b=face_b))
        self.overrides = [dict(entry) for entry in contacts.get("overrides") or []]
        self.frozen = bool(contacts.get("accepted", False))
        self.frozen_at = contacts.get("frozen_at", "") or ""
        self.rows.sort(key=lambda row: (row.a, row.b))
        self._apply_overrides()
        return self.rows


__all__ = ["ContactsError", "ContactRow", "ContactsController"]
