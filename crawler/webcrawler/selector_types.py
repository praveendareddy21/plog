"""Types shared with the AI selector, free of its optional dependencies."""

from __future__ import annotations

from dataclasses import dataclass

STORE, FOLLOW, SKIP = "store", "follow", "skip"


class RequestLimitReached(Exception):
    """The run has used all the AI requests it was allowed."""


class SelectionFailed(Exception):
    """The AI service cannot be used, so nothing more can be decided."""


@dataclass(frozen=True)
class Candidate:
    url: str
    kind: str
    text: str = ""
    found_on: str = ""


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    # False for a default used because no answer could be obtained.
    final: bool = True
