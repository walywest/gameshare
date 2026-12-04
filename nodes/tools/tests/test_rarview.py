"""rarview against synthetic stored RAR4 sets: layout, reads across volumes,
refusals, and the FUSE handler driven with hand-built kernel requests."""
import errno
import os
import random
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rarview as R  # noqa: E402


def block(kind, flags, rest=b""):
    body = struct.pack("<BHH", kind, flags, 7 + len(rest)) + rest
    return struct.pack("<H", zlib.crc32(body) & 0xFFFF) + body


def file_header(name, pack, unp, flags=0, method=0x30, large=False):
    flags |= 0x8000 | (0x100 if large else 0)
    raw = name.encode()
    rest = struct.pack("<IIBIIBBHI", pack & 0xFFFFFFFF, unp & 0xFFFFFFFF, 2, 0, 0x5B7A0000, 29,
                       method, len(raw), 0x20)
    if large:
        rest += struct.pack("<II", pack >> 32, unp >> 32)
    return block(0x74, flags, rest + raw)


def make_set(folder, files, cuts, large=False, method=0x30, drop_end=False):
    """files: [(name, bytes)] in order; cuts: how many bytes of data each volume holds."""
    stream = [(n, d) for n, d in files]
    vols, fi, used = [], 0, 0
    for vi, cap in enumerate(cuts):
        out = bytearray(R.MARK + block(0x73, 0x0001 | (0x0100 if vi == 0 else 0), b"\0" * 6))
        while cap > 0 and fi < len(stream):
            name, data = stream[fi]
            n = min(cap, len(data) - used)
            flags = (0x01 if used else 0) | (0x02 if used + n < len(data) else 0)
            if name.endswith("/"):
                out += file_header(name.rstrip("/"), 0, 0, 0xE0)
                fi += 1
                continue
            out += file_header(name.replace("/", "\\"), n, len(data), flags, method, large) + data[used:used + n]
            used += n
            cap -= n
            if used == len(data):
                fi, used = fi + 1, 0
        last = vi == len(cuts) - 1
        if not (drop_end and last):
            out += block(0x7B, 0 if last else 0x0001)
        p = Path(folder, f"Game.part{vi + 1:02d}.rar")
        p.write_bytes(bytes(out))
        vols.append(p)
    return vols


def req(op, nid, body=b"", unique=7):
    return R.IN_HDR.pack(R.IN_HDR.size + len(body), op, unique, nid, 0, 0, 0, 0, 0) + body


def reply(raw):
    ln, err, unique = R.OUT_HDR.unpack_from(raw)
    assert ln == len(raw)
    return err, raw[R.OUT_HDR.size:]


class RarViewTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        rnd = random.Random(1)
        self.big = rnd.randbytes(300_000)
        self.small = b"setup bytes " * 50
        self.md5 = b"abc  fg-01.bin\n"
        self.files = [("MD5/", b""), ("MD5/fitgirl-bins.md5", self.md5), ("setup.exe", self.small),
                      ("fg-01.bin", self.big)]

    def test_layout_and_reads_across_volumes(self):
        vols = make_set(self.dir, self.files, [1000, 120_000, 120_000, 100_000])
        got, entries = R.parse(vols[2])           # any volume finds the whole set
        self.assertEqual(got, vols)
        self.assertEqual(entries["fg-01.bin"].size, len(self.big))
        self.assertEqual(len(entries["fg-01.bin"].segments), 4)
        self.assertTrue(entries["MD5"].is_dir)
        v = R.View(vols[0])
        try:
            for name, data in self.files[1:]:
                self.assertEqual(v.read(v.entries[name], 0, len(data) + 10), data, name)
            rnd = random.Random(2)
            for _ in range(300):
                off = rnd.randrange(len(self.big))
                n = rnd.randrange(1, 200_000)
                self.assertEqual(v.read(v.entries["fg-01.bin"], off, n), self.big[off:off + n])
            self.assertEqual(v.read(v.entries["fg-01.bin"], len(self.big), 10), b"")
        finally:
            v.close()

    def test_large_headers(self):
        vols = make_set(self.dir, self.files, [200_000, 200_000], large=True)
        v = R.View(vols[0])
        try:
            self.assertEqual(v.read(v.entries["fg-01.bin"], 0, 1 << 20), self.big)
        finally:
            v.close()

    def test_refusals(self):
        vols = make_set(self.dir, self.files, [200_000, 200_000], method=0x33)
        with self.assertRaisesRegex(R.RarError, "compressed"):
            R.parse(vols[0])
        d2 = tempfile.mkdtemp()
        vols = make_set(d2, self.files, [100_000, 100_000, 200_000])
        vols[1].unlink()
        with self.assertRaisesRegex(R.RarError, "missing"):
            R.parse(vols[0])
        d3 = tempfile.mkdtemp()
        vols = make_set(d3, self.files, [100_000, 100_000, 100_000], drop_end=True)
        with self.assertRaisesRegex(R.RarError, "end-of-archive|past the last"):
            R.parse(vols[0])
        d4 = tempfile.mkdtemp()
        vols = make_set(d4, self.files, [100_000, 100_000, 200_000])
        b = bytearray(vols[0].read_bytes())
        b[40] ^= 0xFF                              # inside the first file header
        vols[0].write_bytes(bytes(b))
        with self.assertRaisesRegex(R.RarError, "checksum"):
            R.parse(vols[0])

    def test_fuse_handler(self):
        vols = make_set(self.dir, self.files, [1000, 150_000, 200_000])
        v = R.View(vols[0])
        fs = R.Fuse(v)
        try:
            err, body = reply(fs.handle(req(R.INIT, 0, struct.pack("<IIII", 7, 38, 131072, R.FUSE_MAX_PAGES | 1))))
            self.assertEqual((err, len(body)), (0, 64))
            major, minor, ra, flags = struct.unpack_from("<IIII", body)
            self.assertEqual((major, minor, ra, flags), (7, 31, 131072, R.FUSE_MAX_PAGES))

            err, body = reply(fs.handle(req(R.LOOKUP, 1, b"MD5\0")))
            self.assertEqual(err, 0)
            md5dir = struct.unpack_from("<Q", body)[0]
            err, body = reply(fs.handle(req(R.LOOKUP, md5dir, b"fitgirl-bins.md5\0")))
            self.assertEqual(err, 0)
            err, _ = reply(fs.handle(req(R.LOOKUP, 1, b"nope\0")))
            self.assertEqual(err, -errno.ENOENT)

            err, body = reply(fs.handle(req(R.LOOKUP, 1, b"fg-01.bin\0")))
            nid = struct.unpack_from("<Q", body)[0]
            err, body = reply(fs.handle(req(R.GETATTR, nid, b"\0" * 16)))
            attr = R.ATTR.unpack_from(body, 16)
            self.assertEqual((attr[0], attr[1], attr[9] & 0o777), (nid, len(self.big), 0o444))

            err, _ = reply(fs.handle(req(R.OPEN, nid, struct.pack("<II", os.O_RDWR, 0))))
            self.assertEqual(err, -errno.EROFS)
            err, body = reply(fs.handle(req(R.OPEN, nid, struct.pack("<II", os.O_RDONLY, 0))))
            self.assertEqual(err, 0)
            err, body = reply(fs.handle(req(R.READ, nid, struct.pack("<QQIIQII", 0, 999, 200_000, 0, 0, 0, 0))))
            self.assertEqual(body, self.big[999:200_999])

            err, body = reply(fs.handle(req(R.READDIR, 1, struct.pack("<QQIIQII", 0, 0, 4096, 0, 0, 0, 0))))
            names, p = [], 0
            while p < len(body):
                _ino, _off, nl, _t = struct.unpack_from("<QQII", body, p)
                names.append(body[p + 24:p + 24 + nl].decode())
                p += (24 + nl + 7) // 8 * 8
            self.assertEqual(names, [".", "..", "MD5", "fg-01.bin", "setup.exe"])

            err, body = reply(fs.handle(req(R.STATFS, 1)))
            self.assertEqual((err, len(body)), (0, 80))
            self.assertIsNone(fs.handle(req(R.FORGET, nid, struct.pack("<Q", 1))))
            err, _ = reply(fs.handle(req(99, 1)))
            self.assertEqual(err, -errno.ENOSYS)
        finally:
            v.close()


if __name__ == "__main__":
    unittest.main()
