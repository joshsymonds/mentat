"""Tests for the pure prepare helper: it posts the house meta and effort, and swallows errors.

The HTTP post is an injected fake coroutine, so the module runs offline with
stdlib unittest — no Home Assistant install, no daemon.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "mentat"))

from prepare import send_prepare

BASE_URL = "http://127.0.0.1:8484"
HOUSE_META = {"surface": "home-assistant", "user": "josh"}


class FakePost:
    """Records each (url, body) it is called with; raises the configured error."""

    def __init__(self, error: BaseException | None = None):
        self.error = error
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def __call__(self, url: str, body: dict[str, object]) -> int:
        self.calls.append((url, body))
        if self.error is not None:
            raise self.error
        return 202


class SendPrepareTest(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_posts_house_meta_and_low_effort_to_the_route(self):
        post = FakePost()
        await send_prepare(post, BASE_URL, HOUSE_META, "low")
        self.assertEqual(
            post.calls,
            [(BASE_URL + "/v1/prepare", {"meta": HOUSE_META, "effort": "low"})],
        )

    async def test_prepare_returns_normally_when_the_post_raises(self):
        post = FakePost(error=OSError("daemon unreachable"))
        await send_prepare(post, BASE_URL, HOUSE_META, "low")
        self.assertEqual(len(post.calls), 1)


if __name__ == "__main__":
    unittest.main()
