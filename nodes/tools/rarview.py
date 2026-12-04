#!/usr/bin/env python3
"""rarview: the files inside a stored (uncompressed) multi-volume RAR4 set,
shown as ordinary read-only files, without extracting anything.

FitGirl ships its installers as RAR volumes with nothing compressed at that
layer: each file's bytes sit in the volumes as they are, cut across them.
So a file inside is just a list of byte ranges in the volumes, and reading
it is reading those ranges. No copy, no extra space, and the volumes are
only ever opened read-only.

    rarview.py ls    <any .partNN.rar>              what's inside, and how it's laid out
    rarview.py cat   <any .partNN.rar> <name>       one file to stdout
    rarview.py mount <any .partNN.rar> <mountpoint> serve it (root; until unmounted)

The mount speaks the kernel's FUSE protocol directly on /dev/fuse
(standard library only: there are no FUSE bindings where this runs).
Anything that isn't stored, or is encrypted, is refused.
"""
from __future__ import annotations

import bisect
import ctypes
import errno
import os
import re
import stat
import struct
import sys
import time
import zlib
from pathlib import Path

MARK = b"Rar!\x1a\x07\x00"          # RAR 1.5-4.x
MAIN, FILE, ENDARC = 0x73, 0x74, 0x7B
LONG_BLOCK = 0x8000
MHD_PASSWORD = 0x0080
LHD_SPLIT_BEFORE, LHD_SPLIT_AFTER, LHD_PASSWORD = 0x01, 0x02, 0x04
LHD_DIRECTORY, LHD_LARGE, LHD_UNICODE = 0xE0, 0x100, 0x200
STORED = 0x30
ENDARC_NEXT_VOLUME = 0x0001


class RarError(Exception):
    pass


def volumes(path: str | Path) -> list[Path]:
    """Every volume of the set ``path`` belongs to, in order (name.partNN.rar)."""
    p = Path(path)
    m = re.match(r"^(.*\.part)(\d+)\.rar$", p.name, re.IGNORECASE)
    if not m:
        return [p]
    pat = re.compile(re.escape(m.group(1)) + r"(\d+)\.rar$", re.IGNORECASE)
    found = sorted(((int(x.group(1)), q) for q in p.parent.iterdir() if (x := pat.match(q.name))))
    nums = [n for n, _ in found]
    if nums != list(range(nums[0], nums[0] + len(nums))):
        raise RarError(f"volumes missing: have {nums[0]}..{nums[-1]} but only {len(nums)}")
    return [q for _, q in found]


def _dos_time(v: int) -> float:
    d, t = v >> 16, v & 0xFFFF
    try:
        return time.mktime((((d >> 9) & 0x7F) + 1980, (d >> 5) & 0xF, d & 0x1F,
                            t >> 11, (t >> 5) & 0x3F, (t & 0x1F) * 2, 0, 0, -1))
    except (OverflowError, ValueError):
        return 0.0


def _name(raw: bytes, flags: int) -> str:
    if flags & LHD_UNICODE and b"\0" in raw:
        raw = raw.split(b"\0", 1)[0]       # the plain part; FitGirl's names are ASCII
    return raw.decode("utf-8", "surrogateescape").replace("\\", "/").strip("/")


class Entry:
    def __init__(self, name: str, is_dir: bool, size: int = 0, mtime: float = 0.0) -> None:
        self.name, self.is_dir, self.size, self.mtime = name, is_dir, size, mtime
        self.segments: list[tuple[int, int, int]] = []   # (volume index, offset in volume, length)
        self.starts: list[int] = []                       # file offset where each segment begins
        self.split_open = False                           # continues in the next volume

    def add(self, vol: int, off: int, length: int) -> None:
        self.starts.append(sum(s[2] for s in self.segments))
        self.segments.append((vol, off, length))


