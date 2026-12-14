"""Spoken profile API. Resource installation and rendering are disabled."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

STYLE_PATH = Path(__file__).with_name("spoken-style.txt")
STYLE_MARKER = "{{SPOKEN_STYLE}}"


@dataclass(frozen=True)
class SpeechSettings:
    language: str
    voice_id: str
    speed: float


@dataclass(frozen=True)
class Profile:
    surface: Literal["voice", "home-assistant"]
    speech: SpeechSettings


def phone(speech: SpeechSettings) -> Profile:
    return Profile("voice", speech)


def household(speech: SpeechSettings) -> Profile:
    return Profile("home-assistant", speech)


def load_style(path: Path = STYLE_PATH) -> str:
    raise RuntimeError("spoken style unavailable")


def render(template: str, style: str, profile: Profile) -> str:
    raise RuntimeError("spoken rendering disabled")
