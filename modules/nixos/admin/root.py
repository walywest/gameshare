"""Run commands as root with a password, the way a person at the box would.

``su`` takes root's password, and reads it from the terminal rather than
stdin, so each command runs under a pseudo-terminal: wait for the prompt, type
the password, collect the output. ``sudo`` (the user's own password, for wheel
members) is the fallback for boxes where root has no password; it runs the
same way.

The password is only ever held in memory by the caller (a session in
server.py). It isn't logged, written to disk, or put on a command line.
"""
from __future__ import annotations

import os
import pty
import re
import select
import shutil
import signal
import termios
import time

_PROMPT = re.compile(rb"(?i)pass(?:word|phrase)[^\n:]*:\s*$")
_DENIED = re.compile(r"(?i)authentication failure|incorrect password|sorry, try again|"
                     r"not in the sudoers|may not run sudo")


class AuthError(Exception):
    """The password was refused."""


class RootError(Exception):
    """The command couldn't be run at all (no su/sudo, timeout...)."""


def _setuid(name: str) -> str | None:
    # On NixOS only the wrappers in /run/wrappers/bin are setuid; the plain
    # binaries in the system profile can't switch user.
    override = os.environ.get(f"NIXOS_ADMIN_{name.upper()}")
    if override:
        return override
    wrapped = f"/run/wrappers/bin/{name}"
    return wrapped if os.path.exists(wrapped) else shutil.which(name)


def _no_echo(fd: int) -> None:
    try:
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except termios.error:
        pass


def argv_for(method: str, command: str) -> list[str]:
    """The command line that runs ``command`` as root through ``method``.

    Both run a login shell, so root's NixOS PATH and NIX_PATH are set."""
    if method == "su":
        exe = _setuid("su")
        if not exe:
            raise RootError("su isn't available")
        return [exe, "-l", "root", "-c", command]
    if method == "sudo":
        exe = _setuid("sudo")
        if not exe:
            raise RootError("sudo isn't available")
        return [exe, "-S", "-k", "-p", "Password: ", "--", "/bin/sh", "-lc", command]
    raise RootError(f"unknown method {method}")


def run(method: str, password: str, command: str, timeout: float = 120.0) -> tuple[int, str]:
    """Run ``command`` as root. Returns (exit code, output with stderr merged).

    Raises AuthError if the password is refused, RootError if it can't run.
    Output that matters byte for byte (file contents) should be encoded by the
    command itself, e.g. with base64: a terminal translates line endings.
    """
    argv = argv_for(method, command)
    env = dict(os.environ, TERM="dumb", LC_ALL="C.UTF-8")
    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            os.execvpe(argv[0], argv, env)
        finally:
            os._exit(127)
    before, out = bytearray(), bytearray()
    typed = False
    deadline = time.monotonic() + timeout
    try:
        while True:
            if time.monotonic() > deadline:
                os.kill(pid, signal.SIGKILL)
                raise RootError(f"timed out after {timeout:.0f}s")
            ready, _, _ = select.select([fd], [], [], 0.25)
            if not ready:
                continue
            try:
                data = os.read(fd, 65536)
            except OSError:      # EIO: the other end closed
                break
            if not data:
                break
            if typed:
                out += data
                if _PROMPT.search(bytes(out[-200:])) and _DENIED.search(out[-400:].decode("utf-8", "replace")):
                    # Asked again after "Sorry, try again": the password was wrong.
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    raise AuthError("password refused")
                continue
            before += data
            if _PROMPT.search(bytes(before[-200:])):
                _no_echo(fd)     # su does this itself; don't count on every program doing it
                os.write(fd, password.encode() + b"\n")
                typed = True
                before.clear()
            elif len(before) > 4096:
                # No prompt (already root, or passwordless): it's all output.
                out += before
                before.clear()
                typed = True
    finally:
        os.close(fd)
    _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    if not typed:
        out = before + out
    text = out.decode("utf-8", "replace").replace("\r\n", "\n").lstrip("\n")
    if password:
        text = text.replace(password, "********")   # whatever printed it, it doesn't leave here
    head = text[:400]
    if code != 0 and _DENIED.search(head) and len(text) < 400:
        raise AuthError(head.strip().splitlines()[-1] if head.strip() else "password refused")
    return code, text


def verify(password: str) -> str:
    """Find a way the password gets root: "su" (root's password) or "sudo"
    (the user's, if they're in wheel). Raises AuthError when neither works."""
    errors = []
    for method in ("su", "sudo"):
        try:
            code, out = run(method, password, "id -u", timeout=30)
        except AuthError as e:
            errors.append(f"{method}: {e}")
            continue
        except RootError as e:
            errors.append(f"{method}: {e}")
            continue
        if code == 0 and out.strip().splitlines()[-1:] == ["0"]:
            return method
        errors.append(f"{method}: exit {code}")
    raise AuthError("; ".join(errors) or "password refused")
