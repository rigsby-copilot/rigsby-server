"""The server's side of signing a device in with an emailed code (protocol: rigsby_core/enroll.py).

One connection is one sign-in: the code and the server's ECDH key exist only in memory for this
connection, for at most CODE_TTL_S, and allow MAX_ATTEMPTS tries. Codes go only to emails on the
profile (profile.py); any other email gets the same `code_sent` reply but no mail, and can never
verify. Sending is rate-limited per email and overall, so the endpoint cannot be used to flood an
inbox or the Resend account.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from typing import Any, Callable

from rigsby_core import crypto
from rigsby_core.enroll import (CODE_TTL_S, MAX_ATTEMPTS, EnrollError, confirm, derive_key, new_code, new_keypair,
                                normalize_email)
from rigsby_server import devices, profile
from rigsby_server.mail import MailError

START_TIMEOUT_S = 30
PER_EMAIL_GAP_S = 30          # at most one code per email every 30 s
PER_EMAIL_PER_HOUR = 6
GLOBAL_PER_HOUR = 40
NAME_RE = re.compile(r"[^\w .'()-]")

log = logging.getLogger("rigsby.server")


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._per_email: dict[str, deque[float]] = defaultdict(deque)
        self._all: deque[float] = deque()

    def allow(self, email: str) -> str | None:
        """None if a code may be sent now, else why not."""
        now = self.clock()
        with self._lock:
            sent, everyone = self._per_email[email], self._all
            for q in (sent, everyone):
                while q and now - q[0] > 3600:
                    q.popleft()
            if sent and now - sent[-1] < PER_EMAIL_GAP_S:
                return f"Wait {int(PER_EMAIL_GAP_S - (now - sent[-1])) + 1} s before asking for another code."
            if len(sent) >= PER_EMAIL_PER_HOUR or len(everyone) >= GLOBAL_PER_HOUR:
                return "Too many codes requested; try again in an hour."
            sent.append(now)
            everyone.append(now)
            return None


class Enrollment:
    def __init__(self, mailer, activity=None, limiter: RateLimiter | None = None):
        self.mailer = mailer
        self.activity = activity
        self.limiter = limiter or RateLimiter()

    def handle(self, ws) -> None:
        try:
            self._run(ws)
        except EnrollError as e:
            _send(ws, {"type": "error", "code": e.code, "message": e.message})
        except Exception as e:  # noqa: BLE001 - closed or garbage
            log.info("Sign-in connection ended: %s", e)

    def _run(self, ws) -> None:
        start = _recv(ws, START_TIMEOUT_S)
        role = start.get("role")
        if start.get("type") != "start" or role not in devices.ROLES:
            raise EnrollError("invalid", "Expected a sign-in request.")
        email = normalize_email(str(start.get("email", "")))
        name = NAME_RE.sub("", str(start.get("name") or role))[:40].strip() or role
        try:
            device_pub = crypto.unb64(str(start.get("device_pub", "")))
        except ValueError as e:
            raise EnrollError("invalid", "Malformed public key.") from e
        if self.mailer is None:
            raise EnrollError("mail_not_configured", "This server cannot send email yet (RESEND_API_KEY is not set).")
        why = self.limiter.allow(email)
        if why:
            raise EnrollError("rate_limited", why)

        private, server_pub = new_keypair()
        code = new_code()
        allowed = profile.allowed(email)
        if allowed:
            try:
                self.mailer.send_code(email, code, role, CODE_TTL_S // 60)
            except MailError as e:
                log.warning("Sign-in code for a %s not sent: %s", role, e)
                raise EnrollError("mail_failed", "The server could not send the email; try again later.") from e
        else:
            log.warning("Sign-in requested for an email that is not on the profile (no code sent)")
        _send(ws, {"type": "code_sent", "server_pub": crypto.b64(server_pub), "expires_in": CODE_TTL_S})

        deadline = time.monotonic() + CODE_TTL_S
        attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EnrollError("expired", "The code expired; start again.")
            message = _recv(ws, remaining)
            if message.get("type") != "verify":
                raise EnrollError("invalid", "Expected the code.")
            attempts += 1
            key = derive_key(private, device_pub, email=email, code=code, device_pub=device_pub, server_pub=server_pub)
            if allowed and crypto.proofs_equal(str(message.get("confirm", "")), confirm(key, "device")):
                device = devices.add(role, key, name, email=email)
                log.info("Signed in a %s (%s) with an emailed code", role, device.key_id)
                if self.activity is not None:
                    self.activity.signed_in(role)
                _send(ws, {"type": "enrolled", "confirm": confirm(key, "server"), "key_id": device.key_id})
                return
            left = MAX_ATTEMPTS - attempts
            if self.activity is not None:
                self.activity.sign_in_refused(role)
            if left <= 0:
                raise EnrollError("too_many_attempts", "Too many wrong codes; start again.")
            _send(ws, {"type": "error", "code": "wrong_code", "message": f"Wrong code ({left} tries left).",
                       "attempts_left": left})


def _send(ws, message: dict[str, Any]) -> None:
    try:
        ws.send(json.dumps(message))
    except Exception:  # noqa: BLE001
        pass


def _recv(ws, timeout: float) -> dict[str, Any]:
    try:
        message = json.loads(ws.recv(timeout=timeout))
    except TimeoutError as e:
        raise EnrollError("expired", "Took too long; start again.") from e
    except (ValueError, TypeError) as e:
        raise EnrollError("invalid", "Malformed message.") from e
    if not isinstance(message, dict):
        raise EnrollError("invalid", "Malformed message.")
    return message
