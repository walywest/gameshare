"""Game updates: the page parser, the manager (aria2 and the resolver faked) and the web API.

Canned pages only: never a real FitGirl download (AGENTS.md rule 3).
"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from app import manager as M
from app import web as W
from app.scraper import parse_page

from test_manager import FakeDownloader, FakeResolver, wait

PAGE_URL = "https://fitgirl-repacks.site/game-name/"
REPACK = [f"https://fuckingfast.co/rp{i}#Game_Name_--_fitgirl-repacks.site_--_.part{i}.rar" for i in (1, 2)]
DIRECT = [f"https://datanodes.to/upd000000{i}/Game.Update.v1.3.part{i}.rar" for i in (1, 2)]
FC_A, FC_B, FC_C = (f"https://filecrypt.cc/Container/{x}.html" for x in ("AAA", "BBB", "CCC"))
OLD = "https://datanodes.to/old0000009/Old.Win7.Update.rar"


def page(repack=REPACK, updates=True, heading="Game Name – v1.2"):
    box = f"""
<h3>Game Updates (by others)</h3>
<div class="box">
Game Update v1.3 (2 parts)<br>
<a href="{DIRECT[0]}">Game.Update.v1.3.part1.rar</a><br>
<a href="{DIRECT[1]}">Game.Update.v1.3.part2.rar</a><br>
or<br>
<a href="{FC_A}">Game.Update.v1.3-RUNE</a> (Source: scene) | <a href="{FC_B}">FC Mirror</a><br>
and then<br>
<a href="{FC_C}">Game.Hotfix.v1.3.1-RUNE</a>
</div>
<a href="https://cs.rin.ru/forum/viewtopic.php?t=1">Discussion and (possible) future updates on CS.RIN.RU thread</a>
<div class="su-spoiler"><div class="su-spoiler-title">Windows 7 build</div><div class="su-spoiler-content">
<h3>Game Updates</h3><div>Win7 update<br><a href="{OLD}">Old.Win7.Update.rar</a></div>
</div></div>""" if updates else ""
    parts = "".join(f'<li><a href="{u}">part</a></li>' for u in repack)
    return f"""<html><head><title>Game Name – FitGirl Repacks</title></head><body>
