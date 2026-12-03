"""The follower's side of downloads on followers: nodes/mission/watch.sh, run as
mission.nix runs it (bash, errexit, nounset, pipefail), against the real nodes
service, a fake FitFast and a fake systemctl. Needs bash, curl and jq on PATH
(skipped without jq).

    cd modules/nodes && python -m unittest tests.test_mission_watch
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.test_nodes import Base  # noqa: E402  (sets up the fakes for the service)

from nodesvc.server import make_handler  # noqa: E402

WATCH = Path(__file__).resolve().parents[3] / "nodes" / "mission" / "watch.sh"

SYSTEMCTL = r'''#!/usr/bin/env bash
# Fake systemctl: the mission service is "active" while $FAKE_SVC exists.
echo "$*" >> "$FAKE_SVC.log"
[ "$1" = -q ] && shift
case $1 in
  is-active) [ -e "$FAKE_SVC" ] ;;
  start) touch "$FAKE_SVC" ;;
  stop) rm -f "$FAKE_SVC" ;;
  *) exit 1 ;;
esac
'''


class FakeFitFast:
    """Just what watch.sh uses of FitFast's API."""

    def __init__(self):
        self.games: list[dict] = []
        self.n = 0
        ff = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, data):
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                if self.path == "/api/status":
                    return self._json(200, {"version": "x"})
                if self.path == "/api/downloads":
                    return self._json(200, {"games": ff.games, "speed": 0})
                self._json(404, {"error": "not found"})

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.headers.get("Content-Type") != "application/json":
                    return self._json(415, {"error": "JSON only"})
                if self.path == "/api/downloads":
                    ff.n += 1
                    g = {"id": f"game{ff.n:04d}xx", "title": body["text"].splitlines()[0], "state": "queued",
                         "completed": 0, "total": 10, "speed": 0, "parts": [{}, {}], "counts": {},
                         "folder": "", "message": "", "error": None, "extract": body.get("extract")}
                    ff.games.append(g)
                    return self._json(201, {"id": g["id"]})
                m = re.match(r"^/api/downloads/([\w-]+)/(pause|resume|retry)$", self.path)
                g = next((g for g in ff.games if m and g["id"] == m.group(1)), None)
                if g is None:
                    return self._json(404, {"error": "no such download"})
                g["state"] = {"pause": "paused", "resume": "queued", "retry": "queued"}[m.group(2)]
                self._json(200, {"ok": True})

            def do_DELETE(self):  # noqa: N802
                before = len(ff.games)
                ff.games = [g for g in ff.games if self.path != f"/api/downloads/{g['id']}"]
                self._json(200 if len(ff.games) < before else 404, {"removed": True})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/api"


def master_handler(app):
    """The homelab as a follower sees it: /api/version, and the nodes service at /svc/nodes/."""
    base = make_handler(app)

    class H(base):
        def do_GET(self):  # noqa: N802
            if self.path == "/api/version":
                return self._json(200, {"commit": "abc1234"})
            self.path = self.path.removeprefix("/svc/nodes")
            super().do_GET()

        def do_POST(self):  # noqa: N802
            self.path = self.path.removeprefix("/svc/nodes")
            super().do_POST()

    return H


