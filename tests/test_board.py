"""Pinned status message, journal, /info and the day summary (status_board.py)."""

import datetime
import logging
import re
import time
import unittest
from unittest import mock

import _setup
import notifier
import status_board
from status_board import Board

OK_MEM = {"percent": 48.0, "swap_total_mb": 2048, "swap_used_mb": 174, "used_mb": 480, "total_mb": 1000}
OK_DISK = {"percent": 28.0, "used_gb": 13.0, "total_gb": 45.0}


def board():
    _setup.fresh_state()
    return Board(["arm", "arm-2"], "AD-1")


def balanced(html: str) -> bool:
    for tag in ("b", "i", "blockquote", "tg-time", "tg-spoiler", "pre"):
        opened = len(re.findall(rf"<{tag}[ >]", html))
        if opened != html.count(f"</{tag}>"):
            return False
    return True


@mock.patch("server_stats.memory", lambda: OK_MEM)
@mock.patch("server_stats.disk", lambda path="/": OK_DISK)
class Render(unittest.TestCase):
    def test_quiet_day_shows_only_the_essentials(self):
        b = board()
        b.today.update(tries=10, capacity=10)
        b.next_try = status_board._now()
        text = b.render()
        self.assertIn("🟡 <b>Hunting</b> · ⬜️⬜️ <b>0/2</b>", text)
        self.assertIn("⏭ Next <tg-time", text)
        self.assertIn("📊 Today <b>10</b> tries", text)
        for absent in ("429", "⚠️", "🖥", "Σ", "<code>", "tg-spoiler", "🔭", "blockquote"):
            self.assertNotIn(absent, text)
        self.assertTrue(balanced(text))

    def test_429_line_with_last_time_and_problems_line(self):
        b = board()
        b.today.update(tries=200, capacity=184, throttled=15, errors=1)
        b.attempt("throttled", 90)
        text = b.render()
        self.assertIn("📊 Today <b>201</b> tries · 429: <b>16</b> (8%) · last <tg-time", text)
        self.assertEqual(text.count('format="r"'), 1)  # only "Next" ticks
        self.assertIn("⚠️ Errors <b>1</b>", text)
        self.assertNotIn("network", text)

    def test_scout_line_first_with_capacity_and_trouble(self):
        b = board()
        b.scout_interval = 1
        b.next_try = status_board._now()
        b.scout_checked()
        lines = b.render().splitlines()
        self.assertEqual(lines[2], "🔭 Scout every 1 s · 1 AD · <b>1</b> checks today")
        self.assertTrue(lines[3].startswith("⏭ Next"))
        b.scout_note("seen")
        b.scout_health = lambda: "report rate limited, checking every 2 s for now"
        self.assertEqual(b.render().splitlines()[2], "🔭 Scout every 1 s · 1 AD · <b>1</b> checks today"
                         " · capacity seen <b>1×</b> · ⚠️ report rate limited, checking every 2 s for now")
        b.phase = "done"
        self.assertNotIn("🔭", b.render())

    def test_won_slot_and_done_phase(self):
        b = board()
        b.have = {"arm"}
        b.phase = "done"
        text = b.render()
        self.assertIn("🟢 <b>Done</b> · ✅⬜️ <b>1/2</b>", text)
        self.assertNotIn("Next", text)

    def test_small_share_is_not_zero_percent(self):
        self.assertEqual(status_board._pct(6, 1235), "&lt;1%")  # HTML: a bare "<1" breaks parsing
        self.assertEqual(status_board._pct(0, 1235), "0%")
        self.assertEqual(status_board._pct(43, 2366), "2%")

    def test_tg_time_fallback_is_never_empty(self):
        when = datetime.datetime(2026, 11, 9, 7, 5, tzinfo=status_board.TZ)
        self.assertTrue(status_board.tg_time(when).endswith(">07:05</tg-time>"))
        self.assertIn('format="dt">09.11 07:05<', status_board.tg_time(when, "dt"))

    def test_server_line_only_when_nearly_full(self):
        b = board()
        self.assertNotIn("🖥", b.render())
        with mock.patch("server_stats.memory", lambda: {**OK_MEM, "percent": 91.0, "swap_used_mb": 1600}):
            line = [l for l in b.render().splitlines() if l.startswith("🖥")][0]
        self.assertEqual(line, "🖥 <b>RAM 91%</b> · <b>swap 1.6 GB</b> · disk 28%")


