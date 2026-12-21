"""The mentat integration: a conversation agent over the mentat daemon."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

PLATFORMS = [Platform.CONVERSATION]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the local tool routes once, independently of entry reloads."""
    from homeassistant.helpers.importlib import async_import_module

    # Our required conversation integration itself requires HTTP in pinned HA.
    if hass.http is None:
        raise RuntimeError("Mentat tools require Home Assistant HTTP")
    tools = await async_import_module(hass, f"{__name__}.home_tools")
    entertainment = await async_import_module(hass, f"{__name__}.entertainment")
    hass.http.register_view(tools.RoomTimerView())
    hass.http.register_view(tools.HomeDevicesView())
    hass.http.register_view(entertainment.EntertainmentView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up mentat from a config entry."""
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