def parse(first: str | Path) -> tuple[list[Path], dict[str, Entry]]:
    """Read every volume's headers; return the volumes and each file's layout."""
    vols = volumes(first)
    entries: dict[str, Entry] = {}
    for vi, vol in enumerate(vols):
        with open(vol, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if f.read(7) != MARK:
                raise RarError(f"{vol.name}: not a RAR 1.5-4.x volume")
            pos, more = 7, None
            while pos + 7 <= size:
                f.seek(pos)
                base = f.read(7)
                crc, kind, flags, hsize = struct.unpack("<HBHH", base)
                if hsize < 7:
                    raise RarError(f"{vol.name}: bad header at {pos}")
                head = base + f.read(hsize - 7)
                if len(head) != hsize:
                    raise RarError(f"{vol.name}: truncated header at {pos}")
                if kind in (MAIN, FILE, ENDARC) and zlib.crc32(head[2:]) & 0xFFFF != crc:
                    raise RarError(f"{vol.name}: header checksum mismatch at {pos}")
                add = 0
                if kind == MAIN and flags & MHD_PASSWORD:
                    raise RarError("encrypted headers are not supported")
                if kind == FILE:
                    (pack, unp, _os, _fcrc, ftime, _ver, method, nlen,
                     _attr) = struct.unpack_from("<IIBIIBBHI", head, 7)
                    q = 32
                    if flags & LHD_LARGE:
                        hp, hu = struct.unpack_from("<II", head, q)
                        pack, unp, q = pack | hp << 32, unp | hu << 32, q + 8
                    name = _name(head[q:q + nlen], flags)
                    add = pack
                    if (flags & LHD_DIRECTORY) == LHD_DIRECTORY:
                        entries.setdefault(name, Entry(name, True, mtime=_dos_time(ftime)))
                    else:
                        if flags & LHD_PASSWORD:
                            raise RarError(f"{name}: encrypted")
                        if method != STORED:
                            raise RarError(f"{name}: compressed (method {method:#x}); only stored files can be viewed")
                        e = entries.get(name)
                        if flags & LHD_SPLIT_BEFORE:
                            if e is None or not e.split_open:
                                raise RarError(f"{vol.name}: {name} continues a file never started")
                        else:
                            if e is not None:
                                raise RarError(f"{name}: appears twice")
                            e = entries[name] = Entry(name, False, unp, _dos_time(ftime))
                        e.add(vi, pos + hsize, pack)
                        e.split_open = bool(flags & LHD_SPLIT_AFTER)
                elif kind == ENDARC:
                    more = bool(flags & ENDARC_NEXT_VOLUME)
                    break
                elif flags & LONG_BLOCK:
                    add = struct.unpack_from("<I", head, 7)[0]
                pos += hsize + add
                if pos > size:
                    raise RarError(f"{vol.name}: data runs past the end of the volume")
            if more is None:
                raise RarError(f"{vol.name}: no end-of-archive header (incomplete download?)")
            if more != (vi < len(vols) - 1):
                raise RarError(f"{vol.name}: the set has {len(vols)} volumes but this one says "
                               + ("there's another" if more else "it's the last"))
    for e in entries.values():
        if e.is_dir:
            continue
        if e.split_open:
            raise RarError(f"{e.name}: continues past the last volume")
        got = sum(s[2] for s in e.segments)
        if got != e.size:
            raise RarError(f"{e.name}: {got} bytes in the volumes, {e.size} expected")
    # parents of nested files, when the set has no header for them
    for name in list(entries):
        parts = name.split("/")
        for i in range(1, len(parts)):
            entries.setdefault("/".join(parts[:i]), Entry("/".join(parts[:i]), True))
    return vols, entries


class View:
    """Reads from the volumes, by file offset. Volumes stay open read-only."""

    def __init__(self, first: str | Path) -> None:
        self.vols, self.entries = parse(first)
        self.fds = [os.open(v, os.O_RDONLY) for v in self.vols]

    def read(self, e: Entry, off: int, size: int) -> bytes:
        if off >= e.size or size <= 0:
            return b""
        size = min(size, e.size - off)
        out, i = [], bisect.bisect_right(e.starts, off) - 1
        while size > 0:
            vol, voff, length = e.segments[i]
            within = off - e.starts[i]
            n = min(size, length - within)
            chunk = os.pread(self.fds[vol], n, voff + within)
            if len(chunk) != n:
                raise OSError(errno.EIO, f"short read in {self.vols[vol].name}")
            out.append(chunk)
            off, size, i = off + n, size - n, i + 1
        return b"".join(out)

    def close(self) -> None:
        for fd in self.fds:
            os.close(fd)


# ── FUSE (kernel protocol 7.31; see linux/fuse.h) ─────────────────────────────
LOOKUP, FORGET, GETATTR, OPEN, READ, STATFS, RELEASE = 1, 2, 3, 14, 15, 17, 18
FLUSH, INIT, OPENDIR, READDIR, RELEASEDIR, INTERRUPT, DESTROY, BATCH_FORGET = 25, 26, 27, 28, 29, 36, 38, 42
NO_REPLY = (FORGET, BATCH_FORGET, INTERRUPT)
IN_HDR = struct.Struct("<IIQQIIIHH")       # len opcode unique nodeid uid gid pid total_extlen pad
OUT_HDR = struct.Struct("<IiQ")            # len error unique
ATTR = struct.Struct("<QQQQQQIIIIIIIIII")  # ino size blocks atime mtime ctime *nsec mode nlink uid gid rdev blksize flags
FUSE_MAX_PAGES = 1 << 22
FOPEN_KEEP_CACHE = 1 << 1
MAX_PAGES = 256                            # 1 MiB reads
TTL = 3600                                 # nothing here ever changes


class Fuse:
    """The request handler, separate from the device so it can be tested."""

    def __init__(self, view: View) -> None:
        self.view = view
        self.ids: dict[str, int] = {"": 1}
        self.paths: dict[int, str] = {1: ""}
        for name in sorted(view.entries):
            self.ids[name] = len(self.ids) + 1
            self.paths[self.ids[name]] = name
        self.children: dict[str, list[str]] = {}
        for name in view.entries:
            parent = name.rsplit("/", 1)[0] if "/" in name else ""
            self.children.setdefault(parent, []).append(name)
        for kids in self.children.values():
            kids.sort()
        self.mtime = max((os.stat(v).st_mtime for v in view.vols), default=0)

    def attr(self, nid: int) -> bytes:
        path = self.paths[nid]
        e = self.view.entries.get(path)
        is_dir = e is None or e.is_dir
        size = 0 if is_dir else e.size
        mt = int((e.mtime if e and e.mtime else self.mtime))
        mode = (stat.S_IFDIR | 0o555) if is_dir else (stat.S_IFREG | 0o444)
        return ATTR.pack(nid, size, (size + 511) // 512, mt, mt, mt, 0, 0, 0, mode,
                         2 if is_dir else 1, 0, 0, 0, 4096, 0)

    def entry(self, nid: int) -> bytes:
        return struct.pack("<QQQQII", nid, 0, TTL, TTL, 0, 0) + self.attr(nid)

    def handle(self, msg: bytes) -> bytes | None:
        """One request in, one reply out (None: no reply)."""
        ln, op, unique, nid, _uid, _gid, _pid, _ext, _ = IN_HDR.unpack_from(msg)
        body = msg[IN_HDR.size:ln]
        if op in NO_REPLY:
            return None
        try:
            data = self._op(op, nid, body)
            err = 0
        except OSError as e:
            data, err = b"", -(e.errno or errno.EIO)
        return OUT_HDR.pack(OUT_HDR.size + len(data), err, unique) + data

    def _op(self, op: int, nid: int, body: bytes) -> bytes:
        if op == INIT:
            major, minor, readahead, flags = struct.unpack_from("<IIII", body)
            if major != 7:
                raise OSError(errno.EPROTO, "FUSE major")
            return struct.pack("<IIIIHHIIHHII6I", 7, min(minor, 31), readahead,
                               flags & FUSE_MAX_PAGES, 16, 12, 4096, 1,
                               MAX_PAGES, 0, 0, 0, *([0] * 6))
        if nid not in self.paths:
            raise OSError(errno.ENOENT, "")
        path = self.paths[nid]
        e = self.view.entries.get(path)
        if op == LOOKUP:
            name = body.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
            child = f"{path}/{name}" if path else name
            if child not in self.view.entries:
                raise OSError(errno.ENOENT, "")
            return self.entry(self.ids[child])
        if op == GETATTR:
            return struct.pack("<QII", TTL, 0, 0) + self.attr(nid)
        if op in (OPEN, OPENDIR):
            flags = struct.unpack_from("<I", body)[0]
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC):
                raise OSError(errno.EROFS, "")
            if (op == OPEN) != (e is not None and not e.is_dir):
                raise OSError(errno.EISDIR if op == OPEN else errno.ENOTDIR, "")
            return struct.pack("<QII", 0, FOPEN_KEEP_CACHE if op == OPEN else 0, 0)
        if op == READ:
            _fh, off, size = struct.unpack_from("<QQI", body)
            return self.view.read(e, off, size)
        if op == READDIR:
            _fh, off, size = struct.unpack_from("<QQI", body)
            names = [(".", nid), ("..", 1)] + [(c.rsplit("/", 1)[-1], self.ids[c]) for c in self.children.get(path, [])]
            out = b""
            for i in range(off, len(names)):
                n, cid = names[i]
                raw = n.encode("utf-8", "surrogateescape")
                ce = self.view.entries.get(self.paths[cid])
                dtype = 4 if (ce is None or ce.is_dir) else 8
                rec = struct.pack("<QQII", cid, i + 1, len(raw), dtype) + raw
                rec += b"\0" * (-len(rec) % 8)
                if len(out) + len(rec) > size:
                    break
                out += rec
            return out
        if op == STATFS:
            total = sum(x.size for x in self.view.entries.values())
            # fuse_kstatfs: blocks bfree bavail files ffree bsize namelen frsize padding spare[6]
            return struct.pack("<QQQQQIIII6I", (total + 4095) // 4096, 0, 0, len(self.paths), 0,
                               4096, 255, 4096, 0, *([0] * 6))
        if op in (RELEASE, RELEASEDIR, FLUSH, DESTROY):
            return b""
        raise OSError(errno.ENOSYS, "")


