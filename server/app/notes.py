"""The app keeps machine markers inside notes and names: '#t2700', '#c12', '{{goal_3}}'.

People and agents want the text; the app wants its markers back untouched.
"""

from __future__ import annotations

import re
from typing import Optional

# Same patterns as TextFeatures.kt in the app. Longer markers first.
_MARKER = re.compile(
    r"##pause_\d{10}"
    r"|#paused\d+_-?\d+"
    r"|#r\d{10}_\d{5}_(?:\d{10})?"
    r"|#e\d{10}"
    r"|\{\{goal_\d+\}\}"
    r"|#important"
    r"|#t-?\d+"
    r"|#c\d+"
    r"|#s\d+"
)


def text_of(note: Optional[str]) -> Optional[str]:
    """The human part of a note, or None if there is none."""
    if note is None:
        return None
    text = " ".join(_MARKER.sub(" ", note).split())
    return text or None


def with_text(note: Optional[str], text: Optional[str]) -> Optional[str]:
    """Replace the human part of a note and keep the app's markers."""
    markers = [m.group(0) for m in _MARKER.finditer(note or "")]
    parts = [" ".join((text or "").split())] + markers
    result = " ".join(p for p in parts if p)
    return result or None
