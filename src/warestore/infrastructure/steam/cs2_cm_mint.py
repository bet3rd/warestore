# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 bet3rd

"""In-process, non-destructive Steam CM logon + web access token mint.

Given a refresh token, do a CM logon (TLS WebSocket via ``GetCMListForConnect``)
and mint a web access token via ``Authentication.GenerateAccessTokenForApp``
over that AUTHENTICATED session. The caller (``Cs2Session``) builds the
``steamLoginSecure`` cookie from the token. Pure Python via ValvePython/steam
— no Node.

SAFETY: renewal is never requested (ValvePython's bundled proto has no
``renewal_type`` field, so the CM defaults to None) — the refresh token is never
rotated/consumed. This NEVER calls ``/jwt/finalizelogin`` or the token-killing
HTTP endpoints. See the ``safe-cs2-cookie-mint`` memory for the full rationale.

MUST run off the Qt thread (the caller is the account check, run on a
``QThread``): ValvePython uses gevent, whose hub is thread-local, and we never
monkey-patch, so the Qt event loop is untouched. ``steam`` is imported lazily
for the same reason.
"""

from __future__ import annotations

import base64
from contextlib import suppress
import hashlib
import json
import logging
import time

from warestore.infrastructure.steam.cm_websocket import create_websocket_client

logger = logging.getLogger(__name__)

_UM_METHOD = "Authentication.GenerateAccessTokenForApp#1"
_PROTOCOL_VERSION = 65580
_CM_ATTEMPTS = 3

# CM logon EResults that mean the refresh token itself is bad/revoked — safe to
# treat the account as dead. Everything else (TryAnotherCM, ServiceUnavailable,
# timeouts, "no response") is transient and must NEVER flag an account.
_REJECTED_ERESULTS = frozenset({"InvalidPassword", "Expired", "Revoked", "AccessDenied"})


class TokenRejectedError(Exception):
    """The CM logon rejected the refresh token (e.g. InvalidPassword / Revoked).

    Distinct from a transient failure (returned as None): this means the token is
    dead, so the caller can offer to remove the account.
    """

    def __init__(self, eresult: str):
        super().__init__(eresult)
        self.eresult = eresult


class CmLogonError(Exception):
    """Transient CM failure (no CM reachable / no logon response). Never means
    the token is bad."""


class RateLimitedError(CmLogonError):
    """Steam refused the logon with RateLimitExceeded: too many sign-ins from
    this IP. Retrying only extends the block, so callers stop and tell the user."""


def _clean_token(raw: str) -> str:
    """Bare JWT from the app's ``username----<JWT>`` format (or a plain JWT).
    Without this the prefix rides along and the CM rejects it (InvalidPassword)."""
    raw = (raw or "").strip()
    if "----" in raw:
        raw = raw.rsplit("----", 1)[-1]
    return raw.strip()


def _jwt_sub(token: str) -> int:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return int(json.loads(base64.urlsafe_b64decode(payload))["sub"])


def _machine_id(seed: str) -> bytes:
    """Steam machine-id KV MessageObject with 3 sha1 hashes (values arbitrary)."""
    def cstr(s: str) -> bytes:
        return s.encode("utf-8") + b"\x00"

    def sha(tag: str) -> bytes:
        return cstr(hashlib.sha1((tag + seed).encode()).hexdigest())

    return (
        b"\x00" + cstr("MessageObject")
        + b"\x01" + cstr("BB3") + sha("BB3")
        + b"\x01" + cstr("FF2") + sha("FF2")
        + b"\x01" + cstr("3B3") + sha("3B3")
        + b"\x08\x08"
    )


def _wait_logon_response(client, msg, timeout: float):
    """Send ``ClientLogon`` and wait for ``ClientLogOnResponse``, waking early
    if the CM drops the connection without replying."""
    from steam.enums.emsg import EMsg

    if not (
        hasattr(client, "once")
        and hasattr(client, "remove_listener")
        and hasattr(client, "EVENT_DISCONNECTED")
    ):
        client.send(msg)
        return client.wait_msg(EMsg.ClientLogOnResponse, timeout=timeout)

    import gevent
    from gevent.event import AsyncResult

    done = AsyncResult()
    grace_timer = None

    def on_disconnect():
        nonlocal grace_timer
        # Wait one tick so a ClientLogOnResponse queued right before
        # _handle_logon's synchronous disconnect resolves first.
        grace_timer = gevent.spawn_later(0.05, lambda: done.ready() or done.set(None))

    client.once(EMsg.ClientLogOnResponse, done)
    client.once(client.EVENT_DISCONNECTED, on_disconnect)
    try:
        client.send(msg)
        got = done.get(timeout=timeout)
        return got[0] if isinstance(got, tuple) else got
    except gevent.Timeout:
        return None
    finally:
        if grace_timer is not None:
            grace_timer.kill(block=False)
        with suppress(KeyError):
            client.remove_listener(EMsg.ClientLogOnResponse, done)
        with suppress(KeyError):
            client.remove_listener(client.EVENT_DISCONNECTED, on_disconnect)


