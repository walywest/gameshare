"""Host plugins and the link grabber, against canned pages: no network."""
import unittest
from unittest import mock

from app import hosts as H
from app import pages as P
from app import web as W
from app.resolver import DeadLinkError, ResolveError

PAGE = """<!DOCTYPE html><html><head><title>Some.Game-SteamRIP.com.rar</title></head><body>
<div class="max-w-2xl mx-auto mt-7"> <p class="file-name">Some.Game &amp; DLC-SteamRIP.com.rar</p>
<div class="download-row"> <a class="download-btn gay-button" hx-get="/abcdefghij12/download?t=TOKEN.sig&amp;x=1" rel="noopener">Download File <span class="size">5.0GB</span></a>
<a class="link-button gay-button" hx-get="/abcdefghij12/download?t=TOKEN.sig&amp;alt=true">Alternate</a>
</div></div></body></html>"""


class Resp:
    def __init__(self, status=200, headers=None, text=""):
        self.status_code, self.headers, self.text = status, headers or {}, text

    def close(self):
        pass


class FakeSession:
    """Answers like BuzzHeavier for an uploader who only lets in visitors from its site."""

    def __init__(self, page_status=200, button=None):
        self.calls = []
        self.page_status, self.button = page_status, button

    def get(self, url, headers=None, **kw):
        headers = headers or {}
        self.calls.append((url, dict(headers)))
        if "/download?" in url:
            return self.button or Resp(204, {"hx-redirect": "https://ts.bzzhr.to/d/abcdefghij12?v=SIGNED"})
        if self.page_status != 200:
            return Resp(self.page_status, text="Not Found")
        if headers.get("Referer") != "https://steamrip.com/":
            return Resp(303, {"location": "https://steamrip.com"})
        return Resp(200, text=PAGE)


class HostMatching(unittest.TestCase):
    def test_hosts(self):
        cases = {
            "https://bzzhr.to/ijvxifbx5sgh": "buzzheavier",
            "https://buzzheavier.com/ijvxifbx5sgh/": "buzzheavier",
            "http://www.bzzhr.co/ijvxifbx5sgh?ref=x": "buzzheavier",
            "https://fuckingfast.co/abc123#Game.part001.rar": "fuckingfast",
            "https://bzzhr.to/help": None,                    # a site page, not a file
            "https://bzzhr.to/ijvxifbx5sgh/download?t=1": None,
            "https://gofile.io/d/abc": None,
            "https://datanodes.to/xvlmiva4n5bf/Game_--_fitgirl-repacks.site_--_.part1.rar": "datanodes",
            "https://datanodes.to/xvlmiva4n5bf": "datanodes",
            "https://pixeldrain.com/u/AbCd1234": "pixeldrain",
            "https://pixeldrain.com/api/file/AbCd1234?download": "pixeldrain",
            "https://pixeldrain.com/l/AbCd1234": None,        # an album
        }
        for url, want in cases.items():
            h = H.host_for(url)
            self.assertEqual(h.name if h else None, want, url)


