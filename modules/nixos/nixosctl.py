#!/usr/bin/env python3
"""Drive the homelab's NixOS unit from a terminal. Stdlib only.
In the devenv shell it's the `nixosctl` command.

  nixosctl unlock                       # asks for the root password, keeps a session token
  nixosctl status
  nixosctl cat configuration.nix > configuration.nix
  nixosctl put configuration.nix ./configuration.nix
  nixosctl rebuild dry-build --follow
  nixosctl rebuild switch --follow      # then: nixosctl confirm
  nixosctl gens | rollback | gc --older-than 14 | run journalctl -n 50

`unlock` asks for the password without echoing it and sends it once, to
unlock a session. Only the session token is kept, in
~/.cache/myhomelab/nixos-token (30 min idle, 12 h at most). A password file,
~/.config/myhomelab/root-password, is read if it exists; the owner chose not
to keep one. Server: $MYHOMELAB_URL (default http://192.168.1.11:8080).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = os.environ.get("MYHOMELAB_URL", "http://192.168.1.11:8080").rstrip("/") + "/svc/nixos"
PASSWORD_FILE = Path.home() / ".config/myhomelab/root-password"
TOKEN_FILE = Path.home() / ".cache/myhomelab/nixos-token"


class Failed(Exception):
    pass


def _token() -> str:
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


def _save_token(token: str) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)


def _password() -> str:
    try:
        if PASSWORD_FILE.stat().st_mode & 0o077:
            print(f"warning: {PASSWORD_FILE} is readable by others; chmod 600 it", file=sys.stderr)
        return PASSWORD_FILE.read_text().rstrip("\n")
    except FileNotFoundError:
        if not sys.stdin.isatty():
            raise Failed("locked: run `nixosctl unlock` in a terminal (it asks for the root password)")
        return getpass.getpass("root password: ")


def call(method: str, path: str, body: dict | None = None, query: dict | None = None,
         retry: bool = True) -> dict:
    url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Nixos-Token", _token())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read() or b"{}")
        except ValueError:
            err = {}
        if e.code == 401 and retry and path != "/api/unlock":
            unlock()
            return call(method, path, body, query, retry=False)
        msg = err.get("error") or e.reason
        if err.get("detail"):
            msg += "\n" + err["detail"]
        raise Failed(f"{e.code}: {msg}")
    except urllib.error.URLError as e:
        raise Failed(f"can't reach {BASE}: {e.reason}")


def unlock() -> dict:
    r = call("POST", "/api/unlock", {"password": _password()}, retry=False)
    _save_token(r["token"])
    print(f"unlocked (root via {r['method']}; idle timeout {r['idle_s'] // 60} min)", file=sys.stderr)
    return r


def follow(job: dict) -> int:
    """Print a job's log as it grows; return its exit code."""
    jid, offset = job["id"], 0
    print(f"job {jid}: {job['title']}", file=sys.stderr)
    while True:
        v = call("GET", f"/api/jobs/{jid}", query={"offset": offset})
        if v["log"]:
            sys.stdout.write(v["log"])
            sys.stdout.flush()
        offset = v["log_from"] + len(v["log"].encode())
        if v["state"] != "running":
            break
        time.sleep(1.5)
    print(f"\njob {jid}: {v['state']}" + (f" (exit {v['code']})" if v["code"] not in (None, 0) else ""),
          file=sys.stderr)
    if v["state"] == "awaiting confirmation":
        left = int(v["confirm_by"] - time.time())
        print(f"Confirm within {left}s or it rolls back:  python nixosctl.py confirm {jid}", file=sys.stderr)
    return v["code"] or 0