@mock.patch("server_stats.memory", lambda: OK_MEM)
@mock.patch("server_stats.disk", lambda path="/": OK_DISK)
class Journal(unittest.TestCase):
    def test_newest_first_in_a_collapsed_quote(self):
        b = board()
        b.event("first")
        b.event("second")
        self.assertNotIn("second", b.render())  # not on the board any more
        text = b.info()
        quote = text[text.index("<blockquote expandable>"):]
        self.assertLess(quote.index("second"), quote.index("first"))
        self.assertNotIn("tg-time", quote[:quote.index("</blockquote>")])  # phones draw it outside a folded quote

    def test_stop_then_start_is_one_restarted_line(self):
        b = board()
        b.event("▶️ started")
        b.event("⏹ stopped")
        b.event("▶️ started")
        self.assertEqual([j[1] for j in b.journal], ["▶️ started", "🔄 restarted"])
        b.event("⏹ stopped")
        b.event("▶️ started")
        self.assertEqual(b.journal[-1][1:], ["🔄 restarted", 2])

    def test_late_start_is_not_merged(self):
        b = board()
        b.event("⏹ stopped")
        b.journal[-1][0] = time.time() - status_board.RESTART_MERGE_S - 1
        b.event("▶️ started")
        self.assertEqual([j[1] for j in b.journal], ["⏹ stopped", "▶️ started"])

    def test_outage_becomes_a_range(self):
        b = board()
        b.event(status_board.OUTAGE_PREFIX + "09:31")
        b.outage_over()
        self.assertRegex(b.journal[-1][1], r"^📡 OCI unreachable 09:31–\d\d:\d\d$")

    def test_pause_memory_survives_a_restart(self):
        b = board()
        b.prev_429, b.below_edge = True, 3
        b.save()
        again = Board(["arm", "arm-2"], "AD-1")
        self.assertEqual((again.prev_429, again.below_edge), (True, 3))

    def test_old_429_lines_and_2_element_entries_load_cleanly(self):
        _setup.fresh_state()
        b = Board(["arm", "arm-2"], "AD-1")
        b.journal = [[1.0, "▶️ started"], [2.0, "⏳ 429 TooManyRequests, retried", 13]]
        b.save()
        again = Board(["arm", "arm-2"], "AD-1")
        self.assertEqual(again.journal, [[1.0, "▶️ started", 1]])

    def test_event_text_is_escaped(self):
        b = board()
        b.event("❌ OCI service error: <weird>")
        self.assertIn("&lt;weird&gt;", b.info())


@mock.patch("server_stats.memory", lambda: OK_MEM)
@mock.patch("server_stats.disk", lambda path="/": OK_DISK)
@mock.patch("server_stats.cpu_percent", lambda interval=0.5: 3.0)
@mock.patch("server_stats.load_avg", lambda: (0.21, 0.11, 0.08))
@mock.patch("server_stats.uptime_str", lambda: "3d 5h")
class Info(unittest.TestCase):
    def test_info_has_what_left_the_board(self):
        b = board()
        b.total = 656
        b.edge, b.hold, b.last_429 = 86.0, 12, time.time()
        text = b.info()
        for part in ("eu-test-1", "2 × A1.Flex · 1 OCPU · 6 GB each", "⬜️ arm  ⬜️ arm-2",
                     "🗓 Hunting <b>", "Σ <b>656</b> tries", "range 15–300 s",
                     "OCI limit ≈ 86 s · last 429 <tg-time", "holding 12 more tries",
                     "CPU 3% · load 0.21 0.11 0.08", "swap 174 MB", "up 3d 5h", "🔖 Code "):
            self.assertIn(part, text)
        self.assertTrue(balanced(text))

    def test_info_before_any_429(self):
        self.assertIn("OCI limit not hit yet", board().info())

    def test_info_scout_section_only_when_it_runs(self):
        b = board()
        self.assertNotIn("Scout", b.info())
        b.scout_interval = 2
        b.scout_checked()
        b.scout_note("seen")
        b.scout_note("false")
        text = b.info()
        for part in ("🔭 <b>Scout</b> every 2 s · <b>1</b> checks today",
                     "capacity seen <b>1×</b> · launch won 0 · false alarm 1",
                     "wins without a scout signal: 0"):
            self.assertIn(part, text)