class BuzzHeavier(unittest.TestCase):
    def setUp(self):
        self.bh = H.BuzzHeavier()

    def test_parse(self):
        button, name = self.bh.parse(PAGE)
        self.assertEqual(button, "/abcdefghij12/download?t=TOKEN.sig&x=1")   # not the alt=true one
        self.assertEqual(name, "Some.Game & DLC-SteamRIP.com.rar")

    def test_resolve_comes_from_the_uploaders_site(self):
        s = FakeSession()
        with mock.patch.object(H, "http_session", return_value=s):
            signed, name = self.bh.fast_resolve("https://bzzhr.to/abcdefghij12")
        self.assertEqual(signed, "https://ts.bzzhr.to/d/abcdefghij12?v=SIGNED")
        self.assertEqual(name, "Some.Game & DLC-SteamRIP.com.rar")
        self.assertEqual(s.calls[0][1].get("Referer"), None)                # first try: no referer
        self.assertEqual(s.calls[1][1].get("Referer"), "https://steamrip.com/")  # named by the redirect
        url, hdrs = s.calls[2]
        self.assertEqual(url, "https://bzzhr.to/abcdefghij12/download?t=TOKEN.sig&x=1")
        self.assertEqual(hdrs.get("HX-Request"), "true")

    def test_dead_link(self):
        with mock.patch.object(H, "http_session", return_value=FakeSession(page_status=404)):
            with self.assertRaises(DeadLinkError):
                self.bh.fast_resolve("https://bzzhr.to/abcdefghij12")

    def test_cloudflare_refusal_falls_back(self):
        s = FakeSession(button=Resp(403, {"cf-mitigated": "challenge"}))
        with mock.patch.object(H, "http_session", return_value=s):
            with self.assertRaises(ResolveError) as cm:
                self.bh.fast_resolve("https://bzzhr.to/abcdefghij12")
        self.assertNotIsInstance(cm.exception, DeadLinkError)  # the browser gets a go

    def test_probe(self):
        r = Resp(206, {"content-range": "bytes 0-0/5337461543",
                       "content-disposition": "attachment; filename=\"a.rar\"; filename*=UTF-8''My%20Game.rar"})
        with mock.patch.object(H, "http_session", return_value=mock.Mock(get=mock.Mock(return_value=r))):
            self.assertEqual(H.probe("https://x/y"), (5337461543, "My Game.rar"))
        with mock.patch.object(H, "http_session", return_value=mock.Mock(get=mock.Mock(side_effect=OSError("down")))):
            self.assertEqual(H.probe("https://x/y"), (None, None))


class DataNodes(unittest.TestCase):
    URL = "https://datanodes.to/xvlmiva4n5bf/Game_--_fitgirl-repacks.site_--_.part1.rar"

    def test_needs_the_browser(self):
        with self.assertRaises(ResolveError) as cm:
            H.DataNodes().fast_resolve(self.URL)
        self.assertNotIsInstance(cm.exception, DeadLinkError)   # so the browser gets a go

    def test_filename_from_path(self):
        self.assertEqual(H.DataNodes().filename(self.URL, "Download Game part1"),
                         "Game_--_fitgirl-repacks.site_--_.part1.rar")


class Pixeldrain(unittest.TestCase):
    URL = "https://pixeldrain.com/u/AbCd1234"

    def resolve(self, status=200, **info):
        r = Resp(status)
        r.json = lambda: info
        self.session = mock.Mock(get=mock.Mock(return_value=r))
        with mock.patch.object(H, "http_session", return_value=self.session):
            return H.Pixeldrain().fast_resolve(self.URL)

    def test_resolve(self):
        self.assertEqual(self.resolve(name="Tool.part1.rar", can_download=True, availability=""),
                         ("https://pixeldrain.com/api/file/AbCd1234", "Tool.part1.rar"))
        self.assertEqual(self.session.get.call_args[0][0], "https://pixeldrain.com/api/file/AbCd1234/info")

    def test_dead_link(self):
        with self.assertRaises(DeadLinkError):
            self.resolve(404, value="not_found")

    def test_refusal_is_reported(self):
        with self.assertRaises(ResolveError) as cm:
            self.resolve(name="x.rar", can_download=False, availability="captcha_required",
                         availability_message="Too many downloads")
        self.assertNotIsInstance(cm.exception, DeadLinkError)
        self.assertIn("Too many downloads", str(cm.exception))


FITGIRL_PAGE = """<h1 class="entry-title">Some Game &#8211; v1.2</h1>
<a href="https://fuckingfast.co/ff02#Some_Game_--_fitgirl-repacks.site_--_.part2.rar">p2</a>
<a href="https://fuckingfast.co/ff01#Some_Game_--_fitgirl-repacks.site_--_.part1.rar">p1</a>
<a href="https://datanodes.to/dn0000000001/Some_Game_--_fitgirl-repacks.site_--_.part1.rar">p1</a>
<a href="https://datanodes.to/dn0000000002/Some_Game_--_fitgirl-repacks.site_--_.part2.rar">p2</a>
<a href="https://datanodes.to/dn0000000003/Some_Game_--_fitgirl-repacks.site_--_.part3.rar">only here</a>"""


