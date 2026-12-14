"""Shared spoken presentation. Profiles confer no routing or tool authority."""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

if __package__:
    from .request import split_persona
else:
    from request import split_persona

STYLE_PATH = Path(__file__).with_name("spoken-style.txt")
STYLE_MARKER = "{{SPOKEN_STYLE}}"
HOUSE_TEMPLATE = (
    STYLE_MARKER + "\n\nThis is a shared room. Decline requests for private information. "
    "When someone corrects a request, use the correction."
)
VOICE_MODEL = "eleven_v4_turbo"
DEFAULT_VOICE = "sEvGe9OwdHzYMnAxOHZM"


@dataclass(frozen=True)
class SpeechSettings:
    language: str
    voice_id: str
    speed: float
    tts_model: str = VOICE_MODEL
    stt_model: str = "scribe_v3_live"


def english_settings() -> SpeechSettings:
    return SpeechSettings("en", os.environ.get("MENTAT_VOICE_TTS_VOICE", DEFAULT_VOICE), 1.0)


@dataclass(frozen=True)
class Profile:
    surface: Literal["voice", "home-assistant"]
    speech: SpeechSettings


def phone(speech: SpeechSettings | None = None) -> Profile:
    return Profile("voice", speech or english_settings())


def household(speech: SpeechSettings | None = None) -> Profile:
    return Profile("home-assistant", speech or english_settings())


def load_style(path: Path = STYLE_PATH) -> str:
    style = path.read_text(encoding="utf-8").strip()
    if not style:
        raise ValueError("empty spoken style")
    return style


def render(template: str, style: str, profile: Profile) -> str:
    if template.count(STYLE_MARKER) != 1 or not style.strip():
        raise ValueError("expected one marker and nonempty spoken style")
    if profile.surface == "home-assistant" and template not in (HOUSE_TEMPLATE, STYLE_MARKER):
        raise ValueError("household instructions cannot include overlays")
    result = template.replace(STYLE_MARKER, style)
    if "{{" in result or "}}" in result:
        raise ValueError("unresolved instruction marker")
    return result


def household_instructions() -> str:
    return render(HOUSE_TEMPLATE, load_style(STYLE_PATH), household())


def load_persona(path: Path = STYLE_PATH.with_name("persona.md")) -> tuple[str, str]:
    front, card = split_persona(path.read_text(encoding="utf-8"))
    style = load_style(STYLE_PATH)
    profile = phone()
    return render(front, style, profile), render(STYLE_MARKER + "\n" + card, style, profile)