def started(job: dict, args) -> int:
    if getattr(args, "follow", False):
        return follow(job)
    print(json.dumps({k: job[k] for k in ("id", "title", "state")}))
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="nixosctl", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("unlock")
    sub.add_parser("lock")
    sub.add_parser("files")
    for name in ("cat", "rm", "backups"):
        sub.add_parser(name).add_argument("path")
    sp = sub.add_parser("put", help="upload a local file (- for stdin)")
    sp.add_argument("path"); sp.add_argument("file"); sp.add_argument("--force", action="store_true")
    sp = sub.add_parser("diff", help="diff the box's file against a local one")
    sp.add_argument("path"); sp.add_argument("file")
    sp = sub.add_parser("restore"); sp.add_argument("path"); sp.add_argument("name")
    sp.add_argument("--force", action="store_true")
    sp = sub.add_parser("rebuild"); sp.add_argument("action", choices=["dry-build", "build", "test", "switch", "boot"])
    sp.add_argument("--upgrade", action="store_true"); sp.add_argument("--follow", action="store_true")
    sp = sub.add_parser("update"); sp.add_argument("--follow", action="store_true")
    sub.add_parser("gens")
    sp = sub.add_parser("switch-gen"); sp.add_argument("number", type=int); sp.add_argument("--follow", action="store_true")
    sp = sub.add_parser("rollback"); sp.add_argument("--follow", action="store_true")
    sp = sub.add_parser("delete-gens"); sp.add_argument("numbers", nargs="*", type=int)
    sp.add_argument("--older-than", type=int); sp.add_argument("--follow", action="store_true")
    sp = sub.add_parser("gc"); sp.add_argument("--older-than", type=int); sp.add_argument("--all", action="store_true")
    sp.add_argument("--follow", action="store_true")
    sp = sub.add_parser("optimise"); sp.add_argument("--follow", action="store_true")
    sp = sub.add_parser("run", help="run a command as root"); sp.add_argument("command", nargs=argparse.REMAINDER)
    sp.add_argument("--no-follow", dest="follow", action="store_false")
    sub.add_parser("jobs")
    sp = sub.add_parser("job"); sp.add_argument("id"); sp.add_argument("--follow", action="store_true")
    sp = sub.add_parser("confirm"); sp.add_argument("id", nargs="?")
    sp = sub.add_parser("cancel"); sp.add_argument("id")
    a = p.parse_args(argv)

    out = lambda d: print(json.dumps(d, indent=1))
    c = a.cmd
    if c == "status":
        out(call("GET", "/api/status"))
    elif c == "unlock":
        unlock()
    elif c == "lock":
        call("POST", "/api/lock", {})
        TOKEN_FILE.unlink(missing_ok=True)
    elif c == "files":
        for f in call("GET", "/api/files")["files"]:
            print(f"{f['size']:>9}  {f['path']}")
    elif c == "cat":
        sys.stdout.write(call("GET", "/api/file", query={"path": a.path})["content"])
    elif c == "put":
        content = sys.stdin.read() if a.file == "-" else Path(a.file).read_text()
        r = call("POST", "/api/file", {"path": a.path, "content": content, "force": a.force})
        sys.stdout.write(r["diff"] or "(no change)\n")
        print(f"saved {r['path']}" + (f"; previous version backed up as {r['backup']}" if r["backup"] else ""),
              file=sys.stderr)
        if r.get("warning"):
            print("warning: " + r["warning"], file=sys.stderr)
    elif c == "diff":
        sys.stdout.write(call("POST", "/api/diff", {"path": a.path, "content": Path(a.file).read_text()})["diff"]
                         or "(same)\n")
    elif c == "rm":
        out(call("POST", "/api/file/delete", {"path": a.path}))
    elif c == "backups":
        for b in call("GET", "/api/backups", query={"path": a.path})["backups"]:
            print(b["name"], b["size"])
    elif c == "restore":
        r = call("POST", "/api/restore", {"path": a.path, "name": a.name, "force": a.force})
        sys.stdout.write(r["diff"] or "(no change)\n")
    elif c == "rebuild":
        return started(call("POST", "/api/rebuild", {"action": a.action, "upgrade": a.upgrade}), a)
    elif c == "update":
        return started(call("POST", "/api/update", {}), a)
    elif c == "gens":
        for g in call("GET", "/api/generations")["generations"]:
            flags = " ".join(k for k in ("current", "booted", "default") if g[k])
            print(f"{g['number']:>5}  {time.strftime('%Y-%m-%d %H:%M', time.localtime(g['date']))}"
                  f"  {g['version']:<28} {g['kernel']:<16} {flags}")
    elif c == "switch-gen":
        return started(call("POST", "/api/generations/switch", {"number": a.number}), a)
    elif c == "rollback":
        return started(call("POST", "/api/rollback", {}), a)
    elif c == "delete-gens":
        return started(call("POST", "/api/generations/delete",
                            {"numbers": a.numbers, "older_than_days": a.older_than}), a)
    elif c == "gc":
        return started(call("POST", "/api/gc", {"older_than_days": a.older_than, "all": a.all}), a)
    elif c == "optimise":
        return started(call("POST", "/api/optimise", {}), a)
    elif c == "run":
        return started(call("POST", "/api/run", {"command": " ".join(a.command)}), a)
    elif c == "jobs":
        for j in call("GET", "/api/jobs")["jobs"]:
            print(f"{j['id']}  {j['state']:<22} {j['title']}")
    elif c == "job":
        v = call("GET", f"/api/jobs/{a.id}")
        if a.follow:
            return follow(v)
        sys.stdout.write(v["log"])
        print(f"\n{v['state']}" + (f" (exit {v['code']})" if v["code"] is not None else ""), file=sys.stderr)
    elif c == "confirm":
        jid = a.id or (call("GET", "/api/status").get("pending") or {}).get("id")
        if not jid:
            raise Failed("nothing is waiting for confirmation")
        out({k: v for k, v in call("POST", f"/api/jobs/{jid}/confirm", {}).items() if k != "log"})
    elif c == "cancel":
        out({k: v for k, v in call("POST", f"/api/jobs/{a.id}/cancel", {}).items() if k != "log"})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Failed as e:
        print(f"nixosctl: {e}", file=sys.stderr)
        sys.exit(1)