<article><h1 class="entry-title">{heading}</h1>
<h3>Download Mirrors (Direct Links)</h3><ul>{parts}</ul>{box}
</article></body></html>"""


class ParseTest(unittest.TestCase):
    def test_updates_kept_apart_from_the_repack(self):
        r = parse_page(page())
        self.assertEqual(r.links, REPACK)            # no update link, not even the spoiler's
        self.assertEqual(r.release, "Game Name – v1.2")
        self.assertEqual([(u["name"], u["join"], u["direct"]) for u in r.updates], [
            ("Game Update v1.3 (2 parts)", "", True),
            ("Game.Update.v1.3-RUNE", "or", False),
            ("Game.Hotfix.v1.3.1-RUNE", "and then", False)])
        direct, fc, hotfix = r.updates
        self.assertEqual(direct["links"], DIRECT)
        self.assertEqual(direct["set"], "Game.Update.v1.3")
        self.assertEqual(fc["links"], [FC_A, FC_B])  # its "| FC Mirror" copy
        self.assertEqual(fc["source"], "scene")
        self.assertEqual(hotfix["links"], [FC_C])
        self.assertNotIn(OLD, json.dumps(r.updates))  # the spoiler's box: an older build

    def test_page_without_updates(self):
        r = parse_page(page(updates=False))
        self.assertEqual((r.links, r.updates), (REPACK, []))

    def test_saved_real_pages_when_present(self):
        saved = Path("/root/fitfast-updates-pages/7dtd.html")
        if not saved.exists():
            self.skipTest("no saved pages here")
        r = parse_page(saved.read_text())
        self.assertEqual(len(r.links), 6)
        self.assertEqual([u["direct"] for u in r.updates], [False, False])
        self.assertTrue(all("filecrypt.cc" in u["links"][0] for u in r.updates))


@mock.patch.object(M, "Downloader", FakeDownloader)
@mock.patch.object(M, "SubprocessResolver", FakeResolver)
@mock.patch.object(M, "find_unrar", lambda: None)
@mock.patch.object(M, "TICK_S", 0.05)
class ManagerUpdatesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        FakeResolver.calls = 0
        FakeResolver.dead, FakeResolver.tried = set(), []
        self.html = page()
        p = mock.patch.object(M, "fast_scrape", lambda url, timeout=30.0: parse_page(self.html))
        p.start()
        self.addCleanup(p.stop)
        self.m = M.Manager(self.root)
        self.m.start()
        self.addCleanup(self.m.shutdown)

    def done(self, g):
        self.assertTrue(wait(lambda: self.m.get(g.id).state == "done"), self.m.snapshot())
        return self.m.get(g.id)

    def update(self, g, i):
        return g.view()["updates"][i]

    def test_direct_update_in_its_own_folder_after_the_repack(self):
        g = self.done(self.m.add(PAGE_URL, [], extract=False))
        self.assertEqual(FakeResolver.tried, REPACK + DIRECT)      # repack first
        folder = self.root / g.path()
        up = folder / "Updates" / "Game.Update.v1.3"
        self.assertTrue((up / "Game.Update.v1.3.part1.rar").exists())
        self.assertTrue((up / ".fitfast.json").exists())           # its own manifest
        self.assertIn(DIRECT[0], json.loads((up / ".fitfast.json").read_text())["files"])
        self.assertFalse((folder / "Game.Update.v1.3.part1.rar").exists())
        self.assertEqual(self.update(g, 0)["state"], "downloaded")
        self.assertEqual(self.update(g, 0)["folder"], "Updates/Game.Update.v1.3")
        self.assertEqual([self.update(g, i)["state"] for i in (1, 2)], ["needs links"] * 2)
        self.assertEqual(self.update(g, 1)["links"], [FC_A, FC_B])

    def test_updates_off_then_download_one(self):
        g = self.done(self.m.add(PAGE_URL, [], extract=False, with_updates=False))
        self.assertEqual(FakeResolver.tried, REPACK)
        self.assertEqual(self.update(g, 0)["state"], "not downloaded")
        with self.assertRaises(ValueError):       # behind filecrypt: needs pasted links
            self.m.add_update(g.id, FC_A)
        with self.assertRaises(KeyError):
            self.m.add_update(g.id, "nope")
        self.assertEqual(self.m.add_update(g.id, self.update(g, 0)["key"]), 2)
        g = self.done(g)
        self.assertEqual(FakeResolver.tried, REPACK + DIRECT)
        self.assertEqual(self.update(g, 0)["state"], "downloaded")

    def test_pasted_links_for_a_protected_update(self):
        g = self.done(self.m.add(PAGE_URL, [], extract=False))
        pasted = [f"https://fuckingfast.co/fc{i}#Game.Update.v1.3-RUNE.part{i}.rar" for i in (1, 2)]
        self.assertEqual(self.m.add_update(g.id, FC_A, pasted), 2)
        g = self.done(g)
        self.assertEqual(FakeResolver.tried[-2:], pasted)
        u = self.update(g, 1)
        self.assertEqual((u["state"], u["parts"]), ("downloaded", 2))
        self.assertTrue((self.root / g.path() / u["folder"] / "Game.Update.v1.3-RUNE.part1.rar").exists())

    def mid_turn(self):
        """A game whose turn is running, on a manager whose engine isn't (no race with it)."""
        m = M.Manager(self.root / "other")
        g = m.add(PAGE_URL, [], extract=False)
        g.parts = [M.Part(u) for u in REPACK]
        g.state, g.started = "downloading", True
        return m, g

    def test_check_mid_download_only_records(self):
        m, g = self.mid_turn()
        self.assertTrue(m.check(g.id))
        self.assertTrue(wait(lambda: not g.checking and len(g.updates) == 3))
        self.assertEqual([p.source for p in g.parts], REPACK)        # nothing added to a running turn
        self.assertEqual(g.view()["updates"][0]["state"], "not downloaded")
        with self.assertRaises(ValueError):
            m.add_update(g.id, g.updates[0]["key"])
        with self.assertRaises(ValueError):
            m.add_update(g.id, FC_A, ["https://fuckingfast.co/x1#a.rar"])

    def test_a_new_repack_is_flagged_not_downloaded(self):
        g = self.done(self.m.add(PAGE_URL, [], extract=False))
        tried = list(FakeResolver.tried)
        newer = [u.replace("/rp", "/nw") for u in REPACK]
        self.html = page(repack=newer, heading="Game Name – v2.0")
        self.m.check(g.id)
        self.assertTrue(wait(lambda: self.m.get(g.id).newer == "Game Name – v2.0"))
        self.assertEqual(FakeResolver.tried, tried)
        self.assertEqual(self.m.get(g.id).state, "done")

    def test_folder_holding_another_repack_is_not_reused(self):
        old = self.root / "FitFast" / "Game Name"
        old.mkdir(parents=True)
        (old / "Game_Name_--_fitgirl-repacks.site_--_.part1.rar").write_bytes(b"old")
        g = self.done(self.m.add(PAGE_URL, [], extract=False))
        self.assertNotEqual(g.folder, "Game Name")
        self.assertEqual((old / "Game_Name_--_fitgirl-repacks.site_--_.part1.rar").read_bytes(), b"old")

    def test_legacy_update_already_in_the_games_folder(self):
        self.html = page(updates=False)
        g = self.done(self.m.add(PAGE_URL, [], extract=False))
        with self.m.lock:                       # downloaded with the repack, before updates were apart
            for link in DIRECT:
                p = M.Part(link)
                p.state = "done"
                g.parts.append(p)
        self.html = page()
        self.m.check(g.id)
        self.assertTrue(wait(lambda: len(self.m.get(g.id).updates) == 3))
        self.assertEqual(self.update(g, 0)["state"], "in the game's folder")
        self.assertEqual(self.m.get(g.id).state, "done")
        with self.assertRaises(ValueError):
            self.m.add_update(g.id, self.update(g, 0)["key"])

    def test_save_and_load_keep_updates(self):
        g = self.done(self.m.add(PAGE_URL, [], extract=False, with_updates=True))
        self.m.shutdown()
        m2 = M.Manager(self.root)
        m2.load()
        g2 = m2.get(g.id)
        self.assertEqual(g2.view()["updates"], g.view()["updates"])
        self.assertEqual(g2.release, "Game Name – v1.2")
        self.assertEqual({p.sub for p in g2.parts}, {"", "Updates/Game.Update.v1.3"})

    def test_old_finished_game_is_never_extracted_again(self):
        g = M.Game.load({"id": "oldgame1", "page": PAGE_URL, "links": REPACK, "state": "done",
                         "extract": True, "parts": [{"source": u, "state": "done"} for u in REPACK]})
        self.assertEqual(g.extracted, [""])