class Mirrors(unittest.TestCase):
    def test_fitgirl_page(self):
        from app import scraper as S
        page = Resp(200, text=FITGIRL_PAGE)
        with mock.patch("app.resolver.http_session", return_value=mock.Mock(get=mock.Mock(return_value=page))):
            r = S.fast_scrape("https://fitgirl-repacks.site/some-game/")
        self.assertEqual([S.link_name(l) for l in r.links],
                         [f"Some_Game_--_fitgirl-repacks.site_--_.part{i}.rar" for i in (1, 2, 3)])
        self.assertTrue(r.links[0].startswith("https://fuckingfast.co/ff01"))       # FuckingFast first
        self.assertEqual(r.mirrors[r.links[0]], ["https://datanodes.to/dn0000000001/Some_Game_--_fitgirl-repacks.site_--_.part1.rar"])
        self.assertTrue(r.links[2].startswith("https://datanodes.to/"))             # only on DataNodes
        self.assertNotIn(r.links[2], r.mirrors)

    def test_pasted_lists_pair_up(self):
        from app import scraper as S
        ff = "https://fuckingfast.co/ff01#G.part1.rar"
        dn = "https://datanodes.to/dn0000000001/G.part1.rar"
        bz = "https://bzzhr.to/aaaaaaaaaa01"
        self.assertEqual(S.pair_mirrors([dn, bz, ff]), ([ff, bz], {ff: [dn]}))


class LinkCheckFallback(unittest.TestCase):
    def test_dead_fuckingfast_uses_datanodes(self):
        ff = "https://fuckingfast.co/ff01#G.part1.rar"
        dn = "https://datanodes.to/dn0000000001/G.part1.rar"
        job = W.Job(ff)
        item = W.Item(ff, [dn])
        job.items, job._pending, job.phase = [item], 1, "resolving"

        def fast(u):
            if u == ff:
                raise DeadLinkError("file not found on fuckingfast.co")
            raise ResolveError("DataNodes takes the browser")

        with mock.patch.object(W, "fast_resolve", side_effect=fast), \
                mock.patch.object(W, "_browser_resolve", return_value=("https://tunnel/x", "G.part1.rar")), \
                mock.patch.object(W, "probe", return_value=(2097152000, None)):
            W._resolve_item(job, item)
        d = job.as_dict()["items"][0]
        self.assertEqual((d["status"], d["host"], d["url"], d["size"]), ("done", "DataNodes", "https://tunnel/x", 2097152000))
        self.assertEqual(d["mirrors"], ["DataNodes"])


class ParseInput(unittest.TestCase):
    def test_free_text(self):
        text = ("Mirrors (pick one): https://bzzhr.to/ijvxifbx5sgh, https://gofile.io/d/abc and\n"
                "https://bzzhr.to/ijvxifbx5sgh/ (again) https://fuckingfast.co/x1y2z3#G.part01.rar.")
        page, links, ignored = W.parse_input(text)
        self.assertIsNone(page)
        self.assertEqual(links, ["https://bzzhr.to/ijvxifbx5sgh", "https://fuckingfast.co/x1y2z3#G.part01.rar"])
        self.assertEqual(ignored, ["gofile.io"])

    def test_fitgirl_page(self):
        page, links, _ = W.parse_input("https://fitgirl-repacks.site/some-game/  see https://gofile.io/x")
        self.assertEqual((page, links), ("https://fitgirl-repacks.site/some-game/", []))
        with self.assertRaises(W.InputError):
            W.parse_input("https://fitgirl-repacks.site/some-game/ https://bzzhr.to/ijvxifbx5sgh")

    def test_nothing_supported(self):
        with self.assertRaises(W.InputError) as cm:
            W.parse_input("https://gofile.io/d/abc https://mega.nz/file/x")
        self.assertIn("gofile.io", str(cm.exception))
        self.assertIn("BuzzHeavier", str(cm.exception))


