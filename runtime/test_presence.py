import json
import threading
import unittest
from unittest.mock import Mock
import presence
import test_entrypoint as entry_tests


class Socket:
    def __init__(self):
        self.sent = []
        self.closed = []

    def send(self, value):
        self.sent.append(json.loads(value))

    def close(self, **kw):
        self.closed.append(kw)


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.logs = []
        self.ws = Socket()
        self.g = presence.GatewayPresence(
            "fixture-token",
            "123",
            "456",
            lambda: {"url": "wss://gateway.discord.gg", "session_start_limit": {"remaining": 5}},
            clock=lambda: self.now,
            jitter=lambda: 0,
            report=lambda **kw: self.logs.append(kw),
        )

    def hello(self):
        self.g.hello(self.ws, {"op": 10, "d": {"heartbeat_interval": 45000}})

    def ready(self):
        self.g.packet(
            self.ws,
            {
                "op": 0,
                "s": 1,
                "t": "READY",
                "d": {
                    "user": {"id": "123", "bot": True},
                    "application": {"id": "456"},
                    "session_id": "fixture-session",
                    "resume_gateway_url": "wss://gateway-us-east1-b.discord.gg",
                },
            },
        )

    def test_identify_has_intents_zero_and_online_no_other_access(self):
        self.hello()
        d = self.ws.sent[0]
        self.assertEqual(d["op"], 2)
        self.assertEqual(d["d"]["intents"], 0)
        self.assertEqual(d["d"]["presence"]["status"], "online")
        self.assertNotIn("shard", d["d"])

    def test_ready_identity_verified_and_presence_sent_without_logging_secrets(self):
        self.hello()
        self.ready()
        self.assertTrue(self.g._ready)
        self.assertEqual(self.ws.sent[-1]["op"], 3)
        self.assertEqual(self.ws.sent[-1]["d"]["status"], "online")
        self.assertEqual(self.logs[-1]["event"], "ready")
        self.assertNotIn("fixture-token", json.dumps(self.logs))
        self.assertNotIn("fixture-session", json.dumps(self.logs))

    def test_identity_mismatch_is_fatal(self):
        with self.assertRaises(presence.FatalGateway):
            self.g.packet(
                self.ws,
                {"op": 0, "s": 1, "t": "READY", "d": {"user": {"id": "other", "bot": True}}},
            )

    def test_heartbeat_ack_and_missing_ack_reconnect(self):
        self.hello()
        self.g.heartbeat(self.ws, 100)
        self.assertEqual(self.ws.sent[-1], {"op": 1, "d": None})
        self.g.packet(self.ws, {"op": 11})
        self.g.heartbeat(self.ws, 145)
        with self.assertRaises(presence.Reconnect):
            self.g.heartbeat(self.ws, 190)

    def test_server_requested_heartbeat_uses_last_sequence(self):
        self.hello()
        self.ready()
        self.g.packet(self.ws, {"op": 1})
        self.assertEqual(self.ws.sent[-1], {"op": 1, "d": 1})

    def test_resume_uses_existing_session_no_reidentify(self):
        self.hello()
        self.ready()
        self.now = 110
        self.g.hello(self.ws, {"op": 10, "d": {"heartbeat_interval": 45000}})
        self.assertEqual(self.ws.sent[-1]["op"], 6)
        self.assertEqual(self.ws.sent[-1]["d"]["seq"], 1)

    def test_invalid_nonresumable_session_clears_state(self):
        self.hello()
        self.ready()
        with self.assertRaises(presence.Reconnect):
            self.g.packet(self.ws, {"op": 9, "d": False})
        self.assertIsNone(self.g._session)
        self.now = 110
        self.hello()
        self.assertEqual(self.ws.sent[-1]["op"], 2)

    def test_bad_auth_or_privileged_intent_close_not_retried(self):
        for code in [4004, 4013, 4014]:
            with self.assertRaises(presence.FatalGateway):
                self.g.close_code(code)

    def test_server_reconnect_preserves_session(self):
        self.ready()
        with self.assertRaises(presence.Reconnect):
            self.g.packet(self.ws, {"op": 7})
        self.assertEqual(self.g._session, "fixture-session")

    def test_unapproved_gateway_endpoints_rejected(self):
        for value in [
            "ws://gateway.discord.gg",
            "wss://evil.test",
            "wss://gateway.discord.gg.evil.test",
            "wss://user@gateway.discord.gg",
            "wss://gateway.discord.gg:444/",
            "wss://gateway.discord.gg/other",
        ]:
            with self.assertRaises(presence.FatalGateway):
                presence.endpoint(value)

    def test_cooldown_and_invalid_hello(self):
        self.hello()
        with self.assertRaises(presence.Reconnect):
            self.hello()
        with self.assertRaises(presence.Reconnect):
            self.g.hello(self.ws, {"op": 10, "d": {"heartbeat_interval": 0}})

    def test_unknown_dispatch_is_ignored_not_forwarded(self):
        self.g.packet(
            self.ws,
            {"op": 0, "s": 10, "t": "MESSAGE_CREATE", "d": {"content": "untrusted fixture"}},
        )
        self.assertEqual(self.ws.sent, [])
        self.assertEqual(self.logs, [])

    def test_fatal_setup_is_reported_without_error_text_or_retry(self):
        self.g.gateway_get = lambda: {
            "url": "wss://gateway.discord.gg",
            "session_start_limit": {"remaining": 0},
        }
        self.g.run()
        self.assertEqual([x["event"] for x in self.logs], ["blocked", "stopped"])
        self.assertEqual(self.g.reconnects, 0)

    def test_close_clears_session_and_token(self):
        self.g.socket = self.ws
        self.g._session = "fixture"
        self.g.close()
        self.assertEqual(self.ws.closed[0]["status"], 1000)
        self.assertIsNone(self.g._token)

    def test_gateway_failure_does_not_stop_normal_worker_event_or_log_exception_text(self):
        parent = threading.Event()
        self.g.parent = parent
        self.g.gateway_get = lambda: (_ for _ in ()).throw(RuntimeError("fixture-token"))
        self.g.run()
        self.assertFalse(parent.is_set())
        self.assertNotIn("fixture-token", json.dumps(self.logs))
        self.assertEqual(self.logs[0]["reason"], "gateway_connection_setup_failed")

    def test_disconnect_reconnects_and_normal_owner_is_not_canceled(self):
        self.g.parent = threading.Event()
        calls = []
        waits = []

        def session(url):
            calls.append(url)
            if len(calls) == 1:
                raise presence.Reconnect()
            self.g.stop.set()

        self.g.session = session
        self.g.stop.wait = lambda delay: waits.append(delay)
        self.g.run()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.g.reconnects, 1)
        self.assertFalse(self.g.parent.is_set())
        self.assertGreaterEqual(waits[0], 5)

    def test_session_timeout_closes_for_resume_not_graceful_offline(self):
        self.ws.recv_data = lambda **kw: (1, b'{"op":10,"d":{"heartbeat_interval":45000}}')
        self.g.connector = lambda url: self.ws
        self.g.hello = lambda *args: (_ for _ in ()).throw(presence.Reconnect())
        with self.assertRaises(presence.Reconnect):
            self.g.session("wss://gateway.discord.gg")
        self.assertEqual(self.ws.closed[-1]["status"], 4000)

    def test_resumable_invalid_session_retains_private_session(self):
        self.hello()
        self.ready()
        with self.assertRaises(presence.Reconnect):
            self.g.packet(self.ws, {"op": 9, "d": True})
        self.assertEqual(self.g._session, "fixture-session")

    def test_full_session_ready_ack_and_clean_shutdown(self):
        frames = [
            (1, json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}).encode()),
            (
                1,
                json.dumps(
                    {
                        "op": 0,
                        "s": 1,
                        "t": "READY",
                        "d": {
                            "user": {"id": "123", "bot": True},
                            "application": {"id": "456"},
                            "session_id": "fixture",
                            "resume_gateway_url": "wss://gateway.discord.gg",
                        },
                    }
                ).encode(),
            ),
            (1, b'{"op":11}'),
        ]
        self.ws.recv_data = lambda **kw: frames.pop(0)
        self.g.connector = lambda url: self.ws

        def report(**kw):
            self.logs.append(kw)
            if kw["event"] == "heartbeat_ack":
                self.g.stop.set()

        self.g.report = report
        self.g.session("wss://gateway.discord.gg")
        self.assertEqual(self.ws.closed[-1]["status"], 1000)
        self.assertIn("ready", [x["event"] for x in self.logs])
        self.assertIn("heartbeat_ack", [x["event"] for x in self.logs])


