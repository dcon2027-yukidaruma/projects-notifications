"""Presence-only Discord Gateway owner. No message intents or command handler."""

from datetime import datetime, timezone
import json
import random
import re
import struct
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


class Reconnect(Exception):
    pass


class FatalGateway(Exception):
    pass


def endpoint(value):
    p = urlsplit(value)
    if (
        p.scheme != "wss"
        or not re.fullmatch(r"gateway(?:-[a-z0-9-]+)?\.discord\.gg", p.hostname or "")
        or p.username
        or p.password
        or p.port not in (None, 443)
        or p.path not in ("", "/")
        or p.fragment
    ):
        raise FatalGateway("unapproved_gateway_endpoint")
    return "wss://" + p.hostname + "/?v=10&encoding=json"


def connect(url):
    # Dependency is pinned in the same immutable runtime manifest, never installed globally.
    sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
    import websocket

    websocket.enableTrace(False)
    ws = websocket.create_connection(
        endpoint(url),
        timeout=10,
        enable_multithread=True,
        redirect_limit=0,
        http_no_proxy=["*"],
        suppress_origin=True,
    )
    if ws.getstatus() != 101:
        ws.close(status=1000, timeout=1)
        raise FatalGateway("gateway_handshake_not_upgraded")
    ws.settimeout(1)
    return ws


