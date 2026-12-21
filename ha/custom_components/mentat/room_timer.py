"""Operate native timers on the satellite bound to this conversation."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from math import ceil


@dataclass(frozen=True)
class _Timer:
    name: str | None
    remaining: timedelta
    active: bool


def _timers(owner, legacy_device):
    if legacy_device is not None:
        return {
            key: _Timer(timer.name, timedelta(seconds=timer.seconds_left), timer.is_active)
            for key, timer in owner.timers.items()
            if timer.device_id == legacy_device and not timer.conversation_command
        }
    # TimerStatus is a StrEnum. Finished and cancelled items stay in HA's archive.
    now = datetime.now(timezone.utc)
    return {
        item.timer_id: _Timer(item.name, item.remaining_at(now), item.status == "active")
        for item in owner.timers if item.status in ("active", "paused")
    }


async def timer_request(owner, legacy_device, data, context):
    """Use the bound list, or scope a legacy TimerManager to its registered device."""
    def error(detail):
        return {"ok": False, "detail": detail}

    invalid = error("Invalid timer request.")
    if not isinstance(data, dict) or set(data) - {"operation", "label", "seconds", "deltaSeconds", "id"}:
        return invalid
    op = data.get("operation")
    seconds, delta = data.get("seconds"), data.get("deltaSeconds")
    label, timer_id = data.get("label"), data.get("id")
    for text in (label, timer_id):
        if text is not None and (not isinstance(text, str) or not text.strip()
                                 or len(text) > 64 or not text.isprintable()):
            return invalid
    if seconds is not None and (type(seconds) is not int or not 0 < seconds <= 86400):
        return invalid
    if delta is not None and (type(delta) is not int or not 0 < abs(delta) <= 86400):
        return invalid

    available = _timers(owner, legacy_device)
    if op == "start":
        if timer_id or delta or not seconds:
            return invalid
        if len(available) >= 16:
            return error("Too many timers.")
        if legacy_device is None:
            owner.async_set_context(context)
            await owner.async_create_timer(name=label, duration=timedelta(seconds=seconds))
        else:
            hours, rem = divmod(seconds, 3600)
            minutes, secs = divmod(rem, 60)
            owner.start_timer(legacy_device, hours or None, minutes or None, secs or None,
                              "en", name=label, context=context)
    elif op in ("update", "cancel"):
        matches = [(key, timer) for key, timer in available.items()
                   if (not timer_id or timer_id == key)
                   and (not label or label.casefold() == (timer.name or "").casefold())]
        if len(matches) != 1:
            return error("No matching timer." if not matches else "Several timers match. Ask which one.")
        key, timer = matches[0]
        if op == "cancel":
            if delta or seconds:
                return invalid
            if legacy_device is None:
                owner.async_set_context(context)
            await owner.async_cancel_timer(key)
        else:
            if bool(delta) == bool(seconds):
                return invalid
            remaining = timer.remaining
            change = timedelta(seconds=delta) if delta else timedelta(seconds=seconds) - remaining
            if not remaining or not timedelta(0) < remaining + change <= timedelta(days=1):
                return invalid
            if legacy_device is None:
                owner.async_set_context(context)
            await owner.async_add_time(key, change)
    elif op != "list" or label or timer_id or seconds or delta:
        return invalid

    if op != "list":
        available = _timers(owner, legacy_device)
    return {"ok": True, "detail": json.dumps([
        {"id": key, "label": (timer.name or "")[:64], "seconds": ceil(timer.remaining.total_seconds()),
         "active": timer.active} for key, timer in available.items()
    ], ensure_ascii=False)}
