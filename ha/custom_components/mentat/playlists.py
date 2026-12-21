"""Match household playlist requests against Music Assistant's visible library."""

from __future__ import annotations

import asyncio
import re
import unicodedata

# Aliases apply only to the complete structured name of an unowned playlist.
_RAINFOREST = r"(?:rain ?forest|jungle) (?:music|sounds|playlist|mix)"
_OLIVE = re.compile(
    rf"(?:the )?(?:oliv(?:e|ia)'?s {_RAINFOREST}|{_RAINFOREST} for oliv(?:e|ia))"
)


def is_olive(name: str) -> bool:
    title = " ".join(name.casefold().replace("’", "'").split())
    return _OLIVE.fullmatch(title) is not None


def _normalize(title):
    # Keep the entire title. Never choose a substring or a top search hit.
    return "".join(c for c in unicodedata.normalize("NFKD", title.casefold()) if c.isalnum())


async def lookup(hass, owner: str | None, name: str) -> tuple[str | None, str | None]:
    """Resolve a full title against one named account or all Spotify sources."""
    title = _normalize(name)
    if not title:
        return None, "Please specify a playlist name."
    entries = hass.config_entries.async_loaded_entries("music_assistant")
    if len(entries) != 1:
        return None, "Music Assistant isn't ready."
    mass = entries[0].runtime_data.mass
    sources = [p for p in mass.providers if p.domain == "spotify" and p.available]
    if owner:
        # Provider labels are Spotify [Display Name] or a custom account name.
        sources = [p for p in sources if re.match(
            rf"^(?:spotify \[)?{owner}\b", p.name.casefold()
        )]
        if len(sources) != 1:
            return None, f"I can't identify a single Spotify account for {owner.title()}."
    if not sources:
        return None, "Spotify isn't connected."
    ids = {p.instance_id for p in sources}
    matches = set()
    # Bound both the data read and the time spent in the local voice turn.
    async with asyncio.timeout(1.5):
        for offset in range(0, 2000, 200):
            items = await mass.music.get_library_playlists(limit=200, offset=offset)
            for item in items:
                if not any(m.provider_domain == "spotify" and m.available
                           and m.provider_instance in ids and m.in_library is not False
                           for m in item.provider_mappings):
                    continue
                if _normalize(item.name) == title and re.fullmatch(r"library://playlist/\d+", item.uri):
                    matches.add(item.uri)
            if len(items) < 200:
                break
        else:
            return None, "I couldn't check the whole playlist library."
    if not matches:
        return None, "I couldn't find that playlist in the requested Spotify library."
    if len(matches) > 1:
        return None, ("More than one playlist has that name." if owner else
                      "Whose playlist? Repeat the request with Josh's or Justin's name.")
    return matches.pop(), None