@mock.patch.object(M, "Downloader", FakeDownloader)
@mock.patch.object(M, "SubprocessResolver", FakeResolver)
@mock.patch.object(M, "TICK_S", 0.05)
class ExtractUpdatesTest(unittest.TestCase):
    def test_each_folder_extracted_once(self):
        root = Path(tempfile.mkdtemp())
        FakeResolver.dead, FakeResolver.tried = set(), []
        calls = []

        def extract_all(folder, delete_after=False, on_set_start=None):
            calls.append(Path(folder).relative_to(root / "FitFast"))
            return 1, 0

        with mock.patch.object(M, "fast_scrape", lambda url, timeout=30.0: parse_page(page())), \
             mock.patch.object(M, "find_unrar", lambda: "unrar"), \
             mock.patch.object(M, "extract_all", extract_all):
            m = M.Manager(root)
            m.start()
            try:
                g = m.add(PAGE_URL, [], extract=True)
                self.assertTrue(wait(lambda: m.get(g.id).state == "done"), m.snapshot())
                name = g.folder
                self.assertEqual(calls, [Path(name), Path(name, "Updates", "Game.Update.v1.3")])
                self.assertEqual(g.view()["updates"][0]["state"], "extracted")
                pasted = ["https://fuckingfast.co/hf1#Game.Hotfix.v1.3.1-RUNE.rar"]
                m.add_update(g.id, FC_C, pasted)
                self.assertTrue(wait(lambda: len(calls) == 3 and m.get(g.id).state == "done"), calls)
                self.assertEqual(calls[2], Path(name, "Updates", "Game.Hotfix.v1.3.1-RUNE"))
            finally:
                m.shutdown()


class FakeManager:
    def __init__(self):
        self.calls = []
        self.games = {"game0001": object()}

    def get(self, gid):
        return self.games.get(gid)

    def check(self, gid):
        self.calls.append(("check", gid))
        return True

    def add_update(self, gid, key, links=None, names=None):
        self.calls.append(("update", gid, key, links, names))
        if key == "busy":
            raise ValueError("it's downloading")
        if key == "nope":
            raise KeyError(key)
        return len(links or [1, 2])


class WebUpdatesTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeManager()
        for name, value in (("MANAGER", self.fake),):
            p = mock.patch.object(W, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(W.Handler, "open_access", True, create=True)
        p.start()
        self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), W.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def post(self, path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}{path}",
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_check(self):
        self.assertEqual(self.post("/api/downloads/game0001/check", {}), (202, {"checking": True}))
        self.assertEqual(self.fake.calls, [("check", "game0001")])
        self.assertEqual(self.post("/api/downloads/unknown1/check", {})[0], 404)

    def test_update(self):
        self.assertEqual(self.post("/api/downloads/game0001/update", {"key": "k"}), (200, {"added": 2}))
        self.assertEqual(self.fake.calls[-1], ("update", "game0001", "k", None, None))
        text = "https://fuckingfast.co/ab1#Up.part1.rar\nhttps://fuckingfast.co/ab2#Up.part2.rar"
        self.assertEqual(self.post("/api/downloads/game0001/update", {"key": FC_A, "text": text}),
                         (200, {"added": 2}))
        _, _, key, links, names = self.fake.calls[-1]
        self.assertEqual(key, FC_A)
        self.assertEqual(len(links), 2)
        self.assertEqual(sorted(names.values()), ["Up.part1.rar", "Up.part2.rar"])
        glued = text.replace("\n", "")            # a one-line prompt() drops the line break
        self.assertEqual(self.post("/api/downloads/game0001/update", {"key": FC_A, "text": glued}),
                         (200, {"added": 2}))
        self.assertEqual(self.fake.calls[-1][3], links)
        self.assertEqual(self.post("/api/downloads/game0001/update", {"key": "busy"})[0], 409)
        self.assertEqual(self.post("/api/downloads/game0001/update", {"key": "nope"})[0], 404)
        self.assertEqual(self.post("/api/downloads/game0001/update",
                                   {"key": "k", "text": PAGE_URL})[0], 400)


if __name__ == "__main__":
    unittest.main()
