"""Scheduled downloads: the hours themselves, and the manager keeping to them."""
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from app import manager as M
from app import schedule as S
import test_manager as T

PARIS = "Europe/Paris"


def hours(*ranges):
    """hours((22, 24), (0, 7)) -> the 48 half hours."""
    return "".join("1" if any(a * 2 <= i < b * 2 for a, b in ranges) else "0" for i in range(48))


def at(y, mo, d, h, mi=0, tz=PARIS):
    return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(tz)).timestamp()


NIGHT = {"slots": hours((22, 24), (0, 7)), "tz": PARIS}


class Hours(unittest.TestCase):
    def test_over_midnight(self):
        s = S.clean(NIGHT)
        for h, mi, want in ((21, 59, False), (22, 0, True), (23, 59, True), (0, 0, True), (6, 59, True), (7, 0, False)):
            self.assertEqual(S.is_open(s, at(2026, 12, 25, h, mi)), want, (h, mi))
        self.assertEqual(S.next_change(s, at(2026, 12, 25, 12)), at(2026, 12, 25, 22))
        self.assertEqual(S.next_change(s, at(2026, 12, 25, 23)), at(2026, 12, 26, 7))

    def test_the_zone_it_was_picked_in(self):
        s = S.clean(NIGHT)
        self.assertTrue(S.is_open(s, at(2026, 12, 25, 21, 0, "UTC")))       # 22:00 in Paris
        self.assertFalse(S.is_open(s, at(2026, 12, 25, 6, 30, "UTC")))      # 07:30 in Paris

    def test_daylight_saving(self):
        # Clocks go forward on 2027-03-28: the night is an hour shorter, 07:00 stays 07:00.
        s = S.clean(NIGHT)
        self.assertEqual(S.next_change(s, at(2027, 3, 27, 23)), at(2027, 3, 28, 7))
        self.assertEqual(at(2027, 3, 28, 7) - at(2027, 3, 27, 23), 7 * 3600)

    def test_delay(self):
        now = at(2026, 12, 25, 12)
        s = S.clean({"slots": "", "tz": PARIS, "delay_minutes": 90}, now=now)
        self.assertFalse(S.is_open(s, now + 89 * 60))
        self.assertTrue(S.is_open(s, now + 90 * 60))
        self.assertEqual(S.next_change(s, now), now + 90 * 60)
        # With hours too, it waits for both.
        s = S.clean({**NIGHT, "delay_minutes": 11 * 60}, now=now)
        self.assertEqual(S.next_change(s, now), at(2026, 12, 25, 23))
        s = S.clean({**NIGHT, "delay_minutes": 20 * 60}, now=now)           # 08:00: next is 22:00
        self.assertEqual(S.next_change(s, now), at(2026, 12, 26, 22))
        self.assertEqual(S.clean(NIGHT, s)["after"], s["after"])            # an edit keeps it...
        self.assertIsNone(S.clean({**NIGHT, "delay_minutes": 0}, s)["after"])   # ...unless told

    def test_casablanca_unless_told(self):
        s = S.clean({"slots": NIGHT["slots"]})
        self.assertEqual(s["tz"], "Africa/Casablanca")
        self.assertTrue(S.is_open(s, at(2026, 12, 25, 22, 0, "Africa/Casablanca")))
        now = at(2026, 12, 25, 12)
        self.assertEqual(S.label(at(2026, 12, 25, 22), now, PARIS), "22:00")
        self.assertEqual(S.label(at(2026, 12, 26, 7), now, PARIS), "Sat 26 Dec 07:00")

    def test_clean(self):
        self.assertIsNone(S.clean(None))
        self.assertIsNone(S.clean({"slots": "1" * 48, "tz": PARIS}))
        for bad in ("x", {"slots": "0" * 48, "tz": PARIS}, {"slots": "1" * 47, "tz": PARIS}, {"slots": 5, "tz": PARIS},
                    {"slots": hours((1, 2)), "tz": "Mars/Base"}, {"slots": hours((1, 2)), "tz": "../../etc/passwd"},
                    {"tz": PARIS, "delay_minutes": -1}, {"tz": PARIS, "delay_minutes": "5"},
                    {"tz": PARIS, "delay_minutes": float("nan")}, {"tz": PARIS, "delay_minutes": True}):
            with self.assertRaises(ValueError, msg=bad):
                S.clean(bad)
        self.assertIsNone(S.load({"slots": "junk"}))
        self.assertIsNone(S.load("junk"))


