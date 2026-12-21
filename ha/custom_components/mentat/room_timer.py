"""Operate native timers on the satellite bound to this conversation."""
from datetime import timedelta
import json


async def timer_request(manager, device, data, context):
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
    def timers():
        return {key: timer for key, timer in manager.timers.items()
                if timer.device_id == device and not timer.conversation_command}

    available = timers()
    if op == "start":
        if timer_id or delta or not seconds:
            return invalid
        if len(available) >= 16:
            return error("Too many timers.")
        hours, rem = divmod(seconds, 3600)
        minutes, secs = divmod(rem, 60)
        manager.start_timer(device, hours or None, minutes or None, secs or None,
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
            await manager.async_cancel_timer(key)
        else:
            if bool(delta) == bool(seconds):
                return invalid
            remaining = timer.seconds_left
            change = delta if delta else seconds - remaining
            if remaining == 0 or not 0 < remaining + change <= 86400:
                return invalid
            await manager.async_add_time(key, timedelta(seconds=change))
    elif op != "list" or label or timer_id or seconds or delta:
        return invalid

    return {"ok": True, "detail": json.dumps([
        {"id": key, "label": (timer.name or "")[:64], "seconds": timer.seconds_left,
         "active": timer.is_active} for key, timer in timers().items()
    ], ensure_ascii=False)}
