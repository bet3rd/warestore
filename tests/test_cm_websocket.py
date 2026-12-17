import base64
import hashlib
import struct
from types import SimpleNamespace

import gevent
import pytest
from steam.enums import EResult
from steam.enums.emsg import EMsg

from warestore.infrastructure.steam import cm_websocket as ws
from warestore.infrastructure.steam import cs2_cm_mint as mint


def _server_frame(opcode: int, payload: bytes, *, fin: bool = True, mask: bytes | None = None) -> bytes:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    mask_bit = 0x80 if mask is not None else 0x00
    header = bytearray([b1])
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if mask is not None:
        header.extend(mask)
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(header) + payload


def test_fetch_websocket_cm_servers_filters_and_preserves_order(monkeypatch):
    payload = {
        "response": {
            "success": True,
            "serverlist": [
                {"endpoint": "tcp-ignored:27017", "type": "netfilter", "realm": "steamglobal"},
                {"endpoint": "china-cm:443", "type": "websockets", "realm": "steamchina"},
                {"endpoint": "cmp1.steamserver.net:443", "type": "websockets", "realm": "steamglobal"},
                {"endpoint": "cmp2.steamserver.net:27020", "type": "websockets", "realm": "steamglobal"},
                {"endpoint": "cmp1.steamserver.net:443", "type": "websockets", "realm": "steamglobal"},
            ],
        }
    }

    def fake_get(url, params=None, timeout=None):
        assert params == {"cellid": 0, "cmtype": "websockets"}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    monkeypatch.setattr(ws.requests, "get", fake_get)
    assert ws.fetch_websocket_cm_servers() == [
        ("cmp1.steamserver.net", 443),
        ("cmp2.steamserver.net", 27020),
    ]


def test_ws_server_list_tracks_bad_and_recovers_when_exhausted():
    servers = [("cm1.steamserver.net", 443), ("cm2.steamserver.net", 443)]
    sl = ws.WebSocketCMServerList(fetcher=lambda cell_id=0: servers)

    assert sl.bootstrap_from_webapi() is True
    assert list(sl) == servers
    assert sl.bootstrap_from_dns() is False

    sl.mark_bad(servers[0])
    assert list(sl) == [servers[1]]

    # Marking all servers bad resets them rather than returning an empty iterator.
    sl.mark_bad(servers[1])
    assert list(sl) == servers


def test_ws_encode_frame_masks_client_payload_for_all_length_encodings():
    for size in (5, 200, 70000):
        payload = bytes(i & 0xFF for i in range(size))
        mask = b"\x12\x34\x56\x78"
        raw = ws._encode_ws_frame(ws._OP_BINARY, payload, mask=mask)

        assert raw[0] == 0x82
        assert raw[1] & 0x80  # MASK bit set
        conn = ws.WebSocketConnection()
        conn._readbuf = raw
        assert conn._read_packets() is True
        assert conn.recv_queue.get_nowait() == payload


def test_ws_read_packets_handles_fragments_ping_and_close():
    conn = ws.WebSocketConnection()
    part1 = _server_frame(ws._OP_BINARY, b"hel", fin=False)
    ping = _server_frame(ws._OP_PING, b"hi")
    part2 = _server_frame(ws._OP_CONTINUATION, b"lo", fin=True)
    close = _server_frame(ws._OP_CLOSE, b"\x03\xe8")

    conn._readbuf = part1 + ping + part2 + close
    assert conn._read_packets() is False
    assert conn.recv_queue.get_nowait() == b"hello"
    assert conn.send_queue.get_nowait() == (ws._OP_PONG, b"hi")


def test_ws_handshake_validation_and_trailing_frame():
    key = base64.b64encode(b"0123456789abcdef").decode("ascii")
    accept = base64.b64encode(
        hashlib.sha1((key + ws._WS_GUID).encode("ascii")).digest()
    ).decode("ascii")

    ok_headers = (
        f"HTTP/1.1 101 Switching Protocols\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}"
    ).encode("ascii")
    assert ws._validate_ws_handshake(ok_headers, key) is True
    assert ws._validate_ws_handshake(ok_headers.replace(accept.encode(), b"wrong"), key) is False
    assert ws._validate_ws_handshake(b"HTTP/1.1 403 Forbidden\r\n", key) is False
    assert ws._validate_ws_handshake(
        f"HTTP/1.1 500 error 101\r\nSec-WebSocket-Accept: {accept}".encode("ascii"), key
    ) is False


def test_ws_disconnect_preserves_already_buffered_frames_before_stop():
    conn = ws.WebSocketConnection()
    conn.event_connected.set()
    conn.recv_queue.put(b"frame-1")
    conn.disconnect()

    items = list(conn)
    assert items == [b"frame-1"]


def test_ws_client_marks_channel_secured_and_ignores_legacy_cm_list(monkeypatch):
    client = ws.create_websocket_client()
    assert isinstance(client.connection, ws.WebSocketConnection)
    assert isinstance(client.cm_servers, ws.WebSocketCMServerList)

    client.cm_servers.merge_list([("cmp1.steamserver.net", 443)])
    events = []
    client.on(client.EVENT_CHANNEL_SECURED, lambda: events.append("secured"))

    def fake_connect(addr):
        return True

    monkeypatch.setattr(client.connection, "connect", fake_connect)
    # Prevent CMClient._recv_messages from spinning up against an unbacked queue
    monkeypatch.setattr(client, "_recv_messages", lambda: None)

    assert client.connect(retry=1) is True
    gevent.sleep(0.02)
    assert client.channel_secured is True
    assert events == ["secured"]

    # Legacy ClientCMList must not replace WebSocket servers with IPv4 TCP addrs.
    client._handle_cm_list(SimpleNamespace(body=SimpleNamespace(cm_addresses=[0x7F000001], cm_ports=[27017])))
    assert list(client.cm_servers) == [("cmp1.steamserver.net", 443)]
    client.disconnect()


def test_wait_logon_response_wakes_immediately_on_disconnect():
    import time
    from eventemitter import EventEmitter

    class FakeEmitterClient(EventEmitter):
        EVENT_DISCONNECTED = "disconnected"

        def send(self, msg):
            # Simulate server closing the socket without sending ClientLogOnResponse.
            gevent.spawn_later(0.01, lambda: self.emit(self.EVENT_DISCONNECTED))

    c = FakeEmitterClient()
    t0 = time.monotonic()
    got = mint._wait_logon_response(c, object(), timeout=10.0)
    assert got is None
    assert time.monotonic() - t0 < 1.0


def test_wait_logon_response_keeps_response_when_disconnect_follows_immediately():
    from eventemitter import EventEmitter

    class FakeEmitterClient(EventEmitter):
        EVENT_DISCONNECTED = "disconnected"

        def send(self, msg):
            resp = SimpleNamespace(body=SimpleNamespace(eresult=EResult.InvalidPassword))
            self.emit(EMsg.ClientLogOnResponse, resp)
            self.emit(self.EVENT_DISCONNECTED)

    c = FakeEmitterClient()
    got = mint._wait_logon_response(c, object(), timeout=5.0)
    assert got is not None
    assert got.body.eresult == EResult.InvalidPassword
