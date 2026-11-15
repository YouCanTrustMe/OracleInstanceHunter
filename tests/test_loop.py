"""main.run(): which failures build the "Can't reach OCI" streak (OCI faked, no waiting)."""

import threading
import time
import types
import unittest
from unittest import mock

import oci.exceptions

import _setup
import main

NET = ConnectionError("reset")
R429 = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "TooManyRequests")
OK = "ok"


@mock.patch("main._bot_listener", lambda: None)
@mock.patch("server_stats.memory", lambda: {"percent": 40.0, "swap_total_mb": 0, "swap_used_mb": 0,
                                            "used_mb": 400, "total_mb": 1000})
@mock.patch("server_stats.disk", lambda path="/": {"percent": 20.0, "used_gb": 9.0, "total_gb": 45.0})
class OutageStreak(unittest.TestCase):
    def run_hunter(self, answers):
        """Launch answers in order; OK fills a slot (2 slots → the loop ends after 2 OKs)."""
        _setup.fresh_state()
        main._stop_event.clear()
        it = iter(answers)
        clock = [time.time()]  # the loop's clock jumps straight to each next turn
        fake_time = types.SimpleNamespace(time=lambda: clock[0], sleep=time.sleep)

        def launch(name, ad):
            a = next(it)
            if a is OK:
                return {"name": name, "public_ip": "1.2.3.4", "region": "eu-test-1"}
            raise a
        with mock.patch.object(main.config, "SCOUT_INTERVAL_S", 0), \
                mock.patch("main.time", fake_time), \
                mock.patch("main._wait_for_turn", lambda deadline, sc: clock.__setitem__(0, max(clock[0], deadline))), \
                mock.patch("oci_client.running_instance_names", lambda: set()), \
                mock.patch("oci_client.launch_instance", launch), \
                mock.patch("notifier.send_document", return_value=True), \
                mock.patch("notifier.send_email"):
            t = threading.Thread(target=main.run, daemon=True)
            t.start()
            t.join(10)
            main._stop_event.set()
            t.join(5)
        main._stop_event.clear()
        return [p.get("text", "") for m, p in _setup.sent if m == "sendMessage"]

    def alerts(self, texts):
        return [t for t in texts if t.startswith("Can't reach OCI")]

    def test_five_network_failures_alert_once_then_restored(self):
        texts = self.run_hunter([NET] * 7 + [OK, OK])
        self.assertEqual(len(self.alerts(texts)), 1)
        self.assertTrue(any("restored" in t for t in texts))

    def test_429s_never_alert(self):
        texts = self.run_hunter([R429] * 8 + [OK, OK])
        self.assertEqual(self.alerts(texts), [])

    def test_four_network_failures_stay_quiet(self):
        texts = self.run_hunter([NET] * 4 + [OK, OK])
        self.assertEqual(self.alerts(texts), [])
        self.assertFalse(any("restored" in t for t in texts))
