# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 bet3rd

"""WebSocket CM transport for ValvePython's ``SteamClient``.

Steam retired its legacy TCP CM logon path (``GetCMList`` v1 servers on port
27017 now return ``ServiceUnavailable`` or close the socket). Modern Steam
clients discover WebSocket endpoints via ``ISteamDirectory/GetCMListForConnect``
and speak raw serialized Steam packets over ``wss://<endpoint>/cmsocket/``
without ``ChannelEncryptRequest`` (TLS secures the transport).

All ``gevent`` and ``steam`` imports are lazy so importing this module on the Qt
thread never touches gevent's thread-local hub.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import struct
from collections import defaultdict
from time import time

import requests

logger = logging.getLogger(__name__)

_CM_LIST_URL = "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_HTTP_HEADER_BYTES = 16 * 1024
_HANDSHAKE_TIMEOUT = 10.0

_OP_CONTINUATION = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


def _parse_endpoint(endpoint: str) -> tuple[str, int] | None:
    endpoint = (endpoint or "").strip()
    if not endpoint:
        return None
    if ":" in endpoint:
        host, port_str = endpoint.rsplit(":", 1)
        try:
            return host.strip(), int(port_str)
        except ValueError:
            return None
    return endpoint, 443


def fetch_websocket_cm_servers(cell_id: int = 0, timeout: float = 5.0) -> list[tuple[str, int]]:
    """Fetch WebSocket CM ``(host, port)`` tuples ordered by Steam's ``wtd_load``."""
    resp = requests.get(
        _CM_LIST_URL,
        params={"cellid": cell_id, "cmtype": "websockets"},
        timeout=timeout,
    )
    resp.raise_for_status()
    body = resp.json().get("response") or {}
    if not body.get("success"):
        return []
    entries = [
        e for e in (body.get("serverlist") or [])
        if e.get("type") == "websockets"
    ]
    global_entries = [e for e in entries if e.get("realm") == "steamglobal"]
    chosen = global_entries or entries

    servers: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for entry in chosen:
        parsed = _parse_endpoint(entry.get("endpoint") or entry.get("legacy_endpoint") or "")
        if parsed and parsed not in seen:
            seen.add(parsed)
            servers.append(parsed)
    return servers


def _apply_mask(data: bytes, mask: bytes) -> bytes:
    return bytes(b ^ mask[i & 3] for i, b in enumerate(data))


def _encode_ws_frame(opcode: int, payload: bytes, mask: bytes | None = None) -> bytes:
    """Encode a masked RFC 6455 WebSocket frame."""
    mask_bytes = mask if mask is not None else os.urandom(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_bytes)
    return bytes(header) + _apply_mask(payload, mask_bytes)


def _build_ws_upgrade_request(host: str, port: int, key: str) -> bytes:
    return (
        f"GET /cmsocket/ HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n"
        f"\r\n"
    ).encode("ascii")


def _expected_ws_accept(key: str) -> str:
    digest = hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _validate_ws_handshake(header_bytes: bytes, key: str) -> bool:
    lines = header_bytes.decode("latin-1").split("\r\n")
    if not lines:
        return False
    status_parts = lines[0].split(" ", 2)
    if len(status_parts) < 2 or not status_parts[0].startswith("HTTP/") or status_parts[1] != "101":
        return False
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    return headers.get("sec-websocket-accept") == _expected_ws_accept(key)


