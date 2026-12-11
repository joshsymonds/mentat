"""Asks mentatd to pre-spawn the house session before the household speaks.

No Home Assistant imports — the HTTP post is injected as a coroutine, so
ha/tests/test_prepare.py runs this offline with stdlib unittest against a fake.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping

_LOGGER = logging.getLogger(__name__)

# post(url, body): the injected HTTP call. Its result is ignored.
PostJson = Callable[[str, dict[str, object]], Awaitable[object]]


async def send_prepare(
    post: PostJson, base_url: str, meta: Mapping[str, str], effort: str
) -> None:
    """Post the house meta and effort to ``<base_url>/v1/prepare``.

    Every exception is swallowed: a failed prepare only means the first turn
    spawns its session on demand, as it would have anyway.
    """
    try:
        _ = await post(f"{base_url}/v1/prepare", {"meta": dict(meta), "effort": effort})
    except Exception:
        _LOGGER.debug("mentat prepare failed", exc_info=True)
