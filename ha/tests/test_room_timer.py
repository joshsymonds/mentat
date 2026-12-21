"""Use the installed Home Assistant interpreter to also exercise real alarms."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "mentat"))
from room_timer import timer_request


class Timers(unittest.IsolatedAsyncioTestCase):
    async def test_scope_and_ambiguity(self):
        async def cancel(timer_id):
            del manager.timers[timer_id]

        async def update(timer_id, duration):
            manager.timers[timer_id].seconds_left += int(duration.total_seconds())

        def make(device):
            return SimpleNamespace(device_id=device, seconds_left=180, name='tea', is_active=True,
                                   conversation_command=None)
        manager = SimpleNamespace(timers={'a': make('room'), 'b': make('room'), 'c': make('other')},
                                  async_add_time=update, async_cancel_timer=cancel)
        async def call(op, **data):
            return await timer_request(manager, 'room', {'operation': op, **data}, None)
        self.assertFalse((await call('cancel', label='tea'))['ok'])
        self.assertFalse((await call('cancel', id='c'))['ok'])
        self.assertFalse((await call('update', id='a', deltaSeconds=-181))['ok'])
        self.assertTrue((await call('cancel', id='a'))['ok'])
        self.assertTrue((await call('update', seconds=90))['ok'])
        self.assertTrue((await call('update', deltaSeconds=30))['ok'])
        self.assertEqual(manager.timers['b'].seconds_left, 120)
        self.assertEqual(manager.timers['c'].seconds_left, 180)
        self.assertIn('tea', (await call('list'))['detail'])
        for args in ({'seconds': True}, {'seconds': -3}, {'seconds': 100000},
                     {'seconds': 5, 'conversation_command': 'open door'}):
            self.assertFalse((await call('start', **args))['ok'])


async def installed_check():
    from homeassistant.core import HomeAssistant, Context
    from homeassistant.components.intent.timers import TimerManager, TimerEventType
    with tempfile.TemporaryDirectory() as root:
        hass = HomeAssistant(root)
        from homeassistant.helpers import device_registry as dr
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
        m = TimerManager(hass)
        events = []
        m.register_handler('room', lambda event, info: events.append(event))
        async def run(operation, **args):
            result = await timer_request(m, 'room', dict(operation=operation, **args), Context())
            assert result['ok'], result
        await run('start', label='tea', seconds=127)
        await run('update', deltaSeconds=1)
        await run('cancel')
        assert events == [TimerEventType.STARTED, TimerEventType.UPDATED, TimerEventType.CANCELLED], events
        print('Room alarm verified')


if __name__ == '__main__':
    asyncio.run(installed_check())
