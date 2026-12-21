"""Exercise the HA phone view with stdlib stand-ins for HTTP and Assist."""

from contextlib import nullcontext
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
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
ASSIST = NS(
    HOME_ASSISTANT_AGENT="conversation.home_assistant",
    DOMAIN="conversation",
    ConversationInput=NS,
    ChatLog=lambda hass, cid: NS(conversation_id=cid),
)
INTENT = NS(
    IntentResponseType=NS(ACTION_DONE="action_done", QUERY_ANSWER="query_answer"),
    MatchTargetsConstraints=NS,
    async_get=lambda hass: hass.handlers,
    async_match_targets=lambda hass, constraints: hass.match(constraints),
)
FAKES = {
    "aiohttp": NS(web=WEB),
    "homeassistant": NS(),
    "homeassistant.auth.permissions.const": NS(POLICY_CONTROL="control"),
    "homeassistant.config_entries": NS(ConfigEntry=object),
    "homeassistant.const": NS(Platform=NS(CONVERSATION="conversation")),
    "homeassistant.core": NS(HomeAssistant=object, Context=NS),
    "homeassistant.components.homeassistant": NS(exposed_entities=NS(
        async_should_expose=lambda hass, assistant, entity: entity in hass.exposed
    )),
    "homeassistant.components": NS(conversation=ASSIST, http=HTTP),
    "homeassistant.helpers": NS(
        intent=INTENT,
        network=NS(is_cloud_connection=lambda hass: hass.cloud),
        chat_session=NS(
            async_get_chat_session=lambda hass, *a, **kw: hass.session(*a, **kw)
        ),
    ),
}
COMPONENTS = str(Path(__file__).resolve().parents[1] / "custom_components")
with patch.dict(sys.modules, FAKES), patch.object(sys, "path", [COMPONENTS, *sys.path]):
    import mentat
    from mentat import phone_intent as phone

CALL_ID = "0123456789abcdef" * 2
BODY = {"question": "turn on the kitchen lights", "conversation_id": CALL_ID}


class Request(dict):
    def __init__(self, hass, body=None, *, peer="127.0.0.1", remote="127.0.0.1"):
        super().__init__(hass_user=NS(id="caller"))
        self.app = {"hass": hass}
        self.remote = remote
        self.transport = NS(get_extra_info=lambda key: (peer, 1234))
        self.headers = {}
        self.content_type = "application/json"
        if body is None:
            body = json.dumps(BODY).encode()
        self.content_length = len(body)
        self.read = AsyncMock(return_value=body)


def recognized(kind="HassTurnOn", context=None, **slots):
    return NS(
        intent=NS(name=kind),
        intent_metadata={},
        unmatched_entities={},
        context={"domain": context} if context else {},
        entities_list=[
            NS(name=k, value=v, metadata=None, is_wildcard=False)
            for k, v in slots.items()
        ],
    )


def answer(speech="Done", **kwargs):
    return NS(
        response_type=kwargs.get("response_type", "action_done"),
        failed_results=kwargs.get("failed_results", []),
        error_code=kwargs.get("error_code"),
        speech={"plain": {"speech": speech}},
    )


class Handler:
    __module__ = "homeassistant.components.intent"

    def __init__(self, kind):
        self.intent_type = kind


class PhoneIntentTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.view = phone.PhoneIntentView()
        self.hass = NS(
            cloud=False,
            http=NS(register_view=Mock()),
            config_entries=NS(async_loaded_entries=Mock(return_value=[object()])),
            session=Mock(side_effect=lambda cid, context: nullcontext(NS(conversation_id=cid))),
            handlers=[Handler(k) for k in {*phone._SCOPED, *phone._GENERIC}],
            match=Mock(return_value=NS(
                is_match=True, states=[NS(domain="light", entity_id="light.desk")]
            )),
        )
        self.user = NS(permissions=NS(check_entity=Mock(return_value=True)))
        self.handle = AsyncMock(return_value=answer())
        self.enterContext(patch.object(ASSIST, "async_handle_intents", self.handle, create=True))

    def allowed(self, result):
        return phone._allowed(self.hass, self.user, result)

    async def test_setup_and_unloaded_entry(self):
        loader = NS(async_import_module=AsyncMock(return_value=phone))
        with patch.dict(sys.modules, {"homeassistant.helpers.importlib": loader}):
            self.assertTrue(await mentat.async_setup(self.hass, {}))
        self.hass.http.register_view.assert_called_once()
        view = self.hass.http.register_view.call_args.args[0]
        self.assertEqual(view.url, "/api/mentat/phone_intent")
        self.assertTrue(view.requires_auth)
        self.hass.config_entries.async_loaded_entries.return_value = []
        with self.assertRaises(Unavailable):
            await view.post(Request(self.hass))
        self.hass.config_entries.async_loaded_entries.assert_called_with("mentat")
        self.handle.assert_not_awaited()

    async def test_missing_http_is_an_explicit_setup_failure(self):
        self.hass.http = None
        with patch.dict(sys.modules, {"homeassistant.helpers.importlib": NS(async_import_module=None)}):
            with self.assertRaisesRegex(RuntimeError, "HTTP"):
                await mentat.async_setup(self.hass, {})

    async def test_requires_direct_loopback_and_user(self):
        missing = Request(self.hass)
        missing.clear()
        proxy = Request(self.hass)
        proxy.headers["X-Forwarded-For"] = "127.0.0.1"
        for request in (
            missing, proxy, Request(self.hass, peer="10.0.0.1"),
            Request(self.hass, remote="192.0.2.1"), Request(self.hass, remote=None),
            Request(self.hass, remote="localhost"),
        ):
            with self.assertRaises(Forbidden):
                await self.view.post(request)
            request.read.assert_not_awaited()
        self.hass.cloud = True
        with self.assertRaises(Forbidden):
            await self.view.post(Request(self.hass))
        self.handle.assert_not_awaited()

    async def test_exact_payload(self):
        for key, bad in (
            ("question", ["", None, False, "   ", "a\nb", "a\r", "\u2028", "\0", "\ud800", "a" * 501]),
            ("conversation_id", [1, CALL_ID.upper(), CALL_ID[:-1], CALL_ID + "\n", "g" * 32]),
        ):
            for value in bad:
                with self.subTest(key=key, value=repr(value)), self.assertRaises(BadRequest):
                    body = json.dumps(BODY | {key: value}).encode()
                    await self.view.post(Request(self.hass, body))
        for body in (
            b"[]", b"{", b"\xff", b'{"question":"lights"}',
            json.dumps(BODY | {"area": "office"}).encode(),
            b'{"question":"one",' + json.dumps(BODY).encode()[1:],
        ):
            with self.assertRaises(BadRequest):
                await self.view.post(Request(self.hass, body))
        large = Request(self.hass, b" " * self.view.max_body_size + b"{}")
        with self.assertRaises(TooLarge):
            await self.view.post(large)
        large.read.assert_not_awaited()
        non_json = Request(self.hass)
        non_json.content_type = "text/plain"
        with self.assertRaises(UnsupportedMediaType):
            await self.view.post(non_json)
        self.handle.assert_not_awaited()
        question = "💡" * 500
        self.assertEqual(phone._parse(json.dumps(BODY | {"question": question}).encode())[0], question)

    async def test_one_strict_dispatch_with_user_and_no_satellite(self):
        result = await self.view.post(Request(self.hass, peer="::1", remote="::1"))
        self.assertEqual(result, {"status": "handled", "speech": "Done"})
        self.handle.assert_awaited_once()
        hass, turn, log = self.handle.await_args.args
        self.assertIs(hass, self.hass)
        self.assertEqual((turn.text, turn.language), (BODY["question"], "en"))
        self.assertEqual(turn.agent_id, ASSIST.HOME_ASSISTANT_AGENT)
        self.assertEqual(turn.context.user_id, "caller")
        self.assertIsNone(turn.device_id)
        self.assertIsNone(turn.satellite_id)
        self.assertEqual(turn.conversation_id, "mentat-phone-" + CALL_ID)
        self.assertEqual(log.conversation_id, turn.conversation_id)
        self.hass.session.assert_called_once_with(turn.conversation_id, context=turn.context)
        exclude = self.handle.await_args.kwargs["intent_filter"]
        self.assertFalse(exclude(recognized(area="Kitchen", domain="light")))
        self.assertTrue(exclude(recognized(name="Kitchen lights", context="light")))
        await self.view.post(Request(self.hass))
        exclude = self.handle.await_args.kwargs["intent_filter"]
        self.assertTrue(exclude(recognized(area="Kitchen", domain="lock")))

    async def test_rainforest_playlist_targets_one_authorized_player(self):
        room, group = "media_player.living_room_ma", "media_player.whole_house"
        self.user.id = "caller"
        self.hass.exposed = {room, group}
        self.hass.states = NS(get=Mock(return_value=NS(state="idle")))
        call = AsyncMock()
        self.hass.services = NS(async_call=call)
        for words, target in [
            ("Play Olive's Rainforest Mix from the living room.", room),
            ("Play Olive’s jungle sounds through the living room", room),
            ("Play Olive's rainforest playlist", group),
            ("Play rain forest sounds for Olivia on Whole House", group),
        ]:
            reply = await phone._handle(self.hass, self.user, words, CALL_ID)
            self.assertEqual(reply["status"], "handled")
            call.assert_awaited_once_with("music_assistant", "play_media", {
                "entity_id": target, "media_id": "builtin://playlist/Olive's Rainforest Music",
                "media_type": "playlist", "enqueue": "replace",
            }, blocking=True, context=NS(user_id="caller"))
            call.reset_mock()
        self.hass.exposed.remove(room)
        words = "Play Olive's jungle sounds through the living room"
        self.assertEqual((await phone._handle(self.hass, self.user, words, CALL_ID))["status"], "handled")
        self.hass.exposed.add(room)
        self.user.permissions.check_entity.return_value = False
        await phone._handle(self.hass, self.user, words, CALL_ID)
        self.user.permissions.check_entity.assert_called_with(room, "control")
        self.user.permissions.check_entity.return_value = True
        for state in [None, NS(state="unavailable")]:
            self.hass.states.get.return_value = state
            reply = await phone._handle(self.hass, self.user, words, CALL_ID)
            self.assertEqual(reply["status"], "handled")
            self.assertIn("unavailable", reply["speech"])
        self.handle.assert_not_awaited()
        self.hass.states.get.return_value = NS(state="idle")
        for text in ["Don't " + words, words + " and play jazz", "Play Olive's jungle sounds in the den"]:
            await phone._handle(self.hass, self.user, text, CALL_ID)
        call.assert_not_awaited()

    async def test_spotify_playlist_match_is_exact_and_account_scoped(self):
        room, group = "media_player.living_room_ma", "media_player.whole_house"
        self.user.id = "caller"
        self.hass.exposed = {room, group}
        self.hass.states = NS(get=Mock(return_value=NS(state="idle")))
        call = AsyncMock()
        self.hass.services = NS(async_call=call)
        providers = [NS(domain="spotify", instance_id=name, name=f"Spotify [{name} Example]",
                        available=True) for name in ["Josh", "Justin"]]

        def playlist(name, source, uri):
            return NS(name=name, uri=uri, provider_mappings=[
                NS(provider_domain="spotify", provider_instance=source, available=True, in_library=True)
            ])

        items = [playlist("Work-out", "Josh", "library://playlist/1"),
                 playlist("Workout", "Justin", "library://playlist/2"),
                 playlist("Early Bird", "Josh", "library://playlist/3")]
        listing = AsyncMock(return_value=items)
        mass = NS(providers=providers, music=NS(get_library_playlists=listing))
        self.hass.config_entries.async_loaded_entries.return_value = [NS(runtime_data=NS(mass=mass))]

        async def ask(phrase):
            result = await phone._handle(self.hass, self.user, phrase, CALL_ID)
            self.assertEqual(result["status"], "handled")
            self.handle.assert_not_awaited()
            return result["speech"]

        for phrase, target, number in [
            ("Play Josh's workout playlist through the living room.", room, 1),
            ("Play Justin’s Spotify playlist Workout on Whole House", group, 2),
            ("Play the Early Bird playlist from Spotify in the living room", room, 3),
            ("Play Justin's workout playlist", group, 2),
        ]:
            await ask(phrase)
            call.assert_awaited_once_with("music_assistant", "play_media", {
                "entity_id": target, "media_id": f"library://playlist/{number}",
                "media_type": "playlist", "enqueue": "replace",
            }, blocking=True, context=NS(user_id="caller"))
            call.reset_mock()
        for phrase in ["Play my workout playlist", "Play the workout playlist",
                       "Play Justin's Early Bird playlist", "Play the workout playlist on the patio",
                       "Play the early playlist", "Play Early Bird playlist and turn off the lights"]:
            self.assertTrue(await ask(phrase))
        listing.side_effect = TimeoutError()
        self.assertIn("confirm", await ask("Play Josh's workout playlist"))
        listing.side_effect = None
        providers.pop()
        self.assertIn("Justin", await ask("Play Justin's Workout playlist"))
        self.hass.exposed.remove(room)
        await ask("Play Josh's workout playlist in the living room")
        call.assert_not_awaited()

    def test_explicit_household_targets(self):
        for match in (
            recognized("HassGetState", domain="light", state="on"),
            recognized("HassTurnOff", area="Bedroom", domain="fan"),
            recognized("HassLightSet", floor="Upstairs", brightness=30),
            recognized("HassFanSetSpeed", area="Bedroom", percentage=50),
            recognized("HassClimateGetTemperature", area="Bedroom"),
            recognized("HassClimateSetTemperature", area="Bedroom", temperature=70),
            recognized("HassMediaPause", area="Kitchen"),
            recognized("HassSetVolume", context="media_player", name="Sonos", volume_level=20),
            recognized("HassMediaSearchAndPlay", area="Office", search_query="jazz"),
        ):
            with self.subTest(match=match):
                self.assertTrue(self.allowed(match))

    def test_no_implicit_targets_custom_sentences_or_other_actions(self):
        custom = recognized(area="Kitchen", domain="light")
        custom.intent_metadata["hass_custom_sentence"] = True
        implicit = recognized("HassMediaPause", area="Kitchen")
        implicit.entities_list[0].metadata = {"from_context": True}
        for match in (
            custom, implicit, recognized(domain="light"), recognized(area="Kitchen"),
            recognized(name="Garage"), recognized(name="all", context="light"),
            recognized("HassMediaPause"), recognized("HassClimateGetTemperature"),
            recognized("HassStartTimer", area="Kitchen"), recognized("HassToggle", domain="light"),
            recognized("SendSMS", area="Kitchen"), recognized("HassSetPosition", area="Garage"),
            recognized("HassLightSet", area="Kitchen", domain="cover"),
        ):
            with self.subTest(match=match):
                self.assertFalse(self.allowed(match))
        for domain in ("lock", "cover", "alarm_control_panel", "script", "scene", "switch", "button"):
            for kind in ("HassTurnOn", "HassTurnOff", "HassGetState"):
                self.assertFalse(self.allowed(recognized(kind, area="A", domain=domain)))
                self.assertFalse(self.allowed(recognized(kind, context=domain, name="X")))
        self.hass.handlers = [NS(intent_type="HassTurnOn")]
        self.assertFalse(self.allowed(recognized(area="A", domain="light")))

    def test_verify_actual_named_target_including_aliases(self):
        match = recognized(name="Desk lamp", context="light")
        self.assertTrue(self.allowed(match))
        constraints = self.hass.match.call_args.args[0]
        self.assertEqual(constraints.assistant, "conversation")
        self.assertEqual(constraints.name, "Desk lamp")
        self.hass.match.return_value = NS(is_match=True, states=[NS(domain="script")])
        self.assertFalse(self.allowed(match))
        self.hass.match.return_value = NS(is_match=False, states=[])
        self.assertFalse(self.allowed(match))
        sensor = NS(domain="sensor", attributes={"device_class": "humidity"})
        self.hass.match.return_value = NS(is_match=True, states=[sensor])
        query = recognized("HassGetState", name="Office humidity", context="sensor")
        self.assertTrue(self.allowed(query))
        sensor.attributes.clear()
        self.assertFalse(self.allowed(query))

    def test_control_checks_when_handler_does_not_forward_user_context(self):
        self.user.permissions.check_entity.return_value = False
        for kind, domain in (
            ("HassClimateSetTemperature", "climate"),
            ("HassSetVolumeRelative", "media_player"),
        ):
            target = NS(entity_id=f"{domain}.office", domain=domain)
            self.hass.match.return_value = NS(is_match=True, states=[target])
            self.assertFalse(self.allowed(recognized(kind, area="Office")))
            constraints = self.hass.match.call_args.args[0]
            self.assertEqual(constraints.domains, {domain})
            self.assertEqual(constraints.area_name, "Office")
            self.user.permissions.check_entity.assert_called_with(target.entity_id, "control")

    async def test_only_certain_miss_can_fall_through(self):
        self.handle.return_value = None
        self.assertEqual(await self.view.post(Request(self.hass)), {"status": "unhandled"})
        ssml = answer()
        ssml.speech = {"ssml": {"speech": "<speak>done</speak>"}}
        for response in (
            ssml, answer(" "), answer(response_type="error"), answer(error_code="unknown"),
            answer(failed_results=["partial"]), object(), TimeoutError("private"),
        ):
            self.handle.reset_mock()
            self.handle.return_value = response
            if isinstance(response, Exception):
                self.handle.side_effect = response
            self.assertEqual(await self.view.post(Request(self.hass)), {"status": "uncertain"})
            self.handle.assert_awaited_once()
        reply = phone._reply(answer("  Hi \n there " + "a" * 500, response_type="query_answer"))
        self.assertTrue(reply["speech"].startswith("Hi there "))
        self.assertEqual(len(reply["speech"]), 500)


if __name__ == "__main__":
    unittest.main()
