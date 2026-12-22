"""Self-tuning pause with a memory of OCI's 429 edge (main._next_delay)."""

import random
import unittest
from unittest import mock

import _setup
import main
import status_board


def board(pause=100.0, edge=None, hold=0):
    _setup.fresh_state()
    b = status_board.Board(["arm", "arm-2"], "AD-1")
    b.pause, b.edge, b.hold = pause, edge, hold
    return b


class PauseRules(unittest.TestCase):
    def setUp(self):
        p = mock.patch("main.random.randint", lambda a, b: a)  # no jitter: exact waits
        p.start()
        self.addCleanup(p.stop)

    def test_first_429_remembers_edge_steps_5pct_up_and_holds(self):
        b = board(pause=86)
        main._next_delay(b, "429")
        self.assertEqual(b.edge, 86)
        self.assertAlmostEqual(b.pause, 86 * 1.05)
        self.assertEqual(b.hold, main.PAUSE_HOLD_TRIES)

    def test_short_pause_goes_up_at_least_2s(self):
        b = board(pause=16)
        main._next_delay(b, "429")
        self.assertEqual(b.pause, 18)

    def test_edge_is_the_real_wait_with_its_jitter(self):
        b = board(pause=27, hold=5)
        with mock.patch("main.random.randint", lambda a, z: z):
            self.assertEqual(main._next_delay(b, "ok"), 29)
        main._next_delay(b, "429")
        self.assertEqual(b.edge, 29)

    def test_only_the_first_wait_after_a_429_is_longer(self):
        b = board(pause=30)
        self.assertEqual(main._next_delay(b, "429"), int(32 * 1.35))
        self.assertEqual(b.pause, 32)
        self.assertEqual(main._next_delay(b, "ok"), 32)

    def test_longer_wait_stays_within_the_maximum(self):
        b = board(pause=290)
        self.assertEqual(main._next_delay(b, "429"), 300)

    def test_hold_then_creep_down_half_a_second(self):
        b = board(pause=86)
        main._next_delay(b, "429")
        held = b.pause
        for _ in range(main.PAUSE_HOLD_TRIES):
            main._next_delay(b, "ok")
        self.assertAlmostEqual(b.pause, held)
        main._next_delay(b, "ok")
        self.assertAlmostEqual(b.pause, held - 0.5)

    def test_far_above_edge_or_no_edge_goes_3s(self):
        b = board(pause=200, edge=100)
        main._next_delay(b, "ok")
        self.assertEqual(b.pause, 197)
        b = board(pause=60)
        main._next_delay(b, "ok")
        self.assertEqual(b.pause, 57)

    def test_429s_in_a_row_build_on_the_pause_not_on_the_longer_wait(self):
        b = board(pause=40)
        self.assertEqual(main._next_delay(b, "429"), int(42 * 1.35))
        main._next_delay(b, "429")
        self.assertEqual(b.edge, 42)
        self.assertAlmostEqual(b.pause, 42 * 1.15)
        main._next_delay(b, "429")
        self.assertAlmostEqual(b.pause, 42 * 1.15 * 1.5)

    def test_clean_answer_resets_the_in_a_row(self):
        b = board(pause=86)
        main._next_delay(b, "429")
        w = main._next_delay(b, "ok")
        main._next_delay(b, "429")
        self.assertAlmostEqual(b.pause, w * 1.05)

    def test_limit_moved_down_speeds_up_after_5_below_edge(self):
        b = board(pause=84, edge=86)  # already below the edge, no hold
        for _ in range(main.PAUSE_EDGE_STALE - 1):
            main._next_delay(b, "ok")
        self.assertAlmostEqual(b.pause, 84 - 0.5 * (main.PAUSE_EDGE_STALE - 1))
        p = b.pause
        main._next_delay(b, "ok")
        self.assertAlmostEqual(b.pause, p - 3)

    def test_bounds(self):
        b = board(pause=16)
        main._next_delay(b, "ok")
        self.assertEqual(b.pause, 15)
        b = board(pause=250)
        for _ in range(3):
            main._next_delay(b, "429")
        self.assertEqual(b.pause, 300)

    def test_network_keeps_and_real_error_slows_without_touching_edge(self):
        b = board(pause=90, edge=86, hold=3)
        main._next_delay(b, "keep")
        self.assertEqual((b.pause, b.edge, b.hold), (90, 86, 3))
        self.assertIsNone(b.last_wait)
        main._next_delay(b, "slow")
        self.assertEqual((b.pause, b.edge), (135, 86))

    def test_edge_hold_and_streak_survive_a_restart(self):
        b = board(pause=86)
        main._next_delay(b, "429")
        again = status_board.Board(["arm", "arm-2"], "AD-1")
        self.assertEqual(again.edge, 86)
        self.assertEqual(again.hold, main.PAUSE_HOLD_TRIES)
        self.assertEqual(again.streak_429, 1)
        self.assertAlmostEqual(again.pause, b.pause)


class Jitter(unittest.TestCase):
    def test_0_to_2s(self):
        b = board(pause=100, edge=100, hold=60)
        delays = {main._next_delay(b, "ok") for _ in range(50)}
        self.assertEqual(delays, {100, 101, 102})


class AgainstModeledOCI(unittest.TestCase):
    """OCI modeled as a turnstile letting one call through per E seconds. This
    model reproduced the real Zurich night (old rule: ~32 accepted/h, ~7% 429)."""

    def run_model(self, E, hours=96, pause=60):
        """E: seconds per call, or a function of the time. → accepted/h, share of 429s."""
        b = board(pause=pause)
        random.seed(1)
        t, tokens, last, ok, n429 = 0.0, 1.0, 0.0, 0, 0
        while t < hours * 3600:
            tokens = min(1.0, tokens + (t - last) / (E(t) if callable(E) else E))
            last = t
            if tokens >= 1.0:
                tokens -= 1.0
                ok += 1
                t += main._next_delay(b, "ok")
            else:
                n429 += 1
                t += main._next_delay(b, "429")
        return ok / hours, n429 / (ok + n429)

    def test_close_to_the_ceiling_with_few_429s(self):
        for E in (85, 30):  # about Zurich, Frankfurt
            with self.subTest(E=E):
                per_hour, share_429 = self.run_model(E)
                self.assertGreater(per_hour, 0.92 * 3600 / E)
                self.assertLess(share_429, 0.04)

    def test_follows_a_limit_that_moves_either_way(self):
        half = 48 * 3600
        for before, after in ((30, 18), (18, 30)):
            with self.subTest(before=before, after=after):
                per_hour, share_429 = self.run_model(lambda t: before if t < half else after)
                ceiling = (3600 / before + 3600 / after) / 2
                self.assertGreater(per_hour, 0.88 * ceiling)
                self.assertLess(share_429, 0.05)


if __name__ == "__main__":
    unittest.main()
