"""archive-agent end to end: the real agent, tar and zstd, with the homelab as a local
folder (--dest-host local) and the phone as a fake rclone over another folder,
checking in with a real nodes service. Items become safe and match their source,
a rerun skips them, a corrupted archive never counts as safe, and Pause holds the
stream. Skips without tar or zstd.

    python -m unittest discover nodes/tools/tests
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent / "archive-agent.py"
sys.path.insert(0, str(HERE.parents[2] / "modules" / "nodes"))
from nodesvc import service as S  # noqa: E402
from nodesvc.server import make_handler  # noqa: E402

MB = 1 << 20

FAKE_RCLONE = r"""#!/usr/bin/env bash
cmd=$1; shift
args=(); for a in "$@"; do [ "$a" = -q ] || args+=("$a"); done
case $cmd in
  mkdir) mkdir -p "${args[0]}" ;;
  rcat) cat > "${args[0]}" ;;
  cat) if [ -n "${FAKE_CORRUPT:-}" ]; then
         head -c 200 "${args[0]}"; printf 'X'; tail -c +202 "${args[0]}"
       else cat "${args[0]}"; fi ;;
  moveto) mv -f "${args[0]}" "${args[1]}" ;;
  lsjson) printf '[{"Size": %s}]\n' "$(stat -c %s "${args[0]}")" ;;
  deletefile) rm -f "${args[0]}" ;;
  *) echo "fake rclone: $cmd?" >&2; exit 1 ;;
esac
"""


@unittest.skipUnless(shutil.which("tar") and shutil.which("zstd"), "needs tar and zstd")
class TestArchiveAgent(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="archive-agent-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home, self.dest, self.phone = self.tmp / "home", self.tmp / "homelab", self.tmp / "phone"
        for d in ("projects/app/src", "projects/app/node_modules", "videos", "empty"):
            (self.home / d).mkdir(parents=True)
        self.data = {
            "projects/app/src/main.py": b"print('hi')\n" * 1000,
            "projects/app/key.pem": os.urandom(3000),
            "projects/app/node_modules/big.js": b"x" * 5000,
            "videos/clip.mp4": os.urandom(3 * MB),
            "-dash.txt": b"a name that looks like an option",
            "café.txt": "accents".encode(),
        }
        for rel, b in self.data.items():
            (self.home / rel).write_bytes(b)
        os.symlink("projects/app", self.home / "link")
        rc = self.tmp / "fake-rclone"
        rc.write_text(FAKE_RCLONE)
        rc.chmod(0o755)
        self.prelude = self.tmp / "prelude.sh"
        self.prelude.write_text(f"RC={rc}\nREM={self.phone}\n")
        self.items = self.tmp / "items.json"
        self.items.write_text(json.dumps([
            {"name": "projects", "root": str(self.home), "paths": ["projects", "-dash.txt", "café.txt",
                                                                    "link", "empty"],
             "exclude": ["node_modules/"], "store": "homelab"},
            {"name": "videos", "root": str(self.home), "paths": ["videos", "not-there"], "store": "phone"},
        ]))
        self.app = S.App(state=self.tmp / "state", flake=self.tmp / "flake", nixpkgs="", master="x:1",
                         min_free=0, start_cache=False)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def agent(self, *extra, env=None, limit="0"):
        p = subprocess.Popen([sys.executable, str(AGENT), "--id", "pc", "--title", "Test archive", "--host", "pc",
                              "--nodes-url", self.url, "--every", "0.3", "--limit", limit, "--dest-host", "local",
                              "--dest", str(self.dest), "--phone-prelude", str(self.prelude), "--no-phone-check",
                              "--retry-scale", "0.01", "--give-up", "3", *extra, str(self.items)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env={**os.environ, **(env or {})})
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        return p

    def job(self):
        return self.app.copy_list()[0] if self.app.copy_list() else {}

    def wait(self, what, cond, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}: {self.job()}")

    def members(self, archive: Path) -> dict:
        raw = subprocess.run(["zstd", "-dcq", str(archive)], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(raw)) as t:
            return {m.name: (t.extractfile(m).read() if m.isfile() else m.type) for m in t.getmembers()}, raw

    def test_items_safe_then_skipped(self):
        p = self.agent()
        out, _ = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out)
        m = json.loads((self.dest / "manifest.json").read_text())["items"]
        self.assertEqual(set(m), {"projects", "videos"})
        # projects: on the homelab, matching the source, without node_modules
        got, raw = self.members(self.dest / "projects.tar.zst")
        self.assertEqual(m["projects"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual((self.dest / "projects.sha256").read_text().split()[0], m["projects"]["sha256"])
        for rel in ("projects/app/src/main.py", "projects/app/key.pem", "-dash.txt", "café.txt"):
            self.assertEqual(got[rel], self.data[rel], rel)
        self.assertNotIn("projects/app/node_modules/big.js", got)
        self.assertEqual(got["link"], tarfile.SYMTYPE)
        self.assertEqual(got["empty"], tarfile.DIRTYPE)
        # videos: on the phone, its hash next to the manifest
        got, raw = self.members(self.phone / "videos.tar.zst")
        self.assertEqual(got["videos/clip.mp4"], self.data["videos/clip.mp4"])
        self.assertEqual(m["videos"]["store"], "phone")
        self.assertEqual(m["videos"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertIn("not there, left out: not-there", out)
        self.assertFalse(list(self.dest.glob("*.part")) + list(self.phone.glob("*.part")))
        j = self.job()
        self.assertEqual((j["state"], j["files"], j["filesDone"]), ("done", 2, 2))
        # a rerun sends nothing new; a changed item goes again
        (self.home / "projects/app/src/main.py").write_bytes(b"changed\n")
        p = self.agent()
        out, _ = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("videos: unchanged since", out)
        self.assertIn("projects: sending", out)
        got, _ = self.members(self.dest / "projects.tar.zst")
        self.assertEqual(got["projects/app/src/main.py"], b"changed\n")

    def test_a_corrupted_archive_is_never_safe(self):
        p = self.agent(env={"FAKE_CORRUPT": "1"})
        out, _ = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 1, out)
        m = json.loads((self.dest / "manifest.json").read_text())["items"]
        self.assertEqual(set(m), {"projects"})  # the phone item failed every try
        self.assertFalse((self.phone / "videos.tar.zst").exists())
        self.assertIn("videos: failed 3 times", out)
        j = self.job()
        self.assertEqual(j["state"], "failed")
        self.assertIn("videos", j["error"])

    def test_pause_holds_the_stream(self):
        p = self.agent(limit="1")  # 1 MB/s: the 3 MB video takes a few seconds
        self.wait("sending the video", lambda: "videos" in (self.job().get("file") or "")
                  and self.job().get("done", 0) > 0)
        self.app.copy_control("pc", {"paused": True})
        self.wait("paused", lambda: self.job().get("state") == "paused")
        held = self.job()["done"]
        time.sleep(1.5)
        self.assertEqual(self.job()["done"], held)
        self.app.copy_control("pc", {"paused": False, "limit": 0})
        out, _ = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("paused", out)
        self.assertIn("resumed", out)
        got, _ = self.members(self.phone / "videos.tar.zst")
        self.assertEqual(got["videos/clip.mp4"], self.data["videos/clip.mp4"])


if __name__ == "__main__":
    unittest.main()
