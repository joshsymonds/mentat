"""Private English Assist turns for the local phone bridge.

Use exposed names and explicit rooms, e.g. "turn on the kitchen lights",
"is the desk lamp on", "which lights are on", "set the bedroom fans to
50 percent", "what's the temperature in the kitchen", "set the temperature
in the office to 70", "pause music in the kitchen", or "play jazz on Sonos".
Playback search needs a player with search support. Without a default room,
avoid "here", "turn on the lights" or "pause". The daemon gates registered calls
and supplies one opaque conversation id per call. Never retry an uncertain turn.
"""

from __future__ import annotations

from ipaddress import ip_address
import json
import re
from typing import TYPE_CHECKING, Any

from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import conversation, http
from homeassistant.components.homeassistant import exposed_entities
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import chat_session, intent, network

from .const import DOMAIN

if TYPE_CHECKING:
    from hassil import RecognizeResult
    from homeassistant.auth.models import User

_MAX_BYTES = 8192  # Enough even for 500 JSON-escaped surrogate pairs.
_MAX_CHARS = 500
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")

# These handlers constrain their own target domains. Generic handlers below
# need additional checks because HassTurnOn also operates locks, scripts, etc.
_SCOPED = {
    "HassLightSet": "light",
    "HassFanSetSpeed": "fan",
    "HassClimateGetTemperature": "climate",
    "HassClimateSetTemperature": "climate",
    "HassClimateSetFanMode": "climate",
    "HassMediaPause": "media_player",
    "HassMediaUnpause": "media_player",
    "HassMediaNext": "media_player",
    "HassMediaPrevious": "media_player",
    "HassMediaPlayerMute": "media_player",
    "HassMediaPlayerUnmute": "media_player",
    "HassMediaSearchAndPlay": "media_player",
    "HassSetVolume": "media_player",
    "HassSetVolumeRelative": "media_player",
}
_GENERIC = {"HassTurnOn", "HassTurnOff", "HassGetState"}
_HOUSEHOLD = {"light", "fan", "climate", "media_player"}
_SENSOR_CLASSES = {"temperature", "humidity", "illuminance", "carbon_dioxide"}
_HANDLER_MODULES = {
    "homeassistant.components.intent",
    "homeassistant.components.climate.intent",
    "homeassistant.components.media_player.intent",
    "homeassistant.helpers.intent",
}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _parse(body: bytes) -> tuple[str, str]:
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or data.keys() != {"question", "conversation_id"}:
        raise ValueError
    question, call_id = data["question"], data["conversation_id"]
    if (
        not isinstance(question, str)
        or not question.strip()
        or len(question) > _MAX_CHARS
        or _CONTROL.search(question)
        or not isinstance(call_id, str)
        or not re.fullmatch("[0-9a-f]{32}", call_id)
    ):
        raise ValueError
    return question.strip(), call_id


def _loopback(request: web.Request) -> bool:
    # Check both the actual socket and HA's proxy-adjusted client address.
    peer = request.transport and request.transport.get_extra_info("peername")
    if not peer or not request.remote or "X-Forwarded-For" in request.headers:
        return False
    try:
        return ip_address(peer[0]).is_loopback and ip_address(request.remote).is_loopback
    except ValueError:
        return False


def _targets(hass: HomeAssistant, slots: dict, domain: str | None = None):
    """Resolve only Assist-exposed candidates with the requested scope."""
    return intent.async_match_targets(
        hass,
        intent.MatchTargetsConstraints(
            name=slots.get("name"),
            area_name=slots.get("area"),
            floor_name=slots.get("floor"),
            domains={domain} if domain else None,
            assistant=conversation.DOMAIN,
        ),
    )


def _allowed(hass: HomeAssistant, user: User, result: RecognizeResult) -> bool:
    kind = result.intent.name
    if kind not in _SCOPED and kind not in _GENERIC:
        return False
    metadata = result.intent_metadata or {}
    if metadata.get("hass_custom_sentence") or result.unmatched_entities:
        return False

    # An intent_script can replace even a built-in handler under the same name.
    handler = next((h for h in intent.async_get(hass) if h.intent_type == kind), None)
    if type(handler).__module__ not in _HANDLER_MODULES:
        return False

    # Check the exact list HA converts to handler slots, including fixed slots.
    slots = {}
    for entity in result.entities_list:
        if entity.name in slots or (entity.is_wildcard and entity.name != "search_query"):
            return False
        if (entity.metadata or {}).get("from_context"):
            return False
        slots[entity.name] = entity.value

    for key in ("name", "area", "floor"):
        if key in slots and (not isinstance(slots[key], str) or not slots[key].strip()):
            return False
    name = slots.get("name")
    if name and name.casefold() == "all":  # HA treats this as an absent name.
        return False
    if not (name or slots.get("area") or slots.get("floor")) and kind != "HassGetState":
        return False

    if kind in _SCOPED:
        domain = _SCOPED[kind]
        if slots.get("domain", domain) != domain or (
            name and result.context.get("domain") != domain
        ):
            return False
        if kind not in ("HassClimateSetTemperature", "HassSetVolumeRelative"):
            return True

        # In pinned HA these handlers omit service context or call the player
        # directly. Check all exposed candidates before HA filters by features.
        match = _targets(hass, slots, domain)
        return match.is_match and bool(match.states) and all(
            user.permissions.check_entity(state.entity_id, POLICY_CONTROL)
            for state in match.states
        )

    if slots.keys() - {"name", "area", "floor", "domain", "state"}:
        return False
    if not name:
        # Only a fixed domain slot actually constrains an area/group operation.
        return slots.get("domain") in ("light", "fan")

    # Named on/off and state sentences usually have *no* domain slot.
    # Hassil context describes the first alias match. Verify the actual exposed
    # target with HA's matcher too, without narrowing away conflicting aliases.
    domain = result.context.get("domain")
    if slots.get("domain", domain) != domain:
        return False
    if domain not in _HOUSEHOLD and not (kind == "HassGetState" and domain == "sensor"):
        return False
    match = _targets(hass, slots)
    if not match.is_match or len(match.states) != 1:
        return False
    target = match.states[0]
    return target.domain == domain and (
        domain != "sensor" or target.attributes.get("device_class") in _SENSOR_CLASSES
    )


