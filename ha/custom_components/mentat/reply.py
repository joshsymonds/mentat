"""Pure decision for a finished mentat turn whose final text is silent.

No Home Assistant imports — ha/tests/test_reply.py runs it offline with
stdlib unittest. conversation.py turns the result into the HA response.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SilentResult:
    """What a turn with nothing to say returns: no speech, no follow-up, no error."""

    speech: str
    continue_conversation: bool
    error: str | None


def silent_result(text: str) -> SilentResult | None:
    """Returns the silent result when the final assistant text is empty or whitespace-only.

    Returns None for a non-empty reply, which takes the normal chat-log path.
    """
    if text.strip():
        return None
    return SilentResult(speech="", continue_conversation=False, error=None)
