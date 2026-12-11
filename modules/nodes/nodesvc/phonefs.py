"""A phone's files for the page, read-only: its WebDAV (phone/.../Dav.kt) with the token only this service holds.

  ls(...)         a folder's entries (PROPFIND, Depth 1)
  open_file(...)  one file's bytes (GET, the browser's Range passed through, so downloads resume)
  write_zip(...)  a folder and everything under it as one stored zip, streamed (nothing is kept here)

The top level is what the phone lends: internal/ (and sd/), its app's own folders, and shared/, the folders the
owner picked to share (read-only on the phone too). Nothing here writes to a phone.
"""
from __future__ import annotations

import email.utils
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

DAV = "{DAV:}"
MAX_LISTING = 16 << 20
ZIP_MIN_TIME = 315619200  # 1980-01-02: zip can't hold older dates


class PhoneError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def segments(raw: str) -> list[str]:
    """The path the page asked for, decoded one segment at a time. Nothing that could climb out is let through."""
    out = []
    for s in raw.split("/"):
        if not s:
            continue
        d = urllib.parse.unquote(s, errors="strict")
        if d in (".", "..") or "/" in d or "\\" in d or "\0" in d:
            raise ValueError("bad path")
        out.append(d)
    return out


def dav_path(segs: list[str], folder: bool = False) -> str:
    return "/" + "/".join(urllib.parse.quote(s, safe="") for s in segs) + ("/" if folder and segs else "")


def _open(base: str, token: str, method: str, path: str, headers: dict | None = None, timeout: float = 30):
    req = urllib.request.Request(base + path, method=method,
                                 headers={"Authorization": "Bearer " + token, **(headers or {})})
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        msg = e.read(300).decode(errors="replace").strip()
        code = e.code if e.code in (403, 404, 416) else 502
        raise PhoneError(code, f"the phone said: {msg or 'HTTP %d' % e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise PhoneError(502, f"can't reach the phone: {getattr(e, 'reason', e)}") from None


def ls(base: str, token: str, segs: list[str]) -> list[dict]:
    """A folder's entries, folders first: {name, dir, size, mtime}."""
    path = dav_path(segs, folder=True)
    with _open(base, token, "PROPFIND", path, {"Depth": "1"}) as r:
        body = r.read(MAX_LISTING + 1)
    if len(body) > MAX_LISTING:
        raise PhoneError(502, "the folder's listing is too large")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise PhoneError(502, f"the phone's answer isn't WebDAV: {e}") from None
    here = urllib.parse.unquote(path).rstrip("/")
    out = []
    for resp in root.iter(DAV + "response"):
        href = urllib.parse.unquote(resp.findtext(DAV + "href") or "")
        href = urllib.parse.urlsplit(href).path or href
        if href.rstrip("/") == here:
            continue
        prop = resp.find(f"{DAV}propstat/{DAV}prop")
        name = href.rstrip("/").rsplit("/", 1)[-1]
        if prop is None or not name or name in (".", ".."):
            continue
        lm = prop.findtext(DAV + "getlastmodified")
        try:
            mtime = email.utils.parsedate_to_datetime(lm).timestamp() if lm else None
        except (TypeError, ValueError):
            mtime = None
        size = prop.findtext(DAV + "getcontentlength") or "0"
        out.append({"name": name, "dir": prop.find(f"{DAV}resourcetype/{DAV}collection") is not None,
                    "size": int(size) if size.isdigit() else 0, "mtime": mtime})
    out.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return out


def open_file(base: str, token: str, segs: list[str], rng: str | None = None):
    """The phone's response for one file; the caller streams it and closes it."""
    return _open(base, token, "GET", dav_path(segs), {"Range": rng} if rng else None, timeout=60)


def walk(base: str, token: str, segs: list[str], rel: tuple = ()):
    """Every file under a folder: (its segments, its path inside the folder, its entry)."""
    for e in ls(base, token, segs):
        if e["dir"]:
            yield from walk(base, token, segs + [e["name"]], rel + (e["name"],))
        else:
            yield segs + [e["name"]], "/".join(rel + (e["name"],)), e


def write_zip(base: str, token: str, segs: list[str], out) -> int:
    """Streams the folder as a stored zip into out (which needn't seek). Returns how many files went in."""
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for fsegs, rel, e in walk(base, token, segs):
            zi = zipfile.ZipInfo(rel, date_time=time.localtime(max(e["mtime"] or time.time(), ZIP_MIN_TIME))[:6])
            zi.compress_type = zipfile.ZIP_STORED
            with open_file(base, token, fsegs) as r, z.open(zi, "w", force_zip64=True) as w:
                shutil.copyfileobj(r, w, 1 << 20)
            n += 1
    return n