def _reply(response: intent.IntentResponse | None) -> dict[str, str]:
    # Strict Assist returns None for no match, excluded results or no targets.
    if response is None:
        return {"status": "unhandled"}
    if (
        response.response_type
        not in (intent.IntentResponseType.ACTION_DONE, intent.IntentResponseType.QUERY_ANSWER)
        or response.error_code is not None
        or response.failed_results
    ):
        return {"status": "uncertain"}
    speech = response.speech.get("plain", {}).get("speech")
    if not isinstance(speech, str):
        return {"status": "uncertain"}
    speech = " ".join(speech.split())
    if not speech or _CONTROL.search(speech):
        return {"status": "uncertain"}
    if len(speech) > _MAX_CHARS:
        speech = speech[: _MAX_CHARS - 1].rstrip() + "…"
    return {"status": "handled", "speech": speech}


# Keep this narrow exception in sync with the living-room media sentences.
# No arbitrary script or sentence triggers run on behalf of phone calls.
_RAINFOREST = r"(?:rain ?forest|jungle) (?:music|sounds|playlist|mix)"
_OLIVE_PLAYLIST = re.compile(
    r"(?:(?:can|could|will|would) you )?(?:please )?play (?:the )?"
    rf"(?:oliv(?:e|ia)['’]?s {_RAINFOREST}|{_RAINFOREST} for oliv(?:e|ia))"
    r"(?: (?:in|on|from|through) (?:the )?(?:(?P<room>living room)(?: speakers?)?|whole house))?"
    r"(?: please)?[.?!]*",
    re.IGNORECASE,
)


async def _play_rainforest(
    hass: HomeAssistant, user: User, context: Context, room: bool
) -> dict[str, str]:
    player = "media_player.living_room_ma" if room else "media_player.whole_house"
    if not exposed_entities.async_should_expose(
        hass, conversation.DOMAIN, player
    ) or not user.permissions.check_entity(player, POLICY_CONTROL):
        return {"status": "handled", "speech": "I can't control that player."}

    state = hass.states.get(player)
    if state is None or state.state in ("unknown", "unavailable"):
        return {"status": "handled", "speech": "That player is unavailable."}

    await hass.services.async_call(
        "music_assistant", "play_media",
        {
            "entity_id": player,
            "media_id": "builtin://playlist/Olive's Rainforest Music",
            "media_type": "playlist",
            "enqueue": "replace",
        },
        blocking=True,
        context=context,
    )
    where = "in the living room" if room else "on Whole House"
    return {"status": "handled", "speech": f"Playing Olive's rainforest music {where}."}


async def _handle(
    hass: HomeAssistant, user: User, question: str, call_id: str
) -> dict[str, str]:
    first = True

    def exclude(result: RecognizeResult) -> bool:
        # HA can offer a fallback name outside the requested area if the
        # first candidate finds no targets. Only consider its first choice.
        nonlocal first
        if not first:
            return True
        first = False
        return not _allowed(hass, user, result)

    context = Context(user_id=user.id)
    if playlist := _OLIVE_PLAYLIST.fullmatch(" ".join(question.split())):
        return await _play_rainforest(hass, user, context, bool(playlist["room"]))

    with chat_session.async_get_chat_session(
        hass, f"mentat-phone-{call_id}", context=context
    ) as session:
        user_input = conversation.ConversationInput(
            text=question,
            language="en",
            context=context,
            conversation_id=session.conversation_id,
            device_id=None,
            satellite_id=None,
            agent_id=conversation.HOME_ASSISTANT_AGENT,
        )
        # Keep tool results local to this turn, out of the shared chat history.
        log = conversation.ChatLog(hass, session.conversation_id)
        response = await conversation.async_handle_intents(
            hass, user_input, log, intent_filter=exclude
        )
        return _reply(response)


class PhoneIntentView(http.HomeAssistantView):
    """Accept direct, authenticated loopback requests only."""

    url = "/api/mentat/phone_intent"
    name = "api:mentat:phone_intent"
    requires_auth = True
    max_body_size = _MAX_BYTES

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app[http.KEY_HASS]
        user = request.get(http.KEY_HASS_USER)
        if (
            not user
            or not user.id
            or not _loopback(request)
            or network.is_cloud_connection(hass)
        ):
            raise web.HTTPForbidden
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType
        if (request.content_length or 0) > self.max_body_size:
            raise web.HTTPRequestEntityTooLarge(
                max_size=self.max_body_size, actual_size=request.content_length
            )
        try:
            # HA applies max_body_size to read() even for chunked requests.
            question, call_id = _parse(await request.read())
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest from None
        if not hass.config_entries.async_loaded_entries(DOMAIN):
            raise web.HTTPServiceUnavailable
        try:
            result = await _handle(hass, user, question, call_id)
        except Exception:
            # A service could already have run. Do not log input or exception text.
            result = {"status": "uncertain"}
        return self.json(result)
