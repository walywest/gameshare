"""HTTP API of the nodes service (stdlib only). Bound to 127.0.0.1; the homelab
server proxies it at /svc/nodes/.

  GET  /api/status                  image, sticks in this box, machines, cache
  GET  /api/image/log               the image build's log
  GET  /api/image/iso               the stick's .iso, to write on another computer
  POST /api/image/build             build (or rebuild) the stick's image
  POST /api/wifi                    {ssid, psk}: the Wi-Fi the stick joins without a cable ({} for none)
  POST /api/hello                   from a stick (stage "stick") or a follower
  POST /api/progress                from a stick, during its install
  POST /api/nodes/<name>/cancel     stop an install before it erases anything
  POST /api/nodes/<name>/retry      after a cancel or a failure
  POST /api/nodes/<name>/downloads  {text, extract, delete_archives}: links for the follower's own FitFast
  POST /api/nodes/<name>/actions    {game, act}: pause, resume, retry or remove one of its downloads
  DELETE /api/nodes/<name>/inbox/<id>  take back what it hasn't picked up yet
  POST /api/nodes/<name>/mission    from the follower: its downloads and what it took; answers its inbox
  DELETE /api/nodes/<name>          forget a machine
  POST /api/copies/<id>/report      from a copy's agent (nodes/tools/copy-agent.py): its progress; answers what the page wants
  POST /api/copies/<id>/control     {paused, limit}: from the page; the agent picks it up within seconds
  DELETE /api/copies/<id>           forget a copy that's over, or whose agent is gone
  POST /api/phone/hello             from a phone (phone/): its facts; the first reply carries its token
  POST /api/phones/<name>/repair    let the phone's next hello get a new token
  DELETE /api/phones/<name>         forget a phone (nothing on it is touched)
  GET  /api/phones/<name>/ls/<path>    a folder on the phone: {path, entries: [{name, dir, size, mtime}]}
  GET  /api/phones/<name>/file/<path>  one file from the phone (Range passes through)
  GET  /api/phones/<name>/zip/<path>   a folder from the phone as a stored zip, streamed
  GET  /cache/...                   the package cache, for what followers are made of

Writing a stick isn't here: it needs root, so the NixOS unit does it
(POST /svc/nixos/api/usb/write), with the ISO path from /api/status.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

from . import phonefs
from .service import App, NoCopy, Refused

log = logging.getLogger("nodes")
MAX_BODY = 1 << 20
COPY = re.compile(r"^/api/copies/([a-z0-9][a-z0-9_-]{0,39})(/report|/control)?$")
PHONE = re.compile(r"^/api/phones/(phone[0-9]{1,3})(/repair)?$")
PHONE_FS = re.compile(r"^/api/phones/(phone[0-9]{1,3})/(ls|file|zip)(/.*)?$")
NODE = re.compile(r"^/api/nodes/(node[0-9]{1,3})(/cancel|/retry|/downloads|/actions|/mission|/inbox/[0-9a-f]{8})?$")


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "homelab-nodes"

        def log_message(self, fmt, *args):  # noqa: N802 (quiet: the stick polls every 5 s)
            pass

        def _json(self, code: int, data) -> None:
            body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("body too large")
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def _run(self, fn) -> None:
            try:
                self._json(200, fn())
            except Refused as e:
                self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            except NoCopy as e:
                self._json(HTTPStatus.NOT_FOUND, {"error": f"no copy {e}"})
            except KeyError as e:
                self._json(HTTPStatus.NOT_FOUND, {"error": f"no machine {e}"})
            except ValueError as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:
                log.exception("request %s", self.path)
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            if u.path.startswith("/cache/"):
                return self._cache(u.path[len("/cache"):], u.query)
            if u.path == "/api/status":
                return self._run(app.status)
            if u.path == "/api/image/log":
                return self._run(lambda: {"lines": list(app.image_log), **app.image_info()})
            if u.path == "/api/image/iso":
                return self._iso()
            pf = PHONE_FS.match(u.path)
            if pf:
                return self._phone_fs(pf.group(1), pf.group(2), pf.group(3) or "/")
            self._json(404, {"error": "not found"})

        def _phone_fs(self, name: str, what: str, raw: str) -> None:
            """A phone's files, read-only (phonefs). Errors before any byte is sent come back as JSON."""
            try:
                segs = phonefs.segments(raw)
                base, token = app.phone_target(name)
                if what == "ls":
                    return self._json(200, {"path": "/" + "/".join(segs), "entries": phonefs.ls(base, token, segs)})
                if not segs:
                    raise ValueError("pick a file or a folder")
                if what == "zip":
                    phonefs.ls(base, token, segs)  # a missing folder is a 404 here, not a broken zip
                    return self._phone_zip(base, token, segs)
                r = phonefs.open_file(base, token, segs, self.headers.get("Range"))
            except phonefs.PhoneError as e:
                return self._json(e.code, {"error": str(e)})
            except Refused as e:
                return self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            except KeyError as e:
                return self._json(HTTPStatus.NOT_FOUND, {"error": f"no phone {e}"})
            except ValueError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            with r:
                self.send_response(r.status)
                for h in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
                    if r.getheader(h):
                        self.send_header(h, r.getheader(h))
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", self._attachment(segs[-1]))
                self.end_headers()
                try:
                    shutil.copyfileobj(r, self.wfile, 1 << 20)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _phone_zip(self, base: str, token: str, segs: list[str]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", self._attachment(segs[-1] + ".zip"))
            self.send_header("Connection", "close")  # no length known up front: the end of the zip ends the reply
            self.end_headers()
            try:
                phonefs.write_zip(base, token, segs, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:  # the reply has started: all that's left is to cut it short (the zip won't open)
                log.exception("zip of %s", "/".join(segs))
            self.close_connection = True

        @staticmethod
        def _attachment(name: str) -> str:
            ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name)
            return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"

        def do_HEAD(self):  # noqa: N802
            u = urlsplit(self.path)
            if u.path.startswith("/cache/"):
                return self._cache(u.path[len("/cache"):], u.query, head=True)
            if u.path == "/api/image/iso":
                return self._iso(head=True)
            self.send_response(404)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/api/hello":
                return self._run(lambda: app.hello(self._body()))
            if path == "/api/progress":
                return self._run(lambda: app.progress(self._body()))
            if path == "/api/phone/hello":
                return self._run(lambda: app.phone_hello(self._body(), self.headers.get("Authorization") or ""))
            ph = PHONE.match(path)
            if ph and ph.group(2) == "/repair":
                return self._run(lambda: app.phone_repair(ph.group(1)))
            if path == "/api/image/build":
                return self._run(lambda: (app.build_image(), {"ok": True})[1])
            if path == "/api/wifi":
                return self._run(lambda: app.set_wifi(self._body()))
            c = COPY.match(path)
            if c and c.group(2) == "/report":
                return self._run(lambda: app.copy_report(c.group(1), self._body()))
            if c and c.group(2) == "/control":
                return self._run(lambda: app.copy_control(c.group(1), self._body()))
            m = NODE.match(path)
            if m and m.group(2) == "/cancel":
                return self._run(lambda: (app.cancel(m.group(1)), {"ok": True})[1])
            if m and m.group(2) == "/retry":
                return self._run(lambda: (app.retry(m.group(1)), {"ok": True})[1])
            if m and m.group(2) == "/downloads":
                return self._run(lambda: app.node_download(m.group(1), self._body()))
            if m and m.group(2) == "/actions":
                return self._run(lambda: app.node_action(m.group(1), self._body()))
            if m and m.group(2) == "/mission":
                return self._run(lambda: app.mission_report(m.group(1), self._body()))
            self._json(404, {"error": "not found"})

        def do_DELETE(self):  # noqa: N802
            ph = PHONE.match(urlsplit(self.path).path)
            if ph and not ph.group(2):
                return self._run(lambda: (app.phone_forget(ph.group(1)), {"ok": True})[1])
            c = COPY.match(urlsplit(self.path).path)
            if c and not c.group(2):
                return self._run(lambda: (app.copy_forget(c.group(1)), {"ok": True})[1])
            m = NODE.match(urlsplit(self.path).path)
            if m and not m.group(2):
                return self._run(lambda: (app.forget(m.group(1)), {"ok": True})[1])
            if m and (m.group(2) or "").startswith("/inbox/"):
                return self._run(lambda: (app.inbox_drop(m.group(1), m.group(2)[len("/inbox/"):]), {"ok": True})[1])
            self._json(404, {"error": "not found"})

        def _iso(self, head: bool = False) -> None:
            try:
                path = app.image_file()
            except KeyError:
                return self._json(404, {"error": "no image yet: build it first"})
            name = "homelab-follower-" + os.path.basename(path)
            with open(path, "rb") as f:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.end_headers()
                if not head:
                    try:
                        shutil.copyfileobj(f, self.wfile, 1 << 20)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

        def _cache(self, path: str, query: str, head: bool = False) -> None:
            if not app.cache.allowed_request(path, query):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                r = app.cache.forward("HEAD" if head else "GET", path, query)
            except OSError as e:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"cache: {e}"})
            self.send_response(r.status)
            for h in ("Content-Type", "Content-Length"):
                if r.getheader(h):
                    self.send_header(h, r.getheader(h))
            self.end_headers()
            if not head:
                try:
                    shutil.copyfileobj(r, self.wfile, 1 << 20)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            r.close()

    return Handler


def serve(host: str, port: int, app: App | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    app = app or App()
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    httpd.daemon_threads = True
    log.info("nodes: listening on %s:%d, state in %s, followers find the homelab at %s",
             host, port, app.state, app.master())
    try:
        httpd.serve_forever()
    finally:
        app.cache.stop()