class GatewayPresence:
    FATAL = {4004, 4010, 4011, 4012, 4013, 4014}

    def __init__(
        self,
        token,
        bot_id,
        application_id,
        gateway_get,
        *,
        connector=connect,
        clock=time.monotonic,
        jitter=random.random,
        report=lambda **fields: None,
    ):
        self._token = token
        self.bot_id = bot_id
        self.application_id = application_id
        self.gateway_get = gateway_get
        self.connector = connector
        self.clock = clock
        self.jitter = jitter
        self.report = report
        self.stop = threading.Event()
        self.parent = None
        self.thread = None
        self.socket = None
        self._session = None
        self._resume = None
        self._seq = None
        self._last_identify = -10000
        self._awaiting = False
        self._interval = 0
        self._next_heartbeat = 0
        self._ready = False
        self.reconnects = 0

    def stopped(self):
        return self.stop.is_set() or self.parent is not None and self.parent.is_set()

    def emit(self, event, **fields):
        # No response bodies, exception text, URLs, session IDs or credentials.
        self.report(event=event, at=datetime.now(timezone.utc).isoformat(), intents=0, **fields)

    def send(self, ws, op, data):
        ws.send(json.dumps({"op": op, "d": data}, separators=(",", ":")))

    def heartbeat(self, ws, now, requested=False):
        if not requested and now < self._next_heartbeat:
            return
        if not requested and self._awaiting:
            raise Reconnect("heartbeat_ack_missing")
        self.send(ws, 1, self._seq)
        self._awaiting = True
        if not requested:
            self._next_heartbeat = now + self._interval

    def hello(self, ws, packet):
        interval = packet.get("d", {}).get("heartbeat_interval")
        if (
            packet.get("op") != 10
            or type(interval) not in (int, float)
            or not 1000 <= interval <= 300000
        ):
            raise Reconnect("invalid_hello")
        self._interval = interval / 1000
        self._awaiting = False
        self._next_heartbeat = self.clock() + self._interval * self.jitter()
        if self._session is not None and self._seq is not None:
            self.send(ws, 6, {"token": self._token, "session_id": self._session, "seq": self._seq})
        else:
            if self.clock() - self._last_identify < 5:
                raise Reconnect("identify_cooldown")
            self.send(
                ws,
                2,
                {
                    "token": self._token,
                    "intents": 0,
                    "properties": {
                        "os": "linux",
                        "browser": "DCONProjectsNotifications",
                        "device": "DCONProjectsNotifications",
                    },
                    "presence": {"status": "online", "activities": [], "since": None, "afk": False},
                },
            )
            self._last_identify = self.clock()

    def packet(self, ws, packet):
        if not isinstance(packet, dict):
            raise Reconnect("invalid_packet")
        op = packet.get("op")
        if op == 0:
            seq = packet.get("s")
            if type(seq) is not int or seq < 0:
                raise Reconnect("invalid_sequence")
            self._seq = seq
            if packet.get("t") == "READY":
                d = packet.get("d") or {}
                if (
                    d.get("user", {}).get("id") != self.bot_id
                    or d.get("user", {}).get("bot") is not True
                    or d.get("application", {}).get("id") != self.application_id
                ):
                    raise FatalGateway("gateway_identity_mismatch")
                if not isinstance(d.get("session_id"), str) or not d["session_id"]:
                    raise FatalGateway("invalid_ready_session")
                self._session = d["session_id"]
                self._resume = endpoint(d.get("resume_gateway_url", ""))
                self._ready = True
                self.send(
                    ws, 3, {"status": "online", "activities": [], "since": None, "afk": False}
                )
                self.emit("ready", bot_user_id=self.bot_id, presence_sent="online")
            elif packet.get("t") == "RESUMED":
                self._ready = True
                self.send(
                    ws, 3, {"status": "online", "activities": [], "since": None, "afk": False}
                )
                self.emit("resumed", bot_user_id=self.bot_id, presence_sent="online")
            # All other dispatch data are deliberately ignored, not stored or acted on.
        elif op == 11:
            self._awaiting = False
            self.emit("heartbeat_ack", connection_ready=self._ready)
        elif op == 1:
            self.heartbeat(ws, self.clock(), requested=True)
        elif op == 7:
            raise Reconnect("server_reconnect")
        elif op == 9:
            if packet.get("d") is not True:
                self._session = None
                self._resume = None
                self._seq = None
            raise Reconnect("invalid_session")

    def close_code(self, code):
        if code in self.FATAL:
            raise FatalGateway("gateway_close_" + str(code))
        if code in (1000, 1001, 4007, 4009):
            self._session = None
            self._resume = None
            self._seq = None
        raise Reconnect("gateway_closed")

    def session(self, url):
        ws = self.connector(url)
        self.socket = ws
        self._ready = False
        healthy_exit = False
        try:
            # Hello must arrive promptly, but a temporary per-read timeout is normal.
            deadline = self.clock() + 20
            hello = None
            while not self.stopped() and self.clock() < deadline:
                try:
                    op, raw = ws.recv_data(control_frame=True)
                except TimeoutError:
                    continue
                except Exception as error:
                    if type(error).__name__ == "WebSocketTimeoutException":
                        continue
                    raise
                if op == 8:
                    self.close_code(struct.unpack("!H", raw[:2])[0] if len(raw) >= 2 else 1006)
                if op == 1:
                    if len(raw) > 1048576:
                        raise Reconnect("oversized_packet")
                    hello = json.loads(raw)
                    break
            if hello is None:
                raise Reconnect("hello_timeout")
            self.hello(ws, hello)
            ready_deadline = self.clock() + 30
            while not self.stopped():
                self.heartbeat(ws, self.clock())
                if not self._ready and self.clock() > ready_deadline:
                    raise Reconnect("ready_timeout")
                try:
                    op, raw = ws.recv_data(control_frame=True)
                except TimeoutError:
                    continue
                except Exception as error:
                    if type(error).__name__ == "WebSocketTimeoutException":
                        continue
                    raise
                if op == 8:
                    self.close_code(struct.unpack("!H", raw[:2])[0] if len(raw) >= 2 else 1006)
                if op == 1:
                    if len(raw) > 1048576:
                        raise Reconnect("oversized_packet")
                    self.packet(ws, json.loads(raw))
            healthy_exit = True
        finally:
            self._ready = False
            try:
                ws.close(status=1000 if self.stopped() or healthy_exit else 4000, timeout=1)
            except Exception:
                pass
            self.socket = None

    def run(self):
        delay = 5
        try:
            data = self.gateway_get()
            url = endpoint(data.get("url", ""))
            limit = data.get("session_start_limit", {})
            if limit.get("remaining", 1) <= 0:
                raise FatalGateway("gateway_session_start_limit")
            while not self.stopped():
                try:
                    self.session(
                        self._resume if self._session is not None and self._resume else url
                    )
                except FatalGateway:
                    raise
                except Exception:
                    self.reconnects += 1
                    self.emit("reconnecting", attempt=self.reconnects)
                if self.stopped():
                    break
                self.stop.wait(delay + self.jitter())
                delay = min(delay * 2, 60)
        except FatalGateway as error:
            self.emit("blocked", reason=str(error))
        except Exception:
            self.emit("blocked", reason="gateway_connection_setup_failed")
        finally:
            self.emit("stopped")

    def start(self, parent):
        if self.thread is not None:
            raise RuntimeError("presence_already_started")
        self.parent = parent
        self.thread = threading.Thread(target=self.run, name="dcon-presence", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.socket is not None:
            try:
                self.socket.close(status=1000, timeout=1)
            except Exception:
                pass
        if self.thread is not None:
            self.thread.join(timeout=12)
        self._token = None
        self._session = None
        self._resume = None