class WebSocketCMServerList:
    """Drop-in replacement for ValvePython's ``CMServerList`` using WebSocket CMs."""

    Good = 1
    Bad = 2
    last_updated = 0
    cell_id = 0
    bad_timestamp = 300

    def __init__(self, fetcher=fetch_websocket_cm_servers) -> None:
        self._fetcher = fetcher
        self.list: dict[tuple[str, int], dict] = defaultdict(dict)

    def __len__(self) -> int:
        return len(self.list)

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}: {len(self)} servers>"

    def clear(self) -> None:
        self.list.clear()

    def bootstrap_from_webapi(self, cell_id: int = 0) -> bool:
        try:
            servers = self._fetcher(cell_id=cell_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ws-cm: GetCMListForConnect failed: %s", type(exc).__name__)
            return False
        if not servers:
            return False
        self.clear()
        self.cell_id = cell_id
        self.merge_list(servers)
        return True

    def bootstrap_from_dns(self) -> bool:
        # Legacy cm0.steampowered.com resolves port-27017 TCP CMs, not WebSockets.
        return False

    def __iter__(self):
        good = [addr for addr, meta in self.list.items() if meta.get("quality") == self.Good]
        if not good and self.list:
            self.reset_all()
            good = list(self.list.keys())
        return iter(good)

    def reset_all(self) -> None:
        for addr in self.list:
            self.mark_good(addr)

    def mark_good(self, server_addr) -> None:
        self.list[server_addr].update({"quality": self.Good, "timestamp": time()})

    def mark_bad(self, server_addr) -> None:
        if server_addr is not None:
            self.list[server_addr].update({"quality": self.Bad, "timestamp": time()})

    def merge_list(self, new_list) -> None:
        for addr in new_list:
            if addr not in self.list:
                self.mark_good(addr)
        self.last_updated = int(time())


class WebSocketConnection:
    """gevent-cooperative TLS WebSocket connection compatible with ``CMClient``."""

    def __init__(self) -> None:
        import gevent.event
        import gevent.queue

        self.socket = None
        self.server_addr = None
        self._reader = None
        self._writer = None
        self._readbuf = b""
        self._fragment_opcode: int | None = None
        self._fragment_buf = bytearray()
        self.send_queue = gevent.queue.Queue()
        self.recv_queue = gevent.queue.Queue()
        self.event_connected = gevent.event.Event()

    @property
    def local_address(self) -> str:
        if self.socket is None:
            return "0.0.0.0"
        return self.socket.getsockname()[0]

    def connect(self, server_addr: tuple[str, int]) -> bool:
        import gevent
        import gevent.socket
        import gevent.ssl

        host, port = server_addr
        logger.debug("ws-cm: connecting to %s:%s", host, port)
        tls_sock = None
        try:
            raw_sock = gevent.socket.create_connection((host, port), timeout=_HANDSHAKE_TIMEOUT)
            ctx = gevent.ssl.SSLContext(gevent.ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_default_certs()
            tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            tls_sock.sendall(_build_ws_upgrade_request(host, port, key))

            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = tls_sock.recv(4096)
                if not chunk:
                    raise EOFError("closed during WebSocket handshake")
                buf.extend(chunk)
                if len(buf) > _MAX_HTTP_HEADER_BYTES:
                    raise ValueError("WebSocket handshake headers too large")

            split_at = buf.index(b"\r\n\r\n")
            header_bytes = bytes(buf[:split_at])
            extra = bytes(buf[split_at + 4:])
            if not _validate_ws_handshake(header_bytes, key):
                raise ValueError("invalid WebSocket handshake response")
            tls_sock.settimeout(None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ws-cm: connect to %s:%s failed (%s)", host, port, type(exc).__name__)
            if tls_sock is not None:
                try:
                    tls_sock.close()
                except OSError:
                    pass
            return False

        self.socket = tls_sock
        self.server_addr = server_addr
        self._readbuf = extra
        self._fragment_opcode = None
        self._fragment_buf.clear()
        self.send_queue.queue.clear()
        self.recv_queue.queue.clear()
        self.event_connected.set()

        if self._readbuf and not self._read_packets():
            self.disconnect()
            return False

        self._reader = gevent.spawn(self._reader_loop)
        self._writer = gevent.spawn(self._writer_loop)
        return True

    def disconnect(self) -> None:
        import gevent

        if not self.event_connected.is_set():
            return
        self.event_connected.clear()
        self.server_addr = None

        current = gevent.getcurrent()
        if self._reader and self._reader is not current:
            self._reader.kill(block=False)
        self._reader = None
        if self._writer and self._writer is not current:
            self._writer.kill(block=False)
        self._writer = None

        self._readbuf = b""
        self._fragment_opcode = None
        self._fragment_buf.clear()
        self.send_queue.queue.clear()
        # Do not clear recv_queue: already-decoded frames (e.g. a
        # ClientLogOnResponse sent right before a Close frame) must drain
        # before StopIteration ends CMClient._recv_messages.
        self.recv_queue.put(StopIteration)

        if self.socket is not None:
            try:
                self.socket.close()
            except OSError:
                pass
            self.socket = None

    def __iter__(self):
        return self.recv_queue

    def put_message(self, message: bytes) -> None:
        self.send_queue.put((_OP_BINARY, message))

    def _writer_loop(self) -> None:
        while self.event_connected.is_set():
            opcode, payload = self.send_queue.get()
            frame = _encode_ws_frame(opcode, payload)
            try:
                self.socket.sendall(frame)
            except OSError:
                logger.debug("ws-cm: writer error")
                self.disconnect()
                return

    def _reader_loop(self) -> None:
        while self.event_connected.is_set():
            try:
                data = self.socket.recv(16384)
            except OSError:
                data = b""
            if not data:
                logger.debug("ws-cm: reader closed")
                self.disconnect()
                return
            self._readbuf += data
            if not self._read_packets():
                self.disconnect()
                return

    def _read_packets(self) -> bool:
        """Consume complete WebSocket frames from ``self._readbuf``.
        Returns False when a Close frame was received."""
        buf = self._readbuf
        while len(buf) >= 2:
            b1, b2 = buf[0], buf[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            pos = 2

            if length == 126:
                if len(buf) < pos + 2:
                    break
                (length,) = struct.unpack_from("!H", buf, pos)
                pos += 2
            elif length == 127:
                if len(buf) < pos + 8:
                    break
                (length,) = struct.unpack_from("!Q", buf, pos)
                pos += 8

            mask = b""
            if masked:
                if len(buf) < pos + 4:
                    break
                mask = buf[pos:pos + 4]
                pos += 4

            if len(buf) < pos + length:
                break

            payload = buf[pos:pos + length]
            buf = buf[pos + length:]
            if masked:
                payload = _apply_mask(payload, mask)

            if opcode == _OP_CLOSE:
                self._readbuf = buf
                return False
            if opcode == _OP_PING:
                self.send_queue.put((_OP_PONG, payload))
                continue
            if opcode == _OP_PONG:
                continue

            if opcode in (_OP_BINARY, _OP_TEXT):
                if fin:
                    self._fragment_opcode = None
                    self._fragment_buf.clear()
                    self.recv_queue.put(payload)
                else:
                    self._fragment_opcode = opcode
                    self._fragment_buf = bytearray(payload)
            elif opcode == _OP_CONTINUATION and self._fragment_opcode is not None:
                self._fragment_buf.extend(payload)
                if fin:
                    self.recv_queue.put(bytes(self._fragment_buf))
                    self._fragment_opcode = None
                    self._fragment_buf.clear()

        self._readbuf = buf
        return True


def _build_websocket_client_class(base_cls):
    import gevent

    class WebSocketSteamClient(base_cls):
        def __init__(self) -> None:
            super().__init__()
            self.connection = WebSocketConnection()
            self.cm_servers = WebSocketCMServerList()

        def connect(self, *args, **kwargs):
            ok = super().connect(*args, **kwargs)
            if ok and not self.channel_secured:
                self.channel_secured = True
                self.emit(self.EVENT_CHANNEL_SECURED)
            return ok

        def _recv_messages(self) -> None:
            for message in self.connection:
                if not self.connected:
                    break
                gevent.spawn(self._parse_message, message)
                self.idle()
            # Disconnect immediately once recv_queue drains (unlike TCP
            # CMClient, there is no ChannelEncrypt teardown to wait on).
            gevent.spawn(self.disconnect)

        def _handle_cm_list(self, msg) -> None:
            # ClientCMList carries legacy TCP IPv4 endpoints; keep the
            # WebSocket list fetched from GetCMListForConnect.
            return

    return WebSocketSteamClient


def create_websocket_client():
    """Return a WebSocket-backed ``SteamClient`` (or a monkeypatched test double)."""
    import steam.client

    cls = steam.client.SteamClient
    if getattr(cls, "__name__", "") != "SteamClient":
        return cls()
    return _build_websocket_client_class(cls)()
