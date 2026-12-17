# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 bet3rd

"""WebSocket CM transport for ValvePython/steam's ``SteamClient``.

``steam`` 1.4.4 talks to Steam's CM servers over raw TCP only. Since December
2026 the CMs answer a logon on that transport with ``ServiceUnavailable`` while
the same ``ClientLogon`` over a CM WebSocket is served, so this module supplies
the missing transport and leaves ``steam`` itself untouched. Three things
differ from TCP:

* Framing — one Steam message per binary WebSocket frame, no ``VT01`` header.
* Security — TLS (``wss://``) replaces the AES ``ChannelEncrypt`` handshake, so
  ``channel_secured`` is set on connect and ``ClientLogon`` goes out at once.
* Threading — websocket-client blocks in ``recv()``, which inside a greenlet
  would freeze every other greenlet, the writer included. The frame reader is
  therefore a plain thread that hands frames to gevent through
  ``loop.run_callback_threadsafe()``; the writer stays the ``Connection``
  greenlet. Nothing is monkey-patched, so the Qt event loop is untouched.

Import lazily, from the worker thread, like ``steam`` itself.
"""

from __future__ import annotations

import logging
import threading
from collections import deque

import gevent
import websocket
from gevent import get_hub
from steam import webapi
from steam.client import SteamClient
from steam.core.connection import Connection
from steam.enums import EResult

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 15  #: seconds for the TLS + WebSocket handshake
_WSS_PATH = "/cmsocket/"


def _websocket_servers() -> list[tuple[str, int]]:
    """CM WebSocket endpoints from Steam's directory, as ``(host, port)``."""
    resp = webapi.get("ISteamDirectory", "GetCMList", 1, params={"cellid": 0, "http_timeout": 3})
    response = resp.get("response") or {}
    result = response.get("result")
    if result != EResult.OK:
        raise RuntimeError(f"GetCMList returned {result}")
    servers = []
    for endpoint in response.get("serverlist_websockets") or []:
        host, _, port = endpoint.rpartition(":")
        if host and port.isdigit():
            servers.append((host, int(port)))
    return servers


class WebSocketConnection(Connection):
    """``steam.core.connection.Connection`` over ``wss://<host>:<port>/cmsocket/``."""

    def __init__(self):
        super().__init__()
        self.ws = None
        self._thread: threading.Thread | None = None
        self._pending: deque[bytes | None] = deque()  # from the reader thread; None = closed by the peer
        self._loop = None

    def connect(self, server_addr):
        host, port = server_addr
        url = f"wss://{host}:{port}{_WSS_PATH}"
        logger.debug("Attempting connection to %s", url)
        try:
            self.ws = websocket.create_connection(url, timeout=CONNECT_TIMEOUT, enable_multithread=True)
        except Exception as exc:  # noqa: BLE001 - any failure means this CM is unusable
            logger.debug("Connection to %s failed: %r", url, exc)
            return False
        self.ws.settimeout(None)  # the reader thread blocks until a frame arrives
        self.socket = self.ws.sock
        self.server_addr = server_addr
        self.recv_queue.queue.clear()
        self._pending.clear()
        self._loop = get_hub().loop
        self._reader = None  # read on a thread (see _thread_reader), not a greenlet
        self._writer = gevent.spawn(self._writer_loop)
        self._thread = threading.Thread(target=self._thread_reader, name="warestore-cm-ws", daemon=True)
        self._thread.start()
        logger.debug("Connected.")
        self.event_connected.set()
        return True

    def disconnect(self):
        if not self.event_connected.is_set():
            return
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - best-effort close frame; the socket is closed below anyway
                pass
        super().disconnect()

    def _writer_loop(self):
        while True:
            message = self.send_queue.get()
            try:
                self.ws.send_binary(message)  # one message per frame: no VT01 header
            except Exception:  # noqa: BLE001
                logger.debug("Connection error (writer).")
                self.disconnect()
                return

    def _thread_reader(self):
        """Plain thread: block on the socket, then wake the hub with what arrived."""
        ws = self.ws
        while True:
            try:
                opcode, data = ws.recv_data()  # answers the server's pings itself
            except Exception:  # noqa: BLE001 - closed here, or dropped by the peer
                break
            if opcode == websocket.ABNF.OPCODE_BINARY:
                self._pending.append(data)
                self._loop.run_callback_threadsafe(self._drain)
            elif opcode == websocket.ABNF.OPCODE_CLOSE:
                break
        self._pending.append(None)
        self._loop.run_callback_threadsafe(self._drain)

    def _drain(self):
        """Hub side of the bridge: moves the reader thread's frames into the queue."""
        while self._pending:
            frame = self._pending.popleft()
            if frame is None:
                logger.debug("Connection closed by peer.")
                self.disconnect()
                return
            self.recv_queue.put(frame)


class WebSocketSteamClient(SteamClient):
    """``SteamClient`` over :class:`WebSocketConnection` — the only transport
    Steam still serves logons on."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connection = WebSocketConnection()

    def connect(self, retry=0, delay=0):
        if len(self.cm_servers) == 0 and not self._load_websocket_servers():
            return False  # never fall back to ValvePython's TCP bootstrap
        connected = super().connect(retry=retry, delay=delay)
        if connected:
            # wss already secures the channel: no ChannelEncrypt handshake to wait for
            self.channel_secured = True
            self.emit(self.EVENT_CHANNEL_SECURED)
        return connected

    def _load_websocket_servers(self) -> bool:
        try:
            servers = _websocket_servers()
        except Exception as exc:  # noqa: BLE001 - directory unreachable or malformed
            logger.debug("CM directory fetch failed: %r", exc)
            return False
        if not servers:
            logger.debug("CM directory lists no WebSocket servers")
            return False
        self.cm_servers.clear()
        self.cm_servers.merge_list(servers)
        return True

    def _handle_cm_list(self, msg):
        # ClientCMList carries TCP CM addresses, which this transport can't use;
        # letting the base class install them would break the next connect().
        pass


def new_cm_client() -> WebSocketSteamClient:
    """The client the account check logs on with."""
    return WebSocketSteamClient()
