from queue import Queue
from types import SimpleNamespace

import gevent
import pytest
from websocket import ABNF

from warestore.infrastructure.steam import cm_websocket as ws

HOST = "cmp1-lhr1.steamserver.net"
PORT = 27019


class FakeWebSocket:
    """Just enough of websocket-client for the transport: records what is sent
    and, like a real socket, blocks the reader until the test delivers a frame."""

    def __init__(self):
        self.sock = SimpleNamespace(close=lambda: None)
        self.timeout = "unset"
        self.sent: list[bytes] = []
        self.closed = False
        self._inbox: Queue = Queue()

    def settimeout(self, timeout):
        self.timeout = timeout

    def send_binary(self, data):
        self.sent.append(bytes(data))

    def recv_data(self):
        item = self._inbox.get(timeout=5)  # a test that never closes would hang forever otherwise
        if item is None:
            raise OSError("socket closed")
        return item

    def close(self):
        self.closed = True
        self._inbox.put(None)

    def deliver(self, opcode, data=b""):
        self._inbox.put((opcode, data))


@pytest.fixture
def fake_ws(monkeypatch):
    fake = FakeWebSocket()
    monkeypatch.setattr(ws.websocket, "create_connection", lambda url, **kwargs: fake)
    return fake


def _fake_connect(self, server_addr):
    """WebSocketConnection.connect() with neither network nor threads."""
    self.socket = SimpleNamespace(close=lambda: None)
    self.server_addr = server_addr
    self.event_connected.set()
    return True


# --- connection ------------------------------------------------------------------


def test_writer_sends_one_raw_frame_per_message_without_vt01():
    conn = ws.WebSocketConnection()
    conn.ws = FakeWebSocket()
    conn._writer = gevent.spawn(conn._writer_loop)
    conn.send_queue.put(b"steam-message")
    gevent.sleep(0.05)
    assert conn.ws.sent == [b"steam-message"]  # TCP would prefix it with len + b"VT01"
    conn._writer.kill()


def test_reader_thread_hands_frames_to_the_gevent_queue(fake_ws):
    conn = ws.WebSocketConnection()
    assert conn.connect((HOST, PORT)) is True
    assert conn.event_connected.is_set() and conn.server_addr == (HOST, PORT)
    assert fake_ws.timeout is None  # the reader blocks until a frame arrives
    fake_ws.deliver(ABNF.OPCODE_BINARY, b"frame-1")
    assert conn.recv_queue.get(timeout=3) == b"frame-1"
    conn.disconnect()
    conn._thread.join(3)
    assert not conn._thread.is_alive() and fake_ws.closed
    assert not conn.event_connected.is_set()


def test_close_frame_from_the_peer_disconnects(fake_ws):
    conn = ws.WebSocketConnection()
    assert conn.connect((HOST, PORT)) is True
    fake_ws.deliver(ABNF.OPCODE_CLOSE, b"\x03\xe8")
    gevent.sleep(0.1)  # lets the hub run the reader thread's callback
    assert not conn.event_connected.is_set()
    conn._thread.join(3)
    assert not conn._thread.is_alive()


def test_connect_failure_is_reported_not_raised(monkeypatch):
    def no_route(url, **kwargs):
        raise OSError("no route to host")

    monkeypatch.setattr(ws.websocket, "create_connection", no_route)
    conn = ws.WebSocketConnection()
    assert conn.connect((HOST, PORT)) is False
    assert not conn.event_connected.is_set()


# --- client ----------------------------------------------------------------------


def test_new_cm_client_is_a_websocket_client():
    client = ws.new_cm_client()
    assert isinstance(client, ws.WebSocketSteamClient)
    assert isinstance(client.connection, ws.WebSocketConnection)


def test_connect_secures_the_channel_at_once(monkeypatch):
    monkeypatch.setattr(ws.WebSocketConnection, "connect", _fake_connect)

    def load(self):
        self.cm_servers.merge_list([(HOST, PORT)])
        return True

    monkeypatch.setattr(ws.WebSocketSteamClient, "_load_websocket_servers", load)
    client = ws.new_cm_client()
    secured = []
    client.on(client.EVENT_CHANNEL_SECURED, lambda: secured.append(True))
    assert client.connect(retry=2) is True
    gevent.sleep(0.05)  # eventemitter delivers callbacks from a spawned greenlet
    assert secured == [True]  # no ChannelEncrypt handshake over wss
    assert client.connected and client.channel_secured
    assert client.current_server_addr == (HOST, PORT)
    client.disconnect()


def test_directory_failure_stays_offline_instead_of_bootstrapping_tcp(monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(ws.webapi, "get", offline)
    monkeypatch.setattr(ws.WebSocketConnection, "connect", _fake_connect)  # must not be reached
    client = ws.new_cm_client()
    assert client.connect(retry=2) is False
    assert len(client.cm_servers) == 0 and not client.connected


def test_tcp_cm_list_from_the_server_is_ignored():
    client = ws.new_cm_client()
    client.cm_servers.merge_list([(HOST, PORT)])
    client._handle_cm_list(SimpleNamespace(body=SimpleNamespace(cm_addresses=[1], cm_ports=[27017])))
    assert list(client.cm_servers.list) == [(HOST, PORT)]


# --- directory -------------------------------------------------------------------


def test_websocket_servers_come_from_the_steam_directory(monkeypatch):
    monkeypatch.setattr(ws.webapi, "get", lambda *args, **kwargs: {"response": {
        "result": 1,
        "serverlist_websockets": [f"{HOST}:{PORT}", "not-an-endpoint", f"{HOST}:nope",
                                  f"cmp2-lhr1.steamserver.net:27021"],
    }})
    assert ws._websocket_servers() == [(HOST, PORT), ("cmp2-lhr1.steamserver.net", 27021)]


def test_a_non_ok_directory_result_is_a_failure(monkeypatch):
    monkeypatch.setattr(ws.webapi, "get", lambda *args, **kwargs: {"response": {"result": 20}})
    assert ws.new_cm_client()._load_websocket_servers() is False