def _token_logon(client, refresh_token: str, steamid: int, timeout: float = 30):
    """Secure the channel, send a ClientLogon carrying the refresh token in
    access_token (field 108). Returns the ClientLogOnResponse or None."""
    from steam.core.msg import MsgProto
    from steam.enums import EResult
    from steam.enums.emsg import EMsg
    from steam.steamid import SteamID

    if client._pre_login() != EResult.OK:  # waits for EVENT_CHANNEL_SECURED
        return None
    msg = MsgProto(EMsg.ClientLogon)
    msg.header.steamid = SteamID(steamid).as_64
    b = msg.body
    b.protocol_version = _PROTOCOL_VERSION
    b.client_os_type = 20  # Windows10
    b.client_language = "english"
    b.should_remember_password = True
    b.supports_rate_limit_response = True
    b.chat_mode = 2
    b.machine_name = ""
    try:
        b.obfuscated_private_ip.v4 = 0
    except Exception:  # noqa: BLE001 - field shape varies by proto build
        pass
    b.machine_id = _machine_id(str(steamid))
    b.access_token = refresh_token
    return _wait_logon_response(client, msg, timeout=timeout)


def open_cm_client(refresh_token: str, deadline: float | None = None):
    """Connect and log on with the refresh token, appearing OFFLINE.

    Returns ``(client, steamid64, clean_token)``; the caller must disconnect.
    ValvePython's ``SteamClient`` defaults to ``persona_state = Online`` and
    sends it automatically on logon (builtins/user.py), so it is set to Offline
    first: no status is sent and friends never see the account come online.
    Raises ``TokenRejectedError`` for a dead token, ``CmLogonError`` otherwise
    (including when ``deadline`` — a ``time.monotonic()`` value — has passed).
    """
    from steam.enums import EPersonaState, EResult

    token = _clean_token(refresh_token)
    if not token:
        raise CmLogonError("empty token")
    try:
        steamid = _jwt_sub(token)
    except Exception as exc:  # noqa: BLE001
        raise CmLogonError("could not decode steamid from token") from exc

    client = create_websocket_client()
    client.persona_state = EPersonaState.Offline
    last_reason = "could not connect"
    for attempt in range(1, _CM_ATTEMPTS + 1):
        if deadline is not None and time.monotonic() >= deadline:
            raise CmLogonError("time limit")
        # retry is finite: ValvePython's default (retry=0) means "retry forever"
        # (steam/core/cm.py), which would hang this call when CM ports are
        # blocked or there's no network. connect() returns False on failure —
        # None only means "already connecting" — so that's what we check.
        if not client.connected and not client.connect(retry=4):
            last_reason = "could not connect"
            logger.debug("cm-logon: attempt %d could not connect to a CM", attempt)
            continue
        timeout = 30.0
        if deadline is not None:
            timeout = max(1.0, min(30.0, deadline - time.monotonic()))
        resp = _token_logon(client, token, steamid, timeout=timeout)
        if resp is not None and resp.body.eresult == EResult.OK:
            return client, steamid, token
        reason = (EResult(resp.body.eresult).name if resp is not None
                  and resp.body.eresult in EResult._value2member_map_ else "no response")
        last_reason = reason
        logger.debug("cm-logon: attempt %d failed (%s)", attempt, reason)
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        if reason in _REJECTED_ERESULTS:
            raise TokenRejectedError(reason)
        if reason == "RateLimitExceeded":
            raise RateLimitedError(reason)
    raise CmLogonError(f"CM logon failed after {_CM_ATTEMPTS} attempts ({last_reason})")


def mint_access_token(client, token: str, steamid: int) -> str | None:
    """Web access token over an authenticated session. Renewal is never requested,
    so the refresh token is never rotated."""
    from steam.enums import EResult

    um = client.send_um_and_wait(_UM_METHOD, {"refresh_token": token, "steamid": steamid}, timeout=15)
    if um is None or um.header.eresult != EResult.OK:
        reason = (EResult(um.header.eresult).name if um is not None
                  and um.header.eresult in EResult._value2member_map_ else "no response")
        logger.warning("cs2-mint: GenerateAccessTokenForApp failed (%s)", reason)
        return None
    if getattr(um.body, "refresh_token", ""):  # must never happen (renewal not requested)
        logger.error("cs2-mint: CM returned a rotated refresh token — aborting to be safe")
        return None
    return getattr(um.body, "access_token", "") or None