def mount(first: str, target: str) -> None:
    view = View(first)
    fs = Fuse(view)
    fd = os.open("/dev/fuse", os.O_RDWR)
    libc = ctypes.CDLL(None, use_errno=True)
    opts = f"fd={fd},rootmode=40000,user_id=0,group_id=0,allow_other,default_permissions,max_read={MAX_PAGES * 4096}"
    MS_RDONLY, MS_NOSUID, MS_NODEV = 1, 2, 4
    if libc.mount(b"rarview", target.encode(), b"fuse.rarview", MS_RDONLY | MS_NOSUID | MS_NODEV, opts.encode()) != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"mount {target}: {os.strerror(e)}")
    n = sum(1 for x in view.entries.values() if not x.is_dir)
    print(f"rarview: {n} files from {len(view.vols)} volumes at {target}", flush=True)
    bufsize = MAX_PAGES * 4096 + 8192
    try:
        while True:
            try:
                msg = os.read(fd, bufsize)
            except OSError as e:
                if e.errno in (errno.ENOENT, errno.EINTR, errno.EAGAIN):
                    continue                 # an interrupted request
                if e.errno == errno.ENODEV:  # unmounted
                    break
                raise
            reply = fs.handle(msg)
            if reply is not None:
                try:
                    os.write(fd, reply)
                except OSError as e:
                    if e.errno != errno.ENOENT:  # the request was interrupted meanwhile
                        raise
            if IN_HDR.unpack_from(msg)[1] == DESTROY:
                break
    finally:
        view.close()
        print("rarview: unmounted", flush=True)


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "ls":
        vols, entries = parse(argv[1])
        print(f"{len(vols)} volumes")
        for e in sorted(entries.values(), key=lambda x: x.name):
            print(f"{'d' if e.is_dir else '-'} {e.size:>14} {len(e.segments):>3} segments  {e.name}")
        return 0
    if len(argv) == 3 and argv[0] == "cat":
        view = View(argv[1])
        e = view.entries.get(argv[2].strip("/"))
        if e is None or e.is_dir:
            print(f"no file {argv[2]!r}", file=sys.stderr)
            return 1
        out, off = sys.stdout.buffer, 0
        while off < e.size:
            chunk = view.read(e, off, 8 << 20)
            out.write(chunk)
            off += len(chunk)
        return 0
    if len(argv) == 3 and argv[0] == "mount":
        mount(argv[1], argv[2])
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except RarError as e:
        print(f"rarview: {e}", file=sys.stderr)
        sys.exit(1)