class SlowDownloader(T.FakeDownloader):
    """Files that never finish by themselves, and pause for real."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.state, self.flaky = {}, 0

    def add(self, *a, **kw):
        gid = super().add(*a, **kw)
        self.state[gid] = "active"
        return gid

    def pause(self, gid):
        if self.flaky:
            self.flaky -= 1
            raise OSError("aria2 is busy")
        assert self.state[gid] == "active"
        self.state[gid] = "paused"

    def unpause(self, gid):
        assert self.state[gid] == "paused"
        self.state[gid] = "active"

    def status(self, gid):
        s = self.state[gid]
        return {"status": s, "totalLength": "10", "completedLength": "10" if s == "complete" else "5",
                "downloadSpeed": "1" if s == "active" else "0"}


class Clock:
    """time, with a now the test moves. The engine's own waits stay real."""
    def __init__(self, now):
        self.offset = now - time.time()

    def set(self, now):
        self.offset = now - time.time()

    def time(self):
        return time.time() + self.offset

    def __getattr__(self, name):
        return getattr(time, name)


OTHER = [u.replace("Game_Name", "Other_Game").replace("abc", "xyz") for u in T.LINKS]


@mock.patch.object(M, "Downloader", SlowDownloader)
@mock.patch.object(M, "SubprocessResolver", T.FakeResolver)
@mock.patch.object(M, "find_unrar", lambda: None)
@mock.patch.object(M, "TICK_S", 0.03)
class Scheduled(unittest.TestCase):
    def setUp(self):
        T.FakeResolver.dead, T.FakeResolver.tried, T.FakeResolver.calls = set(), [], 0
        self.clock = Clock(at(2026, 12, 25, 12))
        p = mock.patch.object(M, "time", self.clock)
        p.start()
        self.addCleanup(p.stop)
        self.root = Path(tempfile.mkdtemp())
        self.m = M.Manager(self.root)
        self.m.start()
        self.addCleanup(lambda: self.m.shutdown())

    def add(self, links=T.LINKS, sched=NIGHT):
        return self.m.add(None, links, extract=False, sched=S.clean(sched, now=self.clock.time()))

    def states(self, g):
        d = self.m.downloader
        return [d.state.get(p.gid) if d and p.gid else None for p in g.parts]

    def until(self, g, *want):
        self.assertTrue(T.wait(lambda: self.states(g) == list(want), 5), (self.states(g), self.m.snapshot()))

    def view(self, g):
        return next(x for x in self.m.snapshot()["games"] if x["id"] == g.id)

    def test_starts_and_stops_with_its_hours(self):
        g = self.add()
        time.sleep(0.3)
        self.assertEqual(T.FakeResolver.calls, 0)                  # noon: nothing starts
        v = self.view(g)
        self.assertEqual((v["state"], v["held"], v["schedule"]["open"]), ("queued", "schedule", False))
        self.assertEqual(v["schedule"]["change"], at(2026, 12, 25, 22))
        self.clock.set(at(2026, 12, 25, 22, 0))
        self.until(g, "active", "active")
        self.m.downloader.flaky = 1                                # a hiccup doesn't leave one running
        self.clock.set(at(2026, 12, 26, 7, 0))
        self.until(g, "paused", "paused")
        self.assertEqual(self.view(g)["held"], "schedule")
        self.clock.set(at(2026, 12, 26, 22, 0))
        self.until(g, "active", "active")
        for p in g.parts:
            self.m.downloader.state[p.gid] = "complete"
        self.assertTrue(T.wait(lambda: g.state == "done", 5), self.m.snapshot())

    def test_a_pause_by_hand_outlives_the_hours(self):
        self.clock.set(at(2026, 12, 25, 23))
        g = self.add()
        self.until(g, "active", "active")
        self.assertTrue(self.m.pause(g.id))
        self.clock.set(at(2026, 12, 26, 12))
        self.assertTrue(T.wait(lambda: g.held == "schedule"))
        self.clock.set(at(2026, 12, 26, 23))
        self.assertTrue(T.wait(lambda: not g.held))
        time.sleep(0.15)
        self.assertEqual((g.state, self.states(g)), ("paused", ["paused"] * 2))
        # Resumed outside its hours, it waits for them.
        self.clock.set(at(2026, 12, 27, 12))
        self.assertTrue(T.wait(lambda: g.held == "schedule"))
        self.assertTrue(self.m.resume(g.id))
        time.sleep(0.15)
        self.assertEqual(self.states(g), ["paused"] * 2)
        self.clock.set(at(2026, 12, 27, 23))
        self.until(g, "active", "active")

    def test_picking_hours_ends_a_pause(self):
        """Seen live 2026-12-25: hours set on a paused download, which then never started."""
        g = self.add(sched=None)
        self.until(g, "active", "active")
        self.assertTrue(self.m.pause(g.id))
        time.sleep(0.1)
        self.assertTrue(self.m.set_schedule(g.id, NIGHT))           # noon: it waits, without a blip
        self.assertEqual((g.state, self.states(g)), ("downloading", ["paused"] * 2))
        time.sleep(0.15)
        self.assertEqual(self.states(g), ["paused"] * 2)
        self.clock.set(at(2026, 12, 25, 22))
        self.until(g, "active", "active")
        self.assertTrue(self.m.pause(g.id))
        self.assertTrue(self.m.set_schedule(g.id, NIGHT))           # inside its hours: at once
        self.until(g, "active", "active")
        self.assertTrue(self.m.pause(g.id))
        self.assertTrue(self.m.set_schedule(g.id, None))            # "start now" means it
        self.until(g, "active", "active")

    def test_takes_the_turn_when_its_hours_open(self):
        big, night = self.add(OTHER, None), self.add()
        self.until(big, "active", "active")
        self.clock.set(at(2026, 12, 25, 22))
        self.until(night, "active", "active")
        self.until(big, "paused", "paused")
        self.assertEqual(self.view(big)["held"], "turn")
        self.clock.set(at(2026, 12, 26, 7))
        self.until(night, "paused", "paused")
        self.until(big, "active", "active")

    def test_finishes_after_its_hours_if_all_is_there(self):
        self.clock.set(at(2026, 12, 25, 23))
        g = self.add()
        self.until(g, "active", "active")
        with self.m.lock:
            for p in g.parts:
                self.m.downloader.state[p.gid] = "complete"
            self.clock.set(at(2026, 12, 26, 7))
        self.assertTrue(T.wait(lambda: g.state == "done", 5), self.m.snapshot())

    def test_change_it_and_restart(self):
        g = self.add()
        self.assertTrue(T.wait(lambda: g.held == "schedule"))
        self.m.shutdown()
        self.m = M.Manager(self.root)
        self.m.start()
        g = self.m.get(g.id)
        self.assertEqual(g.schedule["slots"], NIGHT["slots"])
        time.sleep(0.2)
        self.assertEqual(T.FakeResolver.calls, 0)
        with self.assertRaises(ValueError):
            self.m.set_schedule(g.id, {"slots": "0" * 48, "tz": PARIS})
        self.assertTrue(self.m.set_schedule(g.id, None))            # start now
        self.until(g, "active", "active")


