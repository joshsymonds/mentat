"""Exercise the HA phone view with stdlib stand-ins for HTTP and Assist."""

from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch


class BadRequest(Exception):
    pass


class Forbidden(Exception):
    pass


class TooLarge(Exception):
    def __init__(self, **kwargs):
        super().__init__()


class Unavailable(Exception):
    pass


class UnsupportedMediaType(Exception):
    pass


class FakeView:
    @staticmethod
    def json(data):
        return data


HTTP = NS(HomeAssistantView=FakeView, KEY_HASS="hass", KEY_HASS_USER="hass_user")
WEB = NS(
    HTTPBadRequest=BadRequest,
    HTTPForbidden=Forbidden,
    HTTPRequestEntityTooLarge=TooLarge,
    HTTPServiceUnavailable=Unavailable,
    HTTPUnsupportedMediaType=UnsupportedMediaType,
)
ASSIST = NS(DOMAIN="conversation")
FAKES = {
    "aiohttp": NS(web=WEB),
    "homeassistant": NS(),
    "homeassistant.auth.permissions.const": NS(POLICY_CONTROL="control", POLICY_READ="read"),
    "homeassistant.config_entries": NS(ConfigEntry=object, ConfigEntryState=NS(LOADED="loaded")),
    "homeassistant.components.assist_satellite.const": NS(DATA_COMPONENT="satellites"),
    "homeassistant.components.intent.const": NS(TIMER_DATA="timers"),
    "homeassistant.components.timer_list": NS(async_get_timer_list_entity=Mock()),
    "homeassistant.components.timer_list.const": NS(DATA_COMPONENT="timer_lists"),
    "homeassistant.const": NS(Platform=NS(CONVERSATION="conversation")),
    "homeassistant.core": NS(HomeAssistant=object, Context=NS),
    "homeassistant.components.homeassistant": NS(exposed_entities=NS(
        async_should_expose=lambda hass, assistant, entity: entity in hass.exposed
    )),
    "homeassistant.components": NS(conversation=ASSIST, http=HTTP),
    "homeassistant.helpers": NS(
        device_registry=Mock(), entity_registry=Mock(),
        network=NS(is_cloud_connection=lambda hass: hass.cloud),
    ),
}
COMPONENTS = str(Path(__file__).resolve().parents[1] / "custom_components")
with patch.dict(sys.modules, FAKES), patch.object(sys, "path", [COMPONENTS, *sys.path]):
    import mentat
    from mentat import entertainment, home_tools

class Request(dict):
    def __init__(self, hass, body=None, *, peer="127.0.0.1", remote="127.0.0.1"):
        super().__init__(hass_user=NS(id="caller"))
        self.app = {"hass": hass}
        self.remote = remote
        self.transport = NS(get_extra_info=lambda key: (peer, 1234))
        self.headers = {}
        self.content_type = "application/json"
        if body is None:
            body = b'{}'
        self.content_length = len(body)
        self.read = AsyncMock(return_value=body)
