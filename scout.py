"""scout.py — asks OCI "is there A1 capacity?" every second, in every AD, and wakes the hunter
the moment the answer is yes.

The compute capacity report has its own rate limit, far higher than LaunchInstance's
(measured 2026-11-09: no 429 at 1 call/s for 3 min or every 2 s for 20 min, and the
Frankfurt hunter's launch 429s did not go up meanwhile; 2026-11-15: 3 ADs every
second for 3 min on Frankfurt, 540 calls, no 429, ~0.1 s per call). So every round
checks all ADs, once a second by default. It only adds shots: the hunter's normal
launches go on unchanged, in case the report turns out to be late or wrong.
"""

import logging
import threading
import time

import oci.exceptions

import config
import oci_client

logger = logging.getLogger(__name__)

RETRY_NET_S = 10          # a scout shot hit a network blip / 5xx: again in 10 s if still available
ERROR_MUTE_S = 300        # a scout shot got a real error (it would only repeat): ignore the scout 5 min
MAX_INTERVAL_S = 60       # the report itself got a 429: interval doubles, up to this
SPEED_UP_AFTER_S = 60     # this long without a 429 after slowing down → halve the interval again
ERROR_WAIT_S = 30         # the report failed (network / other error) for an AD: ask that AD again after this


def _short(ad: str) -> str:
    return "AD-" + ad.rsplit("-", 1)[-1] if "-AD-" in ad.upper() else ad


