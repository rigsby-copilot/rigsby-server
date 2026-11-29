"""Shared clipboard: text one device sends on purpose is broadcast to the profile's other online devices.

Nothing is automatic and nothing is stored: a device sends its clipboard when the user asks
(`rigsby clip`, ⌃⌥C, or a tap on the phone), the server passes the text on to every other device
connected right then, and each puts it on its own clipboard. Devices that are offline don't get it.

    laptop -> server   clip.send {text}                 -> {delivered, to}
    server -> laptop   event clip.received {text, from}
    server -> phone    /clipboard/set {text, from}
    phone  -> server   {"type": "event", "name": "clipboard"}   "I have something to send"
    server -> phone    /clipboard/outbox                -> {text}   (sealed, like every command)
    server -> phone    /clipboard/sent {delivered, to}            (so the phone can say where it went)

The phone's nudge carries no content; the text itself travels in a sealed command reply, so the
phone needs no new way to encrypt messages it starts. The activity log says only that a clipboard
was shared, never what.
"""

from __future__ import annotations

import logging
from typing import Any

from rigsby_core.channel import RemoteError
from rigsby_core.connection import OperatorError
from rigsby_server import devices

MAX_CHARS = 100_000
PHONE = "phone"

log = logging.getLogger("rigsby.server")


def clean_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RemoteError("invalid", "The clipboard is empty (only text can be shared).")
    if len(value) > MAX_CHARS:
        raise RemoteError("too_large", f"That's {len(value):,} characters; the shared clipboard takes up to {MAX_CHARS:,}.")
    return value


def _name(role: str, key_id: str, email: str = "") -> str:
    device = devices.phone(email) if role == PHONE else devices.find("laptop", key_id)
    return (device.name if device and device.name else role).strip() or role


class Clipboard:
    def __init__(self, laptops, phone, activity=None, email: str = ""):
        self.email = email   # the profile: only its devices share a clipboard
        self.laptops = laptops
        self.phone = phone
        self.activity = activity

    def from_laptop(self, key_id: str, params: dict[str, Any]) -> dict[str, Any]:
        text = clean_text(params.get("text"))
        if self.activity is not None:
            self.activity.clipboard_shared("Laptop")
        return self._broadcast(text, sender=key_id, from_name=_name("laptop", key_id))

    def from_phone(self) -> None:
        """The phone nudged us: fetch what it wants to send, broadcast it, and tell it where it went."""
        try:
            reply = self.phone.call("/clipboard/outbox", {}) or {}
        except OperatorError as e:
            log.info("Clipboard from the phone not fetched: %s", e)
            return
        try:
            text = clean_text(reply.get("text"))
        except RemoteError as e:
            self._tell_phone({"delivered": 0, "to": [], "error": e.message})
            return
        if self.activity is not None:
            self.activity.clipboard_shared("Phone")
        self._tell_phone(self._broadcast(text, sender=PHONE, from_name=_name(PHONE, "", self.email)))

    def _tell_phone(self, result: dict[str, Any]) -> None:
        try:
            self.phone.call("/clipboard/sent", result)
        except OperatorError:
            pass

    def _broadcast(self, text: str, *, sender: str, from_name: str) -> dict[str, Any]:
        to: list[str] = []
        message = {"text": text, "from": from_name}
        for key_id in self.laptops.connected():
            if key_id != sender and self.laptops.notify_one(key_id, "clip.received", message):
                to.append(_name("laptop", key_id))
        if sender != PHONE and self.phone.connected:
            try:
                self.phone.call("/clipboard/set", message)
                to.append(_name(PHONE, "", self.email))
            except OperatorError as e:
                log.info("Clipboard not delivered to the phone: %s", e)
        return {"delivered": len(to), "to": to}
