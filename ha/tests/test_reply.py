"""Tests for the pure silent-reply decision.

A turn whose final assistant text is empty or whitespace-only must return an
empty speech with no follow-up and no error, so Home Assistant skips TTS.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "mentat"))

from reply import SilentResult, silent_result


class SilentReplyTest(unittest.TestCase):
    def test_empty_reply_yields_empty_speech_without_follow_up_or_error(self):
        self.assertEqual(
            silent_result(""),
            SilentResult(speech="", continue_conversation=False, error=None),
        )

    def test_whitespace_only_reply_yields_empty_speech_without_follow_up_or_error(self):
        self.assertEqual(
            silent_result(" \n\t  "),
            SilentResult(speech="", continue_conversation=False, error=None),
        )

    def test_non_empty_reply_is_not_silent(self):
        self.assertIsNone(silent_result("Hi."))

    def test_non_empty_reply_with_surrounding_whitespace_is_not_silent(self):
        self.assertIsNone(silent_result("  Lights are on.\n"))


if __name__ == "__main__":
    unittest.main()
