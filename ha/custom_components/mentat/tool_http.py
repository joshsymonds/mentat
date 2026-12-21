"""Shared request validation for Mentat's local tool endpoints."""
from ipaddress import ip_address
import re
from typing import Any

from aiohttp import web

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _loopback(request: web.Request) -> bool:
    # Check both the actual socket and HA's proxy-adjusted client address.
    peer = request.transport and request.transport.get_extra_info("peername")
    if not peer or not request.remote or "X-Forwarded-For" in request.headers:
        return False
    try:
        return ip_address(peer[0]).is_loopback and ip_address(request.remote).is_loopback
    except ValueError:
        return False
