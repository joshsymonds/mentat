"""Conversation entity streaming mentat turns into the chat log."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import datetime, timezone
import logging
from typing import Any, Literal

import aiohttp

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    aiohttp_client,
    area_registry,
    device_registry,
    entity_registry,
    intent,
)
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_BASE_URL, SESSION_PREFIX, TURN_EFFORT, TURN_META
from .followup import FollowupTracker, decide_continue, media_player_active
from .meta import build_turn_meta, resolve_satellite
from .prepare import send_prepare
from .reply import silent_result
from .room_state import room_state
from .stream import LineSplitter, TurnError, wire_line_to_delta

_LOGGER = logging.getLogger(__name__)

# A turn legitimately runs for minutes while the daemon uses tools; only the
# connect and the gap between chunks are bounded.
TIMEOUT = aiohttp.ClientTimeout(total=None, connect=10, sock_read=600)

# Prepare is advisory: a daemon that cannot answer within seconds is not worth waiting for.
PREPARE_TIMEOUT = aiohttp.ClientTimeout(total=5)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the conversation entity."""
    async_add_entities([MentatConversationEntity(config_entry)])


class MentatConversationEntity(
    conversation.ConversationEntity, conversation.AbstractConversationAgent
):
    """A conversation agent proxying turns to the mentat daemon.

    The daemon owns conversation memory (one persistent session per
    conversation id), so only the current utterance is sent — never the chat
    log history.
    """

    _attr_name = "Mentat"
    _attr_supports_streaming = True

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize the agent."""
        self._attr_unique_id = config_entry.entry_id
        self._base_url = str(config_entry.data[CONF_BASE_URL]).rstrip("/")
        self._followups = FollowupTracker()

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""
        return MATCH_ALL

    async def async_prepare(self, language: str | None = None) -> None:
        """Ask the daemon to spawn the house session before the household speaks."""
        session = aiohttp_client.async_get_clientsession(self.hass)

        async def post(url: str, body: dict[str, object]) -> int:
            async with session.post(url, json=body, timeout=PREPARE_TIMEOUT) as response:
                return response.status

        await send_prepare(post, self._base_url, TURN_META, TURN_EFFORT)

    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Stream one daemon turn into the chat log."""
        session = aiohttp_client.async_get_clientsession(self.hass)
        meta = dict(TURN_META)
        satellite = None
        try:
            entities = entity_registry.async_get(self.hass)
            devices = device_registry.async_get(self.hass)
            areas = area_registry.async_get(self.hass)
            meta = build_turn_meta(
                TURN_META,
                user_input.device_id,
                user_input.satellite_id,
                entities,
                devices,
                areas,
            )
            satellite = resolve_satellite(
                user_input.satellite_id, user_input.device_id, entities, devices, areas
            )
            snapshot = room_state(
                self.hass,
                satellite,
                user_input.satellite_id,
                user_input.device_id,
                entities,
                devices,
                datetime.now(timezone.utc),
            )
            if snapshot is not None:
                meta["room_state"] = snapshot
        except Exception:
            # Context is advisory. Never log registry values or exception text.
            _LOGGER.debug("Skipping unavailable room context")
        body = {
            "session_id": SESSION_PREFIX + chat_log.conversation_id,
            "text": user_input.text,
            "meta": meta,
            "effort": TURN_EFFORT,
        }
        spoken: list[str] = []
        try:
            async with session.post(
                f"{self._base_url}/v1/conversation", json=body, timeout=TIMEOUT
            ) as response:
                if response.status != 200:
                    raise TurnError(f"daemon answered HTTP {response.status}")
                async for _content in chat_log.async_add_delta_content_stream(
                    self.entity_id, _deltas(response, spoken)
                ):
                    pass
        except (TurnError, aiohttp.ClientError, TimeoutError) as err:
            # Cancellation (Assist "stop") is deliberately not caught here:
            # it propagates and closes the request, which is exactly what
            # makes the daemon abort the in-flight turn.
            intent_response = intent.IntentResponse(language=user_input.language)
            intent_response.async_set_error(
                intent.IntentResponseErrorCode.UNKNOWN, f"Mentat error: {err}"
            )
            return conversation.ConversationResult(
                response=intent_response, conversation_id=chat_log.conversation_id
            )
        if (silent := silent_result("".join(spoken))) is not None:
            # Nothing to say: HA skips TTS and the speaker stays quiet.
            silent_response = intent.IntentResponse(language=user_input.language)
            silent_response.async_set_speech(silent.speech)
            return conversation.ConversationResult(
                response=silent_response,
                conversation_id=chat_log.conversation_id,
                continue_conversation=silent.continue_conversation,
            )
        result = conversation.async_get_result_from_chat_log(user_input, chat_log)
        try:
            # Recheck after the reply. The coarse, exposed-only snapshot
            # cannot tell us whether it's safe to reopen the microphone.
            blocked = satellite is None or media_player_active(
                satellite,
                entities.entities.values(),
                devices,
                self.hass.states.get,
            )
        except Exception:
            blocked = True
        result.continue_conversation = decide_continue(
            "".join(spoken),
            user_input.text,
            chat_log.conversation_id,
            self._followups,
            blocked,
        )
        return result


async def _deltas(
    response: aiohttp.ClientResponse, spoken: list[str]
) -> AsyncGenerator[dict[str, Any]]:
    """Translate the NDJSON response body into assistant content deltas.

    Every streamed text fragment is also appended to ``spoken`` so the caller
    can tell whether the turn's final text was silent.
    """
    yield {"role": "assistant"}
    splitter = LineSplitter()
    async for chunk in response.content.iter_any():
        for line in splitter.feed(chunk):
            if (delta := wire_line_to_delta(line)) is not None:
                if (text := delta.get("content")) is not None:
                    spoken.append(text)
                yield delta