class Scout:
    def __init__(self, ads: list, interval: float, check=None, on_check=None, on_seen=None):
        self.ads = ads
        self.base = self.interval = interval
        self.check = check or oci_client.capacity_status
        self.on_check = on_check or (lambda: None)   # counts checks on the board
        self.on_seen = on_seen or (lambda ad: None)  # capacity newly seen in an AD; must not block: the launch waits for it
        self.wake = threading.Event()                # set on "yes" when not muted
        self._lock = threading.Lock()
        self._seen = {}       # ad → when the current "yes" window started
        self._last_yes = {}   # ad → time of the latest "yes"
        self._muted_until = 0.0
        self._calm_since = 0.0  # the last 429 or the last speed-up after one
        self._failing = {}    # ad → [failures in a row, last error, don't ask before (unix)]
        self._rounds = 0      # each round starts one AD further: a 429 mid-round isn't always the same AD's loss
        self._round_s = 0.0   # how long the last round's calls took
        self._odd = set()     # statuses other than yes/no, logged once each
        self._false = set()   # ADs whose "yes" a launch just called false: ignored until "no"
        self._next_wait = interval

    def fresh_s(self) -> float:
        """A "yes" counts while no newer answer for that AD could have come in
        (every AD is checked once per round; a round's calls take ~0.1 s each,
        longer when OCI is slow)."""
        return self.interval + self._round_s + 5

    def take(self) -> str | None:
        """The AD with the freshest "yes", or None (none, or muted)."""
        now = time.time()
        with self._lock:
            if now < self._muted_until:
                return None
            fresh = {ad: t for ad, t in self._last_yes.items()
                     if now - t <= self.fresh_s() and ad not in self._false}
            return max(fresh, key=fresh.get) if fresh else None

    def mute(self, seconds: float) -> None:
        with self._lock:
            self._muted_until = max(self._muted_until, time.time() + seconds)

    def false_alarm(self, ad: str) -> None:
        """The launch in `ad` said "out of capacity" right after a "yes". If the report
        keeps saying yes there, it's wrong for us: ignore that AD until it says no
        (otherwise: a new "capacity seen", a shot, a false alarm, again and again).
        The other ADs stay watched."""
        with self._lock:
            self._last_yes.pop(ad, None)
            self._false.add(ad)

    def health(self) -> str:
        """"" while all is well; else what keeps failing or slowing the scout (for /info)."""
        if self._failing:
            # a copy: the board asks from its own thread while the scout changes it
            ad, (n, err, _) = max(dict(self._failing).items(), key=lambda kv: kv[1][0])
            return f"report failing for {_short(ad)} ({n} in a row): {err}"
        if self.interval > self.base:
            return f"report rate limited, checking every {self.interval:g} s for now"
        return ""

    def step(self) -> None:
        """One round: a report call for every AD, back to back (~0.1 s each), so each
        AD is looked at every `interval` seconds. A 429 ends the round early. An AD
        whose call failed is skipped for ERROR_WAIT_S; the others go on."""
        self._next_wait = self.interval
        started = time.time()
        n = len(self.ads)
        order = [self.ads[(self._rounds + i) % n] for i in range(n)]
        self._rounds += 1
        results = []
        for ad in order:
            failing = self._failing.get(ad)
            if failing and time.time() < failing[2]:
                continue
            results.append(self._check(ad))
            if results[-1] == "429":
                break
        self._round_s = time.time() - started
        if "ok" not in results and self._failing:
            # nothing answered: sleep until the first failing AD may be asked again
            soonest = min(f[2] for f in self._failing.values())
            self._next_wait = max(self.interval, soonest - time.time())
        if "429" not in results and "ok" in results and self.interval > self.base:
            # by the clock, not by rounds: 100 rounds at 32 s kept the scout slow for
            # almost an hour per step (Frankfurt, December 2026)
            if time.time() - self._calm_since >= SPEED_UP_AFTER_S:
                self.interval = max(self.base, self.interval / 2)
                self._next_wait = self.interval
                self._calm_since = time.time()

    def _check(self, ad: str) -> str:
        """One report call for one AD: "ok", "429", or what went wrong."""
        try:
            status = self.check(ad)
        except oci.exceptions.ServiceError as e:
            if e.status == 429:
                self.interval = min(MAX_INTERVAL_S, self.interval * 2)
                self._next_wait = self.interval
                self._calm_since = time.time()
                logger.warning("Scout: capacity report rate limited, checking every %g s now", self.interval)
                return "429"
            return self._failed(ad, f"{e.status} {e.code}")
        except Exception as e:
            return self._failed(ad, f"{type(e).__name__}: {e}")
        if self._failing.pop(ad, None):
            logger.info("Scout: report answers again for %s", _short(ad))
        self.on_check()
        if status not in ("AVAILABLE", "OUT_OF_HOST_CAPACITY") and status not in self._odd:
            self._odd.add(status)
            logger.info("Scout: report answered %s for %s", status, _short(ad))

        now = time.time()
        fire, new, started = False, False, None
        with self._lock:
            if status == "AVAILABLE":
                new = ad not in self._seen
                if new:
                    self._seen[ad] = now
                self._last_yes[ad] = now
                fire = now >= self._muted_until and ad not in self._false
            else:
                started = self._seen.pop(ad, None)
                self._last_yes.pop(ad, None)
                self._false.discard(ad)
        if status == "AVAILABLE":
            if new:
                logger.info("Scout: capacity AVAILABLE in %s", _short(ad))
                self.on_seen(ad)
        elif started:
            logger.info("Scout: %s out of capacity again after %d s", _short(ad), now - started)
        if fire:
            self.wake.set()
        return "ok"

    def _failed(self, ad: str, what: str) -> str:
        n = self._failing.get(ad, [0])[0] + 1
        self._failing[ad] = [n, what, time.time() + ERROR_WAIT_S]
        if n in (1, 10) or n % 100 == 0:
            logger.warning("Scout: capacity report failed for %s (%d in a row): %s", _short(ad), n, what)
        return "error"

    def run(self, stop: threading.Event) -> None:
        logger.info("Scout: checking A1 capacity every %g s (%s)", self.interval,
                    ", ".join(_short(ad) for ad in self.ads))
        while not stop.is_set():
            try:
                self.step()
            except Exception as e:  # never let the scout thread die
                logger.warning("Scout: round failed: %s", e)
                self._next_wait = max(self.interval, ERROR_WAIT_S)
            stop.wait(self._next_wait)