class LauncherPresenceTests(unittest.TestCase):
    def test_run_composes_presence_with_same_identity_and_closes(self):
        f = entry_tests.EntryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config.update(
            enabled=True, targets_verified=True, bot_user_id="424242", presence={"enabled": True}
        )
        owner = Mock()
        setup = Mock(return_value=owner)
        code, _ = f.invoke(
            "--run",
            env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
            discord_request=f.request,
            presence_setup=setup,
        )
        self.assertEqual(code, 0)
        setup.assert_called_once()
        owner.start.assert_called_once()
        owner.close.assert_called_once()
        f.module.run.assert_called_once()

    def test_offline_and_readonly_verification_never_connect_gateway(self):
        f = entry_tests.EntryTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.config["presence"] = {"enabled": True}
        setup = Mock(side_effect=AssertionError())
        self.assertEqual(f.invoke(presence_setup=setup)[0], 0)
        self.assertEqual(
            f.invoke(
                "--verify-connection",
                env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
                discord_request=f.request,
                presence_setup=setup,
            )[0],
            0,
        )
        setup.assert_not_called()

    def test_default_disabled_and_exact_presence_options(self):
        import entrypoint

        self.assertIsNone(entrypoint.configure_presence({}, None, None))
        with self.assertRaises(entrypoint.Blocked):
            entrypoint.configure_presence(
                {"presence": {"enabled": True, "intents": 256}}, None, None
            )


if __name__ == "__main__":
    unittest.main()