class Api(unittest.TestCase):
    def test_over_http(self):
        import json
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from app import web as W
        m = M.Manager(tempfile.mkdtemp())       # never started: nothing downloads
        srv = ThreadingHTTPServer(("127.0.0.1", 0), W.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def post(path, body):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}", json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        text = "\n".join(T.LINKS)
        with mock.patch.object(W.Handler, "open_access", True, create=True), mock.patch.object(W, "MANAGER", m):
            code, d = post("/api/downloads", {"text": text, "schedule": {**NIGHT, "delay_minutes": 60}})
            self.assertEqual(code, 201, d)
            g = m.get(d["id"])
            self.assertEqual(g.schedule["slots"], NIGHT["slots"])
            self.assertAlmostEqual(g.schedule["after"], time.time() + 3600, delta=30)
            self.assertEqual(post("/api/downloads", {"text": text, "schedule": {"slots": "0" * 48}})[0], 400)
            self.assertEqual(len(m.games), 1)
            self.assertEqual(post(f"/api/downloads/{g.id}/schedule", {"schedule": {"slots": "2"}})[0], 400)
            self.assertEqual(post(f"/api/downloads/{g.id}/schedule", {"schedule": None})[0], 200)
            self.assertIsNone(g.schedule)
            g.state = "done"
            self.assertEqual(post(f"/api/downloads/{g.id}/schedule", {"schedule": NIGHT})[0], 409)

    def test_kept_through_a_link_check(self):
        from app import web as W
        sched = S.clean(NIGHT)
        job = W.Job("https://pixeldrain.com/u/AbCd1234")
        job.autostart = {"schedule": sched}
        m = M.Manager(tempfile.mkdtemp())
        with mock.patch.object(W, "fast_resolve", return_value=("https://x/", "Tool.rar")), \
                mock.patch.object(W, "probe", return_value=(1, None)), mock.patch.object(W, "MANAGER", m), \
                mock.patch.object(W, "_pool", mock.Mock(submit=lambda fn, *a: fn(*a))):
            W.run_job(job)
        self.assertEqual(m.games[0].schedule, sched)


if __name__ == "__main__":
    unittest.main()
