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
                return {"name": name, "id": "ocid1." + name, "region": "eu-test-1"}
            raise a
        with mock.patch.object(main.config, "SCOUT_INTERVAL_S", 0), \
                mock.patch("main.time", fake_time), \
                mock.patch("main._wait_for_turn", lambda deadline, sc: clock.__setitem__(0, max(clock[0], deadline))), \
                mock.patch("oci_client.running_instance_names", lambda: set()), \
                mock.patch("oci_client.launch_instance", launch), \
                mock.patch("oci_client.wait_for_public_ip", lambda i: "1.2.3.4"), \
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


@mock.patch("main._bot_listener", lambda: None)
class SecondSlotAfterAWin(unittest.TestCase):
    """The next slot must not wait for the first VM to boot, nor for Telegram / email."""

    def hunt(self, launch, wait_ip):
        _setup.fresh_state()
        main._stop_event.clear()
        with mock.patch.object(main.config, "SCOUT_INTERVAL_S", 0), \
                mock.patch("main._wait_for_turn", lambda deadline, sc: clock.__setitem__(0, max(clock[0], deadline))), \
                mock.patch("main.time", types.SimpleNamespace(time=lambda: clock[0], sleep=time.sleep)), \
                mock.patch("oci_client.running_instance_names", lambda: set()), \
                mock.patch("oci_client.launch_instance", launch), \
                mock.patch("oci_client.wait_for_public_ip", wait_ip), \
                mock.patch("notifier.send_document", return_value=True), \
                mock.patch("notifier.send_email"):
            clock = [time.time()]
            t = threading.Thread(target=main.run, daemon=True)
            t.start()
            t.join(5)
            self.assertFalse(t.is_alive())
            booted.set()
            for r in threading.enumerate():
                if r.name == "report-win":
                    self.assertFalse(r.daemon)  # keeps the process alive until the keys are sent
                    r.join(5)
        return [p.get("text", "") for m, p in _setup.sent if m == "sendMessage"]

    def setUp(self):
        global booted
        booted = threading.Event()
        self.addCleanup(booted.set)

    def test_both_launched_before_the_first_has_booted(self):
        launched = []

        def launch(name, ad):
            launched.append((name, booted.is_set()))
            return {"name": name, "id": "ocid1." + name, "region": "eu-test-1"}

        def wait_ip(instance_id):
            booted.wait(10)
            return {"ocid1.arm": "1.1.1.1", "ocid1.arm-2": "2.2.2.2"}[instance_id]
        texts = self.hunt(launch, wait_ip)
        self.assertEqual(launched, [("arm", False), ("arm-2", False)])
        for ip in ("1.1.1.1", "2.2.2.2"):  # each win announced once, with its own IP
            self.assertEqual(len([t for t in texts if "created successfully" in t and ip in t]), 1)

    def test_fresh_win_missing_from_the_listing_is_not_launched_again(self):
        launched = []

        def launch(name, ad):
            launched.append(name)
            if len(launched) == 2:
                raise NET  # → re-lists; the fake listing is empty (doesn't show the new VM yet)
            return {"name": name, "id": "ocid1." + name, "region": "eu-test-1"}
        self.hunt(launch, lambda i: "1.1.1.1")
        self.assertEqual(launched, ["arm", "arm-2", "arm-2"])
