"""HTTP API of the NixOS unit (stdlib only). Bound to 127.0.0.1; the homelab
server proxies it at /svc/nixos/.

The homelab has no login, so this unit gates itself: everything but the
status and the generation list needs a session, which only the root password
opens (POST /api/unlock). The session holds the password in this process's
memory, for root commands, until it's locked or sits idle for IDLE_S. Wrong
passwords are slowed down and then locked out for a while.

The password never reaches a log, a file, or a command line.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import root as R
from . import system as S

IDLE_S = 30 * 60
MAX_SESSION_S = 12 * 3600
MAX_FAILS, FAIL_WINDOW_S, LOCKOUT_S = 5, 600, 600
MAX_BODY = 4 << 20


class Session:
    def __init__(self, method: str, password: str) -> None:
        self.method, self.password = method, password
        self.created = self.used = time.time()

    def run(self, command: str, timeout: float = 120.0) -> tuple[int, str]:
        self.used = time.time()
        return R.run(self.method, self.password, command, timeout)


class Sessions:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.by_token: dict[str, Session] = {}
        self.fails: list[float] = []
        self.locked_until = 0.0

    def get(self, token: str | None) -> Session | None:
        if not token:
            return None
        with self.lock:
            s = self.by_token.get(token)
            now = time.time()
            if s and (now - s.used > IDLE_S or now - s.created > MAX_SESSION_S):
                del self.by_token[token]
                s = None
            if s:
                s.used = now
            return s

    def unlock(self, password: str) -> tuple[str, Session]:
        with self.lock:
            now = time.time()
            if now < self.locked_until:
                raise PermissionError(f"too many wrong passwords; try again in {int(self.locked_until - now)}s")
        try:
            method = R.verify(password)
        except R.AuthError:
            with self.lock:
                now = time.time()
                self.fails = [t for t in self.fails if now - t < FAIL_WINDOW_S] + [now]
                if len(self.fails) >= MAX_FAILS:
                    self.locked_until, self.fails = now + LOCKOUT_S, []
            time.sleep(2)
            raise
        token = secrets.token_urlsafe(24)
        s = Session(method, password)
        with self.lock:
            self.fails = []
            self.by_token[token] = s
        return token, s

    def lock_token(self, token: str | None) -> None:
        with self.lock:
            self.by_token.pop(token or "", None)


SESSIONS = Sessions()


def audit(client: str, action: str, detail: str = "") -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {client}  {action}  {detail}".rstrip()
    print("nixos: " + line, flush=True)
    try:
        S.STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(S.STATE / "audit.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "homelab-nixos"

    def log_message(self, fmt, *args):  # the audit log says what matters
        pass

    # ── plumbing ──
    def _send(self, status: int, data) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, status: int, msg: str) -> None:
        self._send(status, {"error": msg})

    def _body(self) -> dict | None:
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._err(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "JSON only")
            return None
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request too large")
            return None
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self._err(HTTPStatus.BAD_REQUEST, "invalid JSON")
            return None
        return data

    def _session(self) -> Session | None:
        s = SESSIONS.get(self.headers.get("X-Nixos-Token"))
        if s is None:
            self._err(HTTPStatus.UNAUTHORIZED, "locked: unlock with the root password first")
        return s

    @property
    def client(self) -> str:
        return self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()

    def _do(self, fn, *args, status=HTTPStatus.OK, **kw) -> None:
        try:
            self._send(status, fn(*args, **kw))
        except S.ValidationError as e:
            self._send(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "it doesn't parse", "detail": str(e)})
        except S.ActionError as e:
            self._err(HTTPStatus.CONFLICT, str(e))
        except R.AuthError as e:
            self._err(HTTPStatus.UNAUTHORIZED, f"root refused the password: {e}")
        except R.RootError as e:
            self._err(HTTPStatus.BAD_GATEWAY, str(e))

    # ── routes ──
    def do_GET(self):
        url = urlsplit(self.path)
        path, qs = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
        if path == "/api/status":
            facts = S.facts()
            facts["unlocked"] = SESSIONS.get(self.headers.get("X-Nixos-Token")) is not None
            return self._send(HTTPStatus.OK, facts)
        if path == "/api/generations":
            return self._send(HTTPStatus.OK, {"generations": S.generations()})
        s = self._session()
        if s is None:
            return
        if path == "/api/files":
            return self._do(lambda: {"dir": str(S.CONFIG), "files": S.list_files(s)})
        if path == "/api/file":
            return self._do(S.read_file, qs.get("path", ""), s)
        if path == "/api/backups":
            return self._do(lambda: {"backups": S.backups(qs.get("path", ""))})
        if path == "/api/backup":
            return self._do(lambda: {"content": S.read_backup(qs.get("path", ""), qs.get("name", ""))})
        if path == "/api/jobs":
            return self._do(lambda: {"jobs": S.JOBS.list()})
        if path.startswith("/api/jobs/"):
            return self._do(S.JOBS.view, path.rsplit("/", 1)[1], int(qs.get("offset", "0") or 0))
        self._err(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self):
        path = urlsplit(self.path).path
        data = self._body()
        if data is None:
            return
        if path == "/api/unlock":
            try:
                token, s = SESSIONS.unlock(str(data.get("password", "")))
            except PermissionError as e:
                audit(self.client, "unlock refused", "locked out")
                return self._err(HTTPStatus.TOO_MANY_REQUESTS, str(e))
            except R.AuthError:
                audit(self.client, "unlock failed")
                return self._err(HTTPStatus.FORBIDDEN, "that password doesn't get root")
            except R.RootError as e:
                return self._err(HTTPStatus.BAD_GATEWAY, str(e))
            audit(self.client, "unlocked", f"via {s.method}")
            return self._send(HTTPStatus.OK, {"token": token, "method": s.method, "idle_s": IDLE_S})
        if path == "/api/lock":
            SESSIONS.lock_token(self.headers.get("X-Nixos-Token"))
            return self._send(HTTPStatus.OK, {"locked": True})
        s = self._session()
        if s is None:
            return
        rel = str(data.get("path", ""))
        action = {
            "/api/file": lambda: S.write_file(rel, str(data.get("content", "")), s, bool(data.get("force"))),
            "/api/file/delete": lambda: S.delete_file(rel, s),
            "/api/diff": lambda: {"diff": S.diff(rel, S.read_file(rel, s)["content"]
                                                 if (S.safe_path(rel)).exists() else "", str(data.get("content", "")))},
            "/api/restore": lambda: S.write_file(rel, S.read_backup(rel, str(data.get("name", ""))), s,
                                                 bool(data.get("force"))),
            "/api/rebuild": lambda: S.rebuild(s, str(data.get("action", "")), bool(data.get("upgrade"))),
            "/api/update": lambda: S.update(s),
            "/api/generations/switch": lambda: S.switch_generation(s, int(data.get("number", -1))),
            "/api/rollback": lambda: S.rollback(s),
            "/api/generations/delete": lambda: S.delete_generations(
                s, data.get("numbers") or None, data.get("older_than_days") or None),
            "/api/gc": lambda: S.gc(s, data.get("older_than_days") or None, bool(data.get("all"))),
            "/api/optimise": lambda: S.optimise(s),
            "/api/run": lambda: S.console(s, str(data.get("command", ""))),
            "/api/usb/write": lambda: S.usb_write(s, str(data.get("device", "")), str(data.get("image", ""))),
        }.get(path)
        if action is None and path.startswith("/api/jobs/"):
            jid, _, verb = path[len("/api/jobs/"):].partition("/")
            action = {"confirm": lambda: S.JOBS.confirm(jid),
                      "cancel": lambda: S.JOBS.cancel(jid, s)}.get(verb)
        if action is None:
            return self._err(HTTPStatus.NOT_FOUND, "not found")
        detail = {k: v for k, v in data.items() if k not in ("content", "password")}
        audit(self.client, path.removeprefix("/api/"), json.dumps(detail)[:300] if detail else "")
        try:
            self._do(action)
        except (ValueError, TypeError) as e:
            self._err(HTTPStatus.BAD_REQUEST, f"bad request: {e}")


def serve(host: str, port: int) -> None:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    print(f"nixos: serving on {host}:{port}; config {S.CONFIG}; NixOS: {S.is_nixos()}", flush=True)
    httpd.serve_forever()
