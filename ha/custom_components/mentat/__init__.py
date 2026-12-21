"""The mentat integration: a conversation agent over the mentat daemon."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

PLATFORMS = [Platform.CONVERSATION]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the phone route once, independently of entry reloads."""
    from homeassistant.helpers.importlib import async_import_module

    # Our required conversation integration itself requires HTTP in pinned HA.
    if hass.http is None:
        raise RuntimeError("Mentat phone intents require Home Assistant HTTP")
    phone = await async_import_module(hass, f"{__name__}.phone_intent")
    hass.http.register_view(phone.PhoneIntentView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up mentat from a config entry."""
    from . import playlists

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(playlists.register(hass))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
