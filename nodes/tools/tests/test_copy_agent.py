"""copy-agent end to end: the real agent and the real rsync (local folders), checking
in with a real nodes service. Pause, a new speed limit, stopping and carrying on,
the homelab out of reach, and the MD5 check. Skips without rsync or md5sum.

    python -m unittest discover nodes/tools/tests
"""
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent / "copy-agent.py"
sys.path.insert(0, str(HERE.parents[2] / "modules" / "nodes"))
from nodesvc import service as S  # noqa: E402
from nodesvc.server import make_handler  # noqa: E402

MB = 1 << 20


@unittest.skipUnless(shutil.which("rsync") and shutil.which("md5sum"), "needs rsync and md5sum")
class TestCopyAgent(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="copy-agent-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src, self.dest = self.tmp / "src", self.tmp / "dest"
        (self.src / "game" / "sub").mkdir(parents=True)
        (self.src / "skip").mkdir()
        self.dest.mkdir()
        self.data = {}
        for i, rel in enumerate(["a.bin", "game/b.bin", "game/sub/c.bin", "game/d.bin"]):
            self.data[rel] = os.urandom(2 * MB + i)
            (self.src / rel).write_bytes(self.data[rel])
        (self.src / "skip" / "x.bin").write_bytes(b"not copied")
        self.md5 = self.tmp / "list.md5"
        self.md5.write_text("".join(f"{hashlib.md5(b).hexdigest()}  {r}\n" for r, b in sorted(self.data.items())))
        self.app = S.App(state=self.tmp / "state", flake=self.tmp / "flake", nixpkgs="", master="x:1",
                         min_free=0, start_cache=False)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def agent(self, *extra, url=None, limit="1"):
        p = subprocess.Popen([sys.executable, str(AGENT), "--id", "t1", "--title", "Test copy", "--host", "pc",
                              "--nodes-url", url or self.url, "--every", "0.3", "--limit", limit,
                              "--exclude", "/skip/", "--give-up", "3", *extra, str(self.src), str(self.dest)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        return p

    def copy(self):
        return self.app.copy_list()[0] if self.app.copy_list() else {}

    def wait(self, what, cond, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}: {self.copy()}")

    def sizes(self):
        return {r: (self.dest / r).stat().st_size if (self.dest / r).exists() else 0 for r in self.data}

    def test_pause_limit_and_verify(self):
        p = self.agent("--verify", str(self.md5))
        self.wait("copying", lambda: self.copy().get("state") == "copying" and self.copy().get("done", 0) > 0)
        c = self.copy()
        self.assertEqual((c["files"], c["total"], c["host"]), (4, sum(map(len, self.data.values())), "pc"))
        self.assertEqual(c["want"], {"paused": False, "limit": 1.0})
        # pause: rsync stops and nothing moves
        self.app.copy_control("t1", {"paused": True})
        self.wait("paused", lambda: self.copy().get("state") == "paused")
        before = self.sizes()
        time.sleep(1.5)
        self.assertEqual(self.sizes(), before)
        self.assertLess(sum(before.values()), self.copy()["total"])
        # resume with a new limit, then change it while copying
        self.app.copy_control("t1", {"paused": False, "limit": 2})
        self.wait("copying at 2 MB/s", lambda: self.copy().get("applied", {}).get("limit") == 2.0)
        self.app.copy_control("t1", {"limit": 0})
        self.wait("done", lambda: self.copy().get("state") == "done", timeout=60)
        out = p.communicate(timeout=30)[0]
        self.assertEqual(p.returncode, 0, out)
        for rel, b in self.data.items():
            self.assertEqual((self.dest / rel).read_bytes(), b, rel)
        self.assertFalse((self.dest / "skip").exists())
        c = self.copy()
        self.assertEqual((c["done"], c["filesDone"]), (c["total"], 4))
        self.assertTrue(c["finished"])
        log = "\n".join(c["log"])
        for line in ("paused", "speed limit 2 MB/s -> no limit", "verified: all 4 files match"):
            self.assertIn(line, log)

    def test_stop_and_carry_on(self):
        p = self.agent()
        self.wait("some copied", lambda: self.copy().get("done", 0) > MB)
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)
        self.assertEqual(p.returncode, 3)
        self.assertEqual(self.copy()["state"], "stopped")
        part = sum(self.sizes().values())
        self.assertLess(part, self.copy()["total"])
        p = self.agent(limit="0")
        self.wait("done", lambda: self.copy().get("state") == "done")
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0)
        for rel, b in self.data.items():
            self.assertEqual((self.dest / rel).read_bytes(), b, rel)

    def test_homelab_out_of_reach(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        p = self.agent(url="http://127.0.0.1:9", limit="0")
        out = p.communicate(timeout=60)[0]
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("can't reach the homelab", out)
        self.assertIn("copied: 4 files", out)

    def test_a_file_that_differs(self):
        (self.dest / "game").mkdir()
        bad = bytearray(self.data["game/b.bin"])
        bad[10] ^= 0xFF  # same length, so rsync leaves it: only the MD5 check can tell
        (self.dest / "game" / "b.bin").write_bytes(bad)
        os.utime(self.dest / "game" / "b.bin", (os.stat(self.src / "game/b.bin").st_mtime,) * 2)
        p = self.agent("--verify", str(self.md5), limit="0")
        self.wait("failed", lambda: self.copy().get("state") == "failed")
        p.communicate(timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertIn("1 file(s) differ on the destination: game/b.bin", self.copy()["error"])

    def test_one_agent_per_copy(self):
        p = self.agent()
        self.wait("copying", lambda: self.copy().get("state") == "copying")
        q = self.agent()
        out = q.communicate(timeout=30)[0]
        self.assertEqual(q.returncode, 2)
        self.assertIn("already running", out)
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)


if __name__ == "__main__":
    unittest.main()