@unittest.skipUnless(shutil.which("jq") and shutil.which("curl"), "needs jq and curl on PATH")
class TestMissionWatch(Base):
    MAC = "52:54:00:00:00:21"

    def setUp(self):
        super().setUp()
        self.app.hello({"stage": "follower", "mac": self.MAC, "name": "node1", "ip": "192.168.1.6",
                        "system": "/nix/store/x", "data": {"size": 1, "free": 1}})
        self.master = ThreadingHTTPServer(("127.0.0.1", 0), master_handler(self.app))
        threading.Thread(target=self.master.serve_forever, daemon=True).start()
        self.addCleanup(self.master.shutdown)
        self.ff = FakeFitFast()
        self.addCleanup(self.ff.httpd.shutdown)
        t = self.tmp
        (t / "fakebin").mkdir()
        for name, text in (("systemctl", SYSTEMCTL), ("nmcli", "#!/bin/sh\n"), ("logger", "#!/bin/sh\n")):
            (t / "fakebin" / name).write_text(text)
            (t / "fakebin" / name).chmod(0o755)
        (t / "dir" / "current").mkdir(parents=True)
        (t / "dir" / "current" / "env").write_text("")
        (t / "dir" / "current" / "commit").write_text("abc1234\n")
        (t / "mstate").mkdir()
        self.svc = t / "svc-active"
        self.master_addr = f"127.0.0.1:{self.master.server_address[1]}"

    def watch(self, master=None):
        env = {**os.environ, "PATH": f"{self.tmp / 'fakebin'}:{os.environ['PATH']}",
               "MASTER": master or self.master_addr, "NAME": "node1", "HOME_SSID": "FBI Van",
               "DIR": str(self.tmp / "dir"), "STATE": str(self.tmp / "mstate"),
               "MISSION_API": self.ff.url, "FAKE_SVC": str(self.svc)}
        r = subprocess.run(["bash", "-c", 'set -o errexit -o nounset -o pipefail; . "$0"', str(WATCH)],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def state(self, name):
        return json.loads((self.tmp / "mstate" / name).read_text())

    def node(self):
        return self.app.node_list()[0]

    def test_at_home_with_nothing_to_do(self):
        self.watch()
        self.assertFalse(self.svc.exists())
        m = self.node()["mission"]
        self.assertEqual((m["commit"], m["running"], m["downloads"]), ("abc1234", False, []))

    def test_a_download_from_the_page(self):
        self.watch()  # reports the bundle, so the page can send downloads
        d = self.app.node_download("node1", {"text": "Some Game\nhttps://x/a.part1.rar", "extract": False})
        out = self.watch()
        self.assertTrue(self.svc.exists(), "it starts the homelab here for the work")
        self.assertIn("took a download from the homelab: Some Game", out)
        self.assertEqual([(g["title"], g["extract"]) for g in self.ff.games], [("Some Game", False)])
        self.assertEqual(self.state("taken.json"), [d["id"]])
        self.assertEqual(len(self.node()["inbox"]), 1)  # until the next check-in says so
        self.watch()
        n = self.node()
        self.assertEqual(n["inbox"], [])
        self.assertEqual(self.state("taken.json"), [])
        self.assertEqual([(g["title"], g["state"], g["parts"]) for g in n["mission"]["downloads"]],
                         [("Some Game", "queued", 2)])
        self.assertTrue(n["mission"]["running"])
        self.assertTrue(self.svc.exists(), "unfinished: it keeps running")
        gid = self.ff.games[0]["id"]

        # actions from the page, one of them on a download it doesn't have
        self.app.node_action("node1", {"game": gid, "act": "pause"})
        self.app.node_action("node1", {"game": "nosuchgame", "act": "retry"})
        self.watch()
        self.assertEqual(self.ff.games[0]["state"], "paused")
        self.watch()
        self.assertEqual(self.node()["inbox"], [])
        self.assertIn("couldn't retry nosuchgame: no such download", "\n".join(self.node()["log"]))
        self.assertTrue(self.svc.exists(), "paused counts as unfinished")

        self.app.node_action("node1", {"game": gid, "act": "remove"})
        self.watch()
        self.assertEqual(self.ff.games, [])
        self.watch()
        self.assertTrue(self.svc.exists(), "a link check started lately may still queue something")
        (self.tmp / "mstate" / "took").write_text(str(int(time.time()) - 301))
        out = self.watch()
        self.assertIn("docked: nothing left to download here, stopped", out)
        self.assertFalse(self.svc.exists())

    def test_unfinished_downloads_restart_it_unless_paused(self):
        self.svc.touch()
        self.ff.games.append({"id": "game0001xx", "title": "G", "state": "downloading", "parts": []})
        self.watch()  # sees the queue
        self.svc.unlink()  # say, a reboot
        (self.tmp / "mstate" / "paused").touch()
        self.watch()
        self.assertFalse(self.svc.exists(), "paused by `mission stop`")
        (self.tmp / "mstate" / "paused").unlink()
        self.assertIn("unfinished downloads here: started", self.watch())
        self.assertTrue(self.svc.exists())

    def test_away(self):
        gone = "127.0.0.1:9"  # nothing listens there
        self.watch(gone)
        self.assertFalse(self.svc.exists(), "one missed check isn't leaving")
        self.assertNotEqual((self.tmp / "mstate" / "where").read_text().strip() if
                            (self.tmp / "mstate" / "where").exists() else "", "away")
        self.assertIn("undocked: no master for 2 checks", self.watch(gone))
        self.assertTrue(self.svc.exists())
        self.assertEqual((self.tmp / "mstate" / "where").read_text().strip(), "away")
        # back home with a download still going: it keeps running and reports it
        self.ff.games.append({"id": "game0001xx", "title": "G", "state": "downloading", "parts": [{}]})
        self.watch()
        self.assertTrue(self.svc.exists())
        self.assertEqual(self.node()["mission"]["downloads"][0]["state"], "downloading")

    def test_away_with_unfinished_downloads_starts_at_once(self):
        self.svc.touch()
        self.ff.games.append({"id": "game0001xx", "title": "G", "state": "queued", "parts": []})
        self.watch()
        self.svc.unlink()
        self.assertIn("undocked with unfinished downloads", self.watch("127.0.0.1:9"))


if __name__ == "__main__":
    unittest.main()