class DaySummary(unittest.TestCase):
    def test_summary_after_midnight(self):
        b = board()
        b.day = "2026-11-08"
        b.today.update(tries=640, capacity=620, throttled=15, network=5, checks=43200, seen=1)
        b.edge = 86.0
        b.roll_day_if_new()
        text = _setup.sent[-1][1]["text"]
        self.assertEqual(text.splitlines(), [
            "📊 <b>Day 08.11</b> · <b>640</b> tries",
            "🚦 Throttled (429) <b>15</b> · 2%",
            "⚠️ Network <b>5</b> · see /log",
            "🎚 OCI limit ≈ 86 s",
            "🔭 Scout <b>43 200</b> checks · capacity seen <b>1×</b>",
        ])
        self.assertEqual(b.today["tries"], 0)

    def test_clean_day(self):
        b = board()
        b.day = "2026-11-08"
        b.today.update(tries=10, capacity=10)
        b.roll_day_if_new()
        self.assertIn("✅ No errors", _setup.sent[-1][1]["text"])



@mock.patch("server_stats.memory", lambda: OK_MEM)
@mock.patch("server_stats.disk", lambda path="/": OK_DISK)
class TelegramRefresh(unittest.TestCase):
    """What the board does with each answer to editMessageText."""

    def run_edits(self, answers):
        b = board()
        b.msg_id = 100
        it = iter(answers)
        with mock.patch("notifier.edit_message", lambda mid, text: next(it)), \
                mock.patch("notifier.send_message", return_value=200) as send, \
                mock.patch("notifier.unpin_message") as unpin, \
                mock.patch("notifier.pin_message") as pin:
            for _ in answers:
                b.refresh()
        return b, send, unpin, pin

    def test_network_failures_keep_the_message(self):
        b, send, _, _ = self.run_edits(["failed"] * 5)
        self.assertEqual(b.msg_id, 100)
        send.assert_not_called()

    def test_gone_sends_and_pins_a_new_one(self):
        b, send, unpin, pin = self.run_edits(["gone"])
        self.assertEqual(b.msg_id, 200)
        unpin.assert_called_once_with(100)
        pin.assert_called_once_with(200)

    def test_new_one_only_after_refusals_in_a_row(self):
        b, send, _, _ = self.run_edits(["refused", "refused", "ok", "refused", "refused"])
        self.assertEqual(b.msg_id, 100)  # an "ok" between resets the count
        send.assert_not_called()
        b, send, _, _ = self.run_edits(["refused"] * status_board.REFUSALS_BEFORE_RESEND)
        self.assertEqual(b.msg_id, 200)

    def test_telegram_down_for_the_new_message_keeps_the_old_id(self):
        b = board()
        b.msg_id = 100
        with mock.patch("notifier.edit_message", lambda mid, text: "gone"), \
                mock.patch("notifier.send_message", return_value=None), \
                mock.patch("notifier.pin_message") as pin:
            b.refresh()
        self.assertEqual(b.msg_id, 100)
        pin.assert_not_called()


class TelegramLayer(unittest.TestCase):
    """notifier.edit_message on Telegram's real answers (requests faked)."""

    def edit(self, reply):
        resp = mock.Mock()
        resp.json.return_value = reply
        with mock.patch("notifier._api", _setup.real_api), \
                mock.patch("requests.post", return_value=resp), \
                self.assertLogs("notifier", "INFO") as logs:
            logging.getLogger("notifier").info("start")
            result = notifier.edit_message(1, "x")
        return result, [l for l in logs.output if "start" not in l]

    def test_not_modified_is_ok_and_silent(self):
        result, logs = self.edit({"ok": False, "description": "Bad Request: message is not modified: same"})
        self.assertEqual(result, "ok")
        self.assertEqual(logs, [])

    def test_answers_mapped(self):
        self.assertEqual(self.edit({"ok": True})[0], "ok")
        self.assertEqual(self.edit({"ok": False, "error_code": 429, "description": "retry after 4"})[0], "failed")
        self.assertEqual(self.edit({"ok": False, "description": "message to edit not found"})[0], "gone")
        result, logs = self.edit({"ok": False, "description": "can't parse entities"})
        self.assertEqual(result, "refused")
        self.assertTrue(logs)  # a real refusal is logged


if __name__ == "__main__":
    unittest.main()