class PageGrabber(unittest.TestCase):
    HTML = """<a href="https://pixeldrain.com/u/AbCd1234">one</a> <a href="https://example.org/about">x</a>
      <a href="https://pixeldrain.com/u/AbCd1234">again</a>
      <div data-links='[{"u": "https://bzzhr.to/aaaaaaaaaa01", "n": 1}]'
           data-more="[{&quot;u&quot;: &quot;https://pixeldrain.com/u/EfGh5678&quot;}]"></div>
      <script>var x = {"u":"https:\\/\\/datanodes.to\\/xvlmiva4n5bf\\/Tool.rar"};</script>"""
    LINKS = ["https://pixeldrain.com/u/AbCd1234", "https://bzzhr.to/aaaaaaaaaa01",
             "https://pixeldrain.com/u/EfGh5678", "https://datanodes.to/xvlmiva4n5bf/Tool.rar"]

    def run_job(self, text):
        job = W.Job(text)
        with mock.patch.object(W, "_submit"):
            W.run_job(job)
        return job

    def test_links_in(self):
        self.assertEqual(P.links_in(self.HTML), self.LINKS)

    def test_job_reads_the_page(self):
        with mock.patch.object(P, "fetch", return_value=self.HTML) as f:
            job = self.run_job("https://example.org/tools")
        f.assert_called_once_with("https://example.org/tools")
        self.assertEqual([it.source for it in job.items], self.LINKS)

    def test_through_the_api(self):
        """What Check links and Download now send, over HTTP."""
        import json
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", 0), W.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def post(path):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}",
                                         json.dumps({"text": "https://example.org/tools"}).encode(),
                                         {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.load(e)

        started = threading.Event()
        with mock.patch.object(W.Handler, "open_access", True, create=True), \
                mock.patch.object(P, "fetch", return_value=self.HTML), \
                mock.patch.object(W, "MANAGER", mock.Mock()) as manager, \
                mock.patch.object(W, "_submit", side_effect=lambda *a: started.set()):
            code, d = post("/api/jobs")
            self.assertEqual(code, 201, d)
            self.assertTrue(started.wait(5))
            job = W.JOBS.get(d["id"])
            self.assertEqual([it.source for it in job.items], self.LINKS)
            job.cancel()
            code, d = post("/api/downloads")       # never everything on a page
            self.assertEqual(code, 400)
            self.assertIn("Check links", d["error"])
            manager.add.assert_not_called()

    def test_direct_links_fetch_no_page(self):
        with mock.patch.object(P, "fetch") as f:
            self.run_job("https://example.org/tools https://pixeldrain.com/u/AbCd1234")
        f.assert_not_called()

    def test_empty_page_says_so(self):
        with mock.patch.object(P, "fetch", return_value="<p>nothing</p>"):
            job = self.run_job("https://example.org/tools")
        self.assertEqual(job.phase, "failed")
        self.assertIn("Pixeldrain", job.error)

    def test_private_addresses_are_refused(self):
        for u in ("http://127.0.0.1:8787/", "http://192.168.1.1/", "http://[::1]/", "http://169.254.1.1/",
                  "file:///etc/passwd"):
            with self.assertRaises(P.PageError, msg=u):
                P.fetch(u)
        with self.assertRaises(P.PageError):      # nor through a redirect
            P._Redirects().redirect_request(mock.Mock(), None, 302, "", {}, "http://192.168.1.1/")


class CheckThenQueue(unittest.TestCase):
    """A "download now" of links without names: checked, then queued as a
    package named after them, with each part's name and size known."""

    def test_autostart(self):
        added = {}

        class FakeManager:
            def add(self, page, links, extract, delete, title, names=None, mirrors=None, reverse=False, **kw):
                added.update(page=page, links=links, title=title, names=names, extract=extract, mirrors=mirrors,
                             reverse=reverse)
                return mock.Mock(id="dl1")

        links = ["https://bzzhr.to/aaaaaaaaaa01", "https://bzzhr.to/bbbbbbbbbb02"]
        names = {links[0]: "Some.Game-SteamRIP.com.part1.rar", links[1]: "Some.Game-SteamRIP.com.part2.rar"}
        job = W.Job(" ".join(links))
        job.autostart = {"extract": True, "delete_archives": False, "reverse": True}
        with mock.patch.object(W, "fast_resolve", side_effect=lambda u: ("https://ts/" + u[-4:], names[u])), \
                mock.patch.object(W, "probe", return_value=(123, None)), \
                mock.patch.object(W, "MANAGER", FakeManager()), \
                mock.patch.object(W, "_pool", mock.Mock(submit=lambda fn, *a: fn(*a))):
            W.run_job(job)
        d = job.as_dict()
        self.assertEqual(d["phase"], "done")
        self.assertEqual([it["size"] for it in d["items"]], [123, 123])
        self.assertEqual([it["host"] for it in d["items"]], ["BuzzHeavier", "BuzzHeavier"])
        self.assertEqual(d["title"], "Some.Game-SteamRIP.com")
        self.assertEqual(d["queued"], "dl1")
        self.assertTrue(added["reverse"])
        self.assertEqual(added["links"], links)
        self.assertEqual(added["names"], names)
        self.assertEqual(added["title"], "Some.Game-SteamRIP.com")


class SplitState(unittest.TestCase):
    """A split download's partial reaches full length with holes in it. Without
    its .aria2 control file it must never pass for finished."""

    URL = "https://bzzhr.to/aaaaaaaaaa01"

    def setUp(self):
        import tempfile
        from pathlib import Path
        from app.state import DownloadState
        self.dir = Path(tempfile.mkdtemp())
        self.file = self.dir / "big.rar"
        with open(self.file, "wb") as f:
            f.truncate(64 << 20)      # full length, nothing written: all hole
        if self.file.stat().st_blocks * 512 >= self.file.stat().st_size:
            self.skipTest("this filesystem has no sparse files")
        self.st = DownloadState(self.dir)
        self.st.record_resolved(self.URL, "big.rar")
        self.st.record_progress(self.URL, "big.rar", 64 << 20, 1 << 20)

    def test_holes_are_not_finished(self):
        self.assertIsNone(self.st.adopt_if_finished(self.URL, split=True))
        self.assertFalse(self.st.is_complete(self.URL))
        self.assertEqual(self.st.clear_ghost_file(self.URL, split=True), "big.rar")
        self.assertFalse(self.file.exists())

    def test_control_file_keeps_it(self):
        (self.dir / "big.rar.aria2").write_bytes(b"x")
        self.assertIsNone(self.st.clear_ghost_file(self.URL, split=True))
        self.assertTrue(self.file.exists())   # aria2 resumes it from the segment map

    def test_written_file_is_adopted(self):
        self.file.write_bytes(b"\1" * (64 << 20))
        self.assertEqual(self.st.adopt_if_finished(self.URL, split=True), 64 << 20)
        self.assertTrue(self.st.is_complete(self.URL))


class ManagerNames(unittest.TestCase):
    def test_add_with_names(self):
        import tempfile
        from app import manager as M
        links = ["https://bzzhr.to/aaaaaaaaaa01", "https://bzzhr.to/bbbbbbbbbb02"]
        with tempfile.TemporaryDirectory() as d:
            m = M.Manager(d)
            g = m.add(None, links, names={links[0]: "Some.Game.part1.rar", links[1]: "Some/Game.part2.rar"})
            self.assertEqual([p.filename for p in g.parts], ["Some.Game.part1.rar", "Some_Game.part2.rar"])
            self.assertEqual(g.title, "Some")   # the names' common prefix, as for FitGirl parts
            g2 = m.add(None, links[:1], title="Picked name", names={links[0]: "x.rar"})
            self.assertEqual(g2.title, "Picked name")


if __name__ == "__main__":
    unittest.main()
