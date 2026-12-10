package lan.homelab.node

import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.ByteArrayOutputStream
import java.io.EOFException
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import java.security.SecureRandom
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.Base64
import java.util.Locale
import java.util.concurrent.atomic.AtomicInteger

/** One folder the phone lends: its app-specific folder on internal storage or on the SD card.
 *  `reserve` is what stays free for the phone itself: it's never offered, and uploads stop short of it. */
class Volume(val name: String, val dir: File, val reserve: Long) {
    fun free(): Long = maxOf(0L, dir.usableSpace - reserve)
    fun total(): Long = dir.totalSpace
    fun used(): Long = maxOf(0L, dir.totalSpace - dir.usableSpace)
}

/** One file or folder in a [Share]. */
class Entry(val name: String, val dir: Boolean, val size: Long, val mtime: Long)

/** A folder the owner picked on the phone to share, read-only. On the phone it's a folder they granted
 *  through Android's folder picker (no storage permission); in the tests, a plain folder.
 *  `rel` is the path inside it, already checked (no "", ".", "..", "/"). */
interface Share {
    val name: String
    /** What's at rel, or null when nothing is. */
    fun stat(rel: List<String>): Entry?
    /** A folder's contents. */
    fun list(rel: List<String>): List<Entry>
    /** A file's bytes from `from` on. */
    fun open(rel: List<String>, from: Long): InputStream
}

class HttpError(val code: Int, msg: String) : Exception(msg)

/**
 * The WebDAV subset rclone's webdav backend uses (vendor "other"): OPTIONS, PROPFIND (Depth 0/1),
 * GET/HEAD with one Range, PUT (Content-Length or chunked, written to <volume>/.partial then renamed),
 * DELETE, MKCOL, MOVE and COPY. The share's top level holds one folder per volume (internal/, sd/), and
 * shared/ with the folders the owner picked to share (read-only: GET, HEAD, PROPFIND; writes are 403).
 *
 * Every request needs the token: `Authorization: Bearer <token>`, or Basic with the token as the
 * password. Before pairing (no token yet) everything is 503. Peers outside the private ranges, or a
 * connection that came in on mobile data, are refused before anything is read.
 *
 * Plain JVM (no android.*), so the tests run it without a phone.
 */
class Dav(private val volumes: () -> List<Volume>, private val token: () -> String?,
          private val shares: () -> List<Share> = { emptyList() }) {
    val chunkedPuts = AtomicInteger()

    /** Serves one connection until it closes (keep-alive). */
    fun session(rawIn: InputStream, rawOut: OutputStream, peer: InetAddress, iface: String?) {
        val inp = BufferedInputStream(rawIn, 1 shl 16)
        val out = BufferedOutputStream(rawOut, 1 shl 16)
        if (!lanPeer(peer) || !lanIface(iface, peer)) {
            head(out, 403, 0, false, emptyList()); out.flush(); return
        }
        while (true) {
            val req = try {
                Req.read(inp) ?: return
            } catch (e: HttpError) {
                reply(out, e.code, e.message, false); out.flush(); return
            } catch (e: IOException) {
                return
            }
            try {
                handle(req, out)
                out.flush()
            } catch (e: IOException) {
                return
            }
            if (!req.keep) return
        }
    }

    /** Removes uploads cut short (by a restart, a dropped connection). */
    fun cleanPartials() {
        for (v in volumes()) File(v.dir, PARTIAL).deleteRecursively()
    }

    private fun handle(r: Req, out: OutputStream) {
        try {
            val tok = token() ?: throw HttpError(503, "not paired with the homelab yet")
            if (!authorized(r.headers["authorization"], tok)) throw HttpError(401, "unauthorized")
            when (r.method) {
                "OPTIONS" -> reply(out, 200, null, ok(r), listOf("DAV" to "1", "Allow" to ALLOW, "MS-Author-Via" to "DAV"))
                "PROPFIND" -> propfind(r, out)
                "GET" -> get(r, out, false)
                "HEAD" -> get(r, out, true)
                "PUT" -> put(r, out)
                "DELETE" -> delete(r, out)
                "MKCOL" -> mkcol(r, out)
                "MOVE" -> moveOrCopy(r, out, true)
                "COPY" -> moveOrCopy(r, out, false)
                else -> throw HttpError(405, "not supported here")
            }
        } catch (e: HttpError) {
            val extra = when (e.code) {
                401 -> listOf("WWW-Authenticate" to "Basic realm=\"homelab\"")
                405 -> listOf("Allow" to ALLOW)
                else -> emptyList()
            }
            reply(out, e.code, e.message, ok(r), extra)
        }
    }

    /** Whether the connection can carry on after this response: the request's body must be read. */
    private fun ok(r: Req): Boolean {
        r.keep = r.keep && !(r.expectContinue && !r.continued) && try {
            r.body.drain(1L shl 16)
        } catch (e: Exception) {
            false
        }
        return r.keep
    }

    // ── where a path points ──────────────────────────────────────────────────
    private sealed class Loc {
        object Root : Loc()
        class In(val vol: Volume, val rel: List<String>, val file: File) : Loc()  // rel empty: the volume's folder
        object SharedRoot : Loc()                                                // shared/
        class Shared(val share: Share, val rel: List<String>) : Loc()            // rel empty: the picked folder
    }

    private fun readOnly(l: Loc) {
        if (l is Loc.SharedRoot || l is Loc.Shared) throw HttpError(403, "shared folders are read-only")
    }

    private fun locate(target: String): Loc {
        var p = target.substringBefore('#').substringBefore('?')
        if (p.startsWith("http://") || p.startsWith("https://")) {
            val i = p.indexOf('/', p.indexOf("//") + 2)
            p = if (i < 0) "/" else p.substring(i)
        }
        if (!p.startsWith("/")) throw HttpError(400, "bad path")
        val segs = p.split('/').filter { it.isNotEmpty() }.map { decode(it) }
        for (s in segs) {
            if (s == "." || s == ".." || s == PARTIAL || '/' in s || '\\' in s || '\u0000' in s) {
                throw HttpError(403, "path refused")
            }
        }
        if (segs.isEmpty()) return Loc.Root
        if (segs[0] == SHARED) {
            if (segs.size == 1) return Loc.SharedRoot
            val sh = shares().firstOrNull { it.name == segs[1] } ?: throw HttpError(404, "no shared folder ${segs[1]}")
            return Loc.Shared(sh, segs.drop(2))
        }
        val vol = volumes().firstOrNull { it.name == segs[0] } ?: throw HttpError(404, "no volume ${segs[0]}")
        val rel = segs.drop(1)
        val file = if (rel.isEmpty()) vol.dir else File(vol.dir, rel.joinToString("/"))
        val base = vol.dir.canonicalFile
        val c = file.canonicalFile
        if (c != base && !c.path.startsWith(base.path + File.separator)) throw HttpError(403, "path refused")
        return Loc.In(vol, rel, file)
    }

    private fun href(l: Loc.In, dir: Boolean): String =
        "/" + encode(l.vol.name) + l.rel.joinToString("") { "/" + encode(it) } + if (dir) "/" else ""

    private fun children(d: File): List<File> =
        d.listFiles()?.filter { it.name != PARTIAL }?.sortedBy { it.name } ?: emptyList()

    private fun sharedHref(l: Loc.Shared, dir: Boolean): String =
        "/$SHARED/" + encode(l.share.name) + l.rel.joinToString("") { "/" + encode(it) } + if (dir) "/" else ""

    /** A shared folder's entries that a path can name (a provider could report odd names). */
    private fun safeChildren(es: List<Entry>): List<Entry> =
        es.filter { it.name.isNotEmpty() && it.name != "." && it.name != ".." && '/' !in it.name && '\u0000' !in it.name }
            .sortedBy { it.name }

    // ── methods ──────────────────────────────────────────────────────────────
    private fun propfind(r: Req, out: OutputStream) {
        val deep = (r.headers["depth"]?.trim() ?: "infinity") != "0"
        val loc = locate(r.target)
        val sb = StringBuilder("<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<D:multistatus xmlns:D=\"DAV:\">\n")
        when (loc) {
            is Loc.Root -> {
                val vols = volumes()
                entry(sb, "/", "", true, 0, System.currentTimeMillis(), vols.sumOf { it.free() }, vols.sumOf { it.used() })
                if (deep) for (v in vols) entry(sb, "/" + encode(v.name) + "/", v.name, true, 0, v.dir.lastModified(), v.free(), v.used())
                if (deep && shares().isNotEmpty()) entry(sb, "/$SHARED/", SHARED, true, 0, System.currentTimeMillis(), null, null)
            }
            is Loc.SharedRoot -> {
                entry(sb, "/$SHARED/", SHARED, true, 0, System.currentTimeMillis(), null, null)
                if (deep) for (s in shares()) {
                    val e = s.stat(emptyList()) ?: continue
                    entry(sb, "/$SHARED/" + encode(s.name) + "/", s.name, true, 0, e.mtime, null, null)
                }
            }
            is Loc.Shared -> {
                val e = loc.share.stat(loc.rel) ?: throw HttpError(404, "not found")
                val h = sharedHref(loc, e.dir)
                entry(sb, h, loc.rel.lastOrNull() ?: loc.share.name, e.dir, e.size, e.mtime, null, null)
                if (deep && e.dir) for (c in safeChildren(loc.share.list(loc.rel))) {
                    entry(sb, h + encode(c.name) + if (c.dir) "/" else "", c.name, c.dir, c.size, c.mtime, null, null)
                }
            }
            is Loc.In -> {
                val f = loc.file
                if (!f.exists()) throw HttpError(404, "not found")
                val h = href(loc, f.isDirectory)
                fileEntry(sb, h, loc.rel.lastOrNull() ?: loc.vol.name, f, loc.vol)
                if (deep && f.isDirectory) {
                    for (c in children(f)) fileEntry(sb, h + encode(c.name) + if (c.isDirectory) "/" else "", c.name, c, loc.vol)
                }
            }
        }
        sb.append("</D:multistatus>\n")
        reply(out, 207, sb.toString(), ok(r), ctype = "application/xml; charset=utf-8")
    }

    private fun fileEntry(sb: StringBuilder, href: String, name: String, f: File, v: Volume) {
        if (f.isDirectory) entry(sb, href, name, true, 0, f.lastModified(), v.free(), v.used())
        else entry(sb, href, name, false, f.length(), f.lastModified(), null, null)
    }

    private fun entry(sb: StringBuilder, href: String, name: String, dir: Boolean, size: Long, mtime: Long, free: Long?, used: Long?) {
        sb.append("<D:response><D:href>").append(xml(href)).append("</D:href><D:propstat><D:prop>")
        sb.append("<D:displayname>").append(xml(name)).append("</D:displayname>")
        if (dir) {
            sb.append("<D:resourcetype><D:collection/></D:resourcetype>")
        } else {
            sb.append("<D:resourcetype/><D:getcontentlength>").append(size).append("</D:getcontentlength>")
            sb.append("<D:getcontenttype>application/octet-stream</D:getcontenttype>")
            sb.append("<D:getetag>").append(xml(etag(size, mtime))).append("</D:getetag>")
        }
        sb.append("<D:getlastmodified>").append(httpDate(mtime)).append("</D:getlastmodified>")
        if (free != null) {
            sb.append("<D:quota-available-bytes>").append(free).append("</D:quota-available-bytes>")
            sb.append("<D:quota-used-bytes>").append(used).append("</D:quota-used-bytes>")
        }
        sb.append("</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>\n")
    }

    private fun get(r: Req, out: OutputStream, headOnly: Boolean) {
        val loc = locate(r.target)
        if (loc is Loc.Shared) return getShared(r, out, headOnly, loc)
        if (loc is Loc.Root || loc is Loc.SharedRoot || (loc as Loc.In).file.isDirectory) {
            val names = when (loc) {
                is Loc.In -> children(loc.file).map { it.name + if (it.isDirectory) "/" else "" }
                is Loc.SharedRoot -> shares().map { it.name + "/" }
                else -> volumes().map { it.name + "/" } + if (shares().isNotEmpty()) listOf("$SHARED/") else emptyList()
            }
            return reply(out, 200, names.joinToString("") { "$it\n" }, ok(r), headOnly = headOnly)
        }
        val f = loc.file
        if (!f.isFile) throw HttpError(404, "not found")
        val size = f.length()
        val mtime = f.lastModified()
        val hdrs = listOf("Accept-Ranges" to "bytes", "Last-Modified" to httpDate(mtime), "ETag" to etag(size, mtime),
            "Content-Type" to "application/octet-stream")
        sendRange(r, out, headOnly, size, hdrs) { from -> FileInputStream(f).also { it.channel.position(from) } }
    }

    private fun getShared(r: Req, out: OutputStream, headOnly: Boolean, loc: Loc.Shared) {
        val e = loc.share.stat(loc.rel) ?: throw HttpError(404, "not found")
        if (e.dir) {
            val names = safeChildren(loc.share.list(loc.rel)).map { it.name + if (it.dir) "/" else "" }
            return reply(out, 200, names.joinToString("") { "$it\n" }, ok(r), headOnly = headOnly)
        }
        val hdrs = listOf("Accept-Ranges" to "bytes", "Last-Modified" to httpDate(e.mtime), "ETag" to etag(e.size, e.mtime),
            "Content-Type" to "application/octet-stream")
        sendRange(r, out, headOnly, e.size, hdrs) { from -> loc.share.open(loc.rel, from) }
    }

    /** The whole file, or the one range asked for. */
    private fun sendRange(r: Req, out: OutputStream, headOnly: Boolean, size: Long, hdrs: List<Pair<String, String>>,
                          open: (Long) -> InputStream) {
        val rg = range(r.headers["range"], size)
        val keep = ok(r)
        when {
            rg == null -> sendStream(out, 200, open, 0, size, keep, headOnly, hdrs)
            rg[0] < 0 -> reply(out, 416, "range not satisfiable", keep, listOf("Content-Range" to "bytes */$size"))
            else -> sendStream(out, 206, open, rg[0], rg[1] - rg[0] + 1, keep, headOnly,
                hdrs + ("Content-Range" to "bytes ${rg[0]}-${rg[1]}/$size"))
        }
    }

    private fun put(r: Req, out: OutputStream) {
        val l = locate(r.target).also { readOnly(it) }
        val loc = l as? Loc.In ?: throw HttpError(405, "not a file")
        if (loc.rel.isEmpty()) throw HttpError(405, "not a file")
        val f = loc.file
        val vol = loc.vol
        if (f.isDirectory) throw HttpError(405, "a folder is there")
        if (f.parentFile?.isDirectory != true) throw HttpError(409, "no such folder")
        val len = r.body.length
        if (vol.free() <= 0L || (len ?: 0L) > vol.free()) throw full(vol)
        if (r.expectContinue) {
            out.write("HTTP/1.1 100 Continue\r\n\r\n".toByteArray(Charsets.ISO_8859_1)); out.flush(); r.continued = true
        }
        if (r.body is Chunked) chunkedPuts.incrementAndGet()
        val tmpDir = File(vol.dir, PARTIAL).apply { mkdirs() }
        val tmp = File(tmpDir, "put-" + hex(8))
        val existed = f.exists()
        try {
            FileOutputStream(tmp).use { o ->
                val buf = ByteArray(1 shl 18)
                var since = 0L
                while (true) {
                    val n = r.body.read(buf)
                    if (n < 0) break
                    o.write(buf, 0, n)
                    since += n
                    if (since >= CHECK_EVERY) {
                        since = 0
                        if (vol.dir.usableSpace < vol.reserve) throw full(vol)
                    }
                }
            }
            if (vol.dir.usableSpace < vol.reserve) throw full(vol)
            try {
                Files.move(tmp.toPath(), f.toPath(), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE)
            } catch (e: IOException) {
                throw HttpError(500, "couldn't put it in place: ${e.message}")
            }
        } catch (e: Throwable) {
            tmp.delete()
            throw e
        }
        reply(out, if (existed) 204 else 201, null, ok(r))
    }

    private fun delete(r: Req, out: OutputStream) {
        val loc = locate(r.target).also { readOnly(it) } as? Loc.In ?: throw HttpError(403, "the volumes themselves can't be deleted")
        if (loc.rel.isEmpty()) throw HttpError(403, "the volumes themselves can't be deleted")
        val f = loc.file
        if (!f.exists()) throw HttpError(404, "not found")
        if (!(if (f.isDirectory) f.deleteRecursively() else f.delete())) throw HttpError(500, "couldn't delete it all")
        reply(out, 204, null, ok(r))
    }

    private fun mkcol(r: Req, out: OutputStream) {
        val loc = locate(r.target).also { readOnly(it) }
        if (loc !is Loc.In || loc.rel.isEmpty()) throw HttpError(405, "already there")
        if (r.body is Chunked || (r.body.length ?: 0L) > 0L) throw HttpError(415, "MKCOL takes no body")
        if (loc.file.exists()) throw HttpError(405, "already there")
        if (loc.file.parentFile?.isDirectory != true) throw HttpError(409, "no such folder")
        if (!loc.file.mkdir()) throw HttpError(500, "couldn't make the folder")
        reply(out, 201, null, ok(r))
    }

    private fun moveOrCopy(r: Req, out: OutputStream, move: Boolean) {
        val src = locate(r.target).also { readOnly(it) } as? Loc.In ?: throw HttpError(403, "the top level can't be moved")
        if (src.rel.isEmpty()) throw HttpError(403, "a volume itself can't be moved")
        val dst = locate(r.headers["destination"] ?: throw HttpError(400, "no Destination")).also { readOnly(it) } as? Loc.In
            ?: throw HttpError(403, "not a place for files")
        if (dst.rel.isEmpty()) throw HttpError(403, "not a place for files")
        if (!src.file.exists()) throw HttpError(404, "not found")
        val sc = src.file.canonicalFile
        val dc = dst.file.canonicalFile
        if (dc == sc || dc.path.startsWith(sc.path + File.separator)) throw HttpError(403, "can't go into itself")
        if (dst.file.parentFile?.isDirectory != true) throw HttpError(409, "no such folder")
        val existed = dst.file.exists()
        if (existed && r.headers["overwrite"]?.trim()?.uppercase() == "F") throw HttpError(412, "already there")
        val sameVol = src.vol.name == dst.vol.name
        if ((!move || !sameVol) && src.file.isFile && src.file.length() > dst.vol.free()) throw full(dst.vol)
        try {
            if (existed && !(if (dst.file.isDirectory) dst.file.deleteRecursively() else dst.file.delete())) {
                throw HttpError(500, "couldn't replace what's there")
            }
            if (move && sameVol) {
                Files.move(src.file.toPath(), dst.file.toPath(), StandardCopyOption.ATOMIC_MOVE)
            } else {
                src.file.copyRecursively(dst.file, overwrite = false)
                if (move && !src.file.deleteRecursively()) throw HttpError(500, "copied, but couldn't remove the original")
            }
        } catch (e: IOException) {
            throw HttpError(500, e.message ?: "failed")
        }
        reply(out, if (existed) 204 else 201, null, ok(r))
    }

    private fun full(v: Volume) =
        HttpError(507, "not enough room: the phone keeps ${v.reserve / (1L shl 30)} GB of ${v.name} free for itself")

    // ── responses ────────────────────────────────────────────────────────────
    private fun reply(out: OutputStream, code: Int, text: String?, keep: Boolean,
                      extra: List<Pair<String, String>> = emptyList(),
                      ctype: String = "text/plain; charset=utf-8", headOnly: Boolean = false) {
        val body = if (code == 204) null else (text?.let { if (it.endsWith("\n")) it else "$it\n" } ?: "").toByteArray(Charsets.UTF_8)
        head(out, code, body?.size?.toLong(), keep, if (body != null && body.isNotEmpty()) extra + ("Content-Type" to ctype) else extra)
        if (body != null && !headOnly) out.write(body)
    }

    private fun sendStream(out: OutputStream, code: Int, open: (Long) -> InputStream, from: Long, len: Long, keep: Boolean,
                           headOnly: Boolean, hdrs: List<Pair<String, String>>) {
        head(out, code, len, keep, hdrs)
        if (headOnly) return
        open(from).use { inp ->
            val buf = ByteArray(1 shl 18)
            var left = len
            while (left > 0) {
                val n = inp.read(buf, 0, minOf(buf.size.toLong(), left).toInt())
                if (n < 0) throw EOFException("the file got shorter")
                out.write(buf, 0, n)
                left -= n
            }
        }
    }

    private fun head(out: OutputStream, code: Int, length: Long?, keep: Boolean, headers: List<Pair<String, String>>) {
        val sb = StringBuilder("HTTP/1.1 ").append(code).append(' ').append(REASONS[code] ?: "Status").append("\r\n")
        sb.append("Server: homelab-node\r\n")
        if (length != null) sb.append("Content-Length: ").append(length).append("\r\n")
        if (!keep) sb.append("Connection: close\r\n")
        for ((k, v) in headers) sb.append(k).append(": ").append(v).append("\r\n")
        sb.append("\r\n")
        out.write(sb.toString().toByteArray(Charsets.UTF_8))
    }

    companion object {
        const val PARTIAL = ".partial"
        const val SHARED = "shared"
        const val ALLOW = "OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL, MOVE, COPY"
        private const val CHECK_EVERY = 16L shl 20
        private val REASONS = mapOf(
            200 to "OK", 201 to "Created", 204 to "No Content", 206 to "Partial Content", 207 to "Multi-Status",
            400 to "Bad Request", 401 to "Unauthorized", 403 to "Forbidden", 404 to "Not Found",
            405 to "Method Not Allowed", 409 to "Conflict", 412 to "Precondition Failed",
            415 to "Unsupported Media Type", 416 to "Range Not Satisfiable", 500 to "Internal Server Error",
            501 to "Not Implemented", 503 to "Service Unavailable", 507 to "Insufficient Storage")
        private val DATE = DateTimeFormatter.ofPattern("EEE, dd MMM yyyy HH:mm:ss 'GMT'", Locale.US).withZone(ZoneOffset.UTC)
        private val rnd = SecureRandom()

        fun httpDate(ms: Long): String = DATE.format(Instant.ofEpochMilli(ms))
        fun etag(size: Long, mtime: Long) = "\"${size.toString(16)}-${mtime.toString(16)}\""

        fun hex(n: Int): String {
            val b = ByteArray(n).also { rnd.nextBytes(it) }
            return b.joinToString("") { "%02x".format(it.toInt() and 0xff) }
        }

        /** The token, as `Bearer <token>` or Basic with the token as the password. Compared in constant time. */
        fun authorized(h: String?, tok: String): Boolean {
            if (h == null || tok.isEmpty()) return false
            val given = when {
                h.startsWith("Bearer ", true) -> h.substring(7).trim()
                h.startsWith("Basic ", true) -> try {
                    String(Base64.getDecoder().decode(h.substring(6).trim()), Charsets.UTF_8).substringAfter(':', "")
                } catch (e: IllegalArgumentException) {
                    return false
                }
                else -> return false
            }
            return MessageDigest.isEqual(given.toByteArray(Charsets.UTF_8), tok.toByteArray(Charsets.UTF_8))
        }

        /** 10/8, 172.16/12, 192.168/16, 127/8, 169.254/16; IPv6 loopback, link-local and ULA (fc00::/7). */
        fun lanPeer(a: InetAddress): Boolean {
            val b = a.address
            if (b.size == 4) return v4lan(b)
            if ((0..9).all { b[it] == 0.toByte() } && b[10] == 0xff.toByte() && b[11] == 0xff.toByte()) {
                return v4lan(b.copyOfRange(12, 16))
            }
            return a.isLoopbackAddress || a.isLinkLocalAddress || (b[0].toInt() and 0xfe) == 0xfc
        }

        private fun v4lan(b: ByteArray): Boolean {
            val x = b[0].toInt() and 0xff
            val y = b[1].toInt() and 0xff
            return x == 10 || x == 127 || (x == 172 && y in 16..31) || (x == 192 && y == 168) || (x == 169 && y == 254)
        }

        /** Wi-Fi or ethernet only: a carrier can hand out 10.x addresses too, so mobile data (rmnet…) is refused. */
        fun lanIface(name: String?, peer: InetAddress): Boolean = when {
            peer.isLoopbackAddress -> true
            name == null -> false
            else -> listOf("wlan", "swlan", "eth").any { name.startsWith(it) }
        }

        /** One range of `bytes=a-b`, `a-` or `-n`: [start, end]; [-1, -1] when unsatisfiable; null for the whole file. */
        fun range(h: String?, size: Long): LongArray? {
            if (h == null || !h.trim().startsWith("bytes=")) return null
            val spec = h.trim().substring(6).trim()
            if (',' in spec || '-' !in spec) return null
            val unsat = longArrayOf(-1, -1)
            if (spec.startsWith("-")) {
                val n = spec.substring(1).toLongOrNull() ?: return null
                if (n <= 0 || size == 0L) return unsat
                return longArrayOf(maxOf(0, size - n), size - 1)
            }
            val a = spec.substringBefore('-').toLongOrNull() ?: return null
            val bs = spec.substringAfter('-')
            val b = if (bs.isEmpty()) size - 1 else bs.toLongOrNull() ?: return null
            if (a < 0 || b < a) return null
            if (a >= size) return unsat
            return longArrayOf(a, minOf(b, size - 1))
        }

        fun encode(s: String): String {
            val sb = StringBuilder()
            for (byte in s.toByteArray(Charsets.UTF_8)) {
                val c = byte.toInt() and 0xff
                if (c in 'a'.code..'z'.code || c in 'A'.code..'Z'.code || c in '0'.code..'9'.code ||
                    c == '-'.code || c == '.'.code || c == '_'.code || c == '~'.code) sb.append(c.toChar())
                else sb.append('%').append(HEX[c shr 4]).append(HEX[c and 15])
            }
            return sb.toString()
        }

        /** Strict percent-decoding of one path segment (the request line is read as Latin-1, a char per byte). */
        fun decode(s: String): String {
            val b = ByteArrayOutputStream()
            var i = 0
            while (i < s.length) {
                val c = s[i]
                if (c == '%') {
                    if (i + 2 >= s.length) throw HttpError(400, "bad escape")
                    val hi = Character.digit(s[i + 1], 16)
                    val lo = Character.digit(s[i + 2], 16)
                    if (hi < 0 || lo < 0) throw HttpError(400, "bad escape")
                    b.write(hi * 16 + lo)
                    i += 3
                } else {
                    b.write(c.code and 0xff)
                    i++
                }
            }
            val dec = Charsets.UTF_8.newDecoder()
                .onMalformedInput(CodingErrorAction.REPORT).onUnmappableCharacter(CodingErrorAction.REPORT)
            return try {
                dec.decode(ByteBuffer.wrap(b.toByteArray())).toString()
            } catch (e: CharacterCodingException) {
                throw HttpError(400, "bad UTF-8 in the path")
            }
        }

        fun xml(s: String): String {
            val sb = StringBuilder()
            for (c in s) when {
                c == '&' -> sb.append("&amp;")
                c == '<' -> sb.append("&lt;")
                c == '>' -> sb.append("&gt;")
                c == '"' -> sb.append("&quot;")
                c < ' ' && c != '\t' -> sb.append('?')
                else -> sb.append(c)
            }
            return sb.toString()
        }

        private const val HEX = "0123456789ABCDEF"
    }
}

/** One request: its line, headers and a body stream that stops where the body does. */
internal class Req(val method: String, val target: String, val headers: Map<String, String>, val body: Body, var keep: Boolean) {
    var continued = false
    val expectContinue: Boolean get() = headers["expect"]?.equals("100-continue", true) == true

    companion object {
        fun read(inp: InputStream): Req? {
            var line = readLine(inp, 8192) ?: return null
            while (line.isEmpty()) line = readLine(inp, 8192) ?: return null
            val parts = line.split(' ')
            if (parts.size != 3 || !parts[2].startsWith("HTTP/1.")) throw HttpError(400, "bad request line")
            val headers = HashMap<String, String>()
            var total = 0
            while (true) {
                val h = readLine(inp, 8192) ?: throw EOFException()
                if (h.isEmpty()) break
                total += h.length
                if (total > 16384 || headers.size > 100) throw HttpError(400, "headers too large")
                val i = h.indexOf(':')
                if (i <= 0) throw HttpError(400, "bad header")
                val k = h.substring(0, i).trim().lowercase()
                val v = h.substring(i + 1).trim()
                headers[k] = headers[k]?.let { "$it, $v" } ?: v
            }
            val te = headers["transfer-encoding"]
            val cl = headers["content-length"]
            val body = when {
                te != null -> if (te.trim().equals("chunked", true)) Chunked(inp) else throw HttpError(501, "unsupported transfer encoding")
                cl != null -> Fixed(inp, cl.toLongOrNull()?.takeIf { it >= 0 } ?: throw HttpError(400, "bad Content-Length"))
                else -> Fixed(inp, 0)
            }
            val conn = headers["connection"]?.lowercase() ?: ""
            val keep = if (parts[2] == "HTTP/1.0") "keep-alive" in conn else "close" !in conn
            return Req(parts[0], parts[1], headers, body, keep)
        }
    }
}

/** A line up to LF (CR dropped), read as Latin-1. Null at a clean end of stream. */
internal fun readLine(inp: InputStream, max: Int): String? {
    val sb = StringBuilder()
    while (true) {
        val c = inp.read()
        if (c < 0) {
            if (sb.isEmpty()) return null
            throw EOFException()
        }
        if (c == '\n'.code) {
            if (sb.isNotEmpty() && sb[sb.length - 1] == '\r') sb.setLength(sb.length - 1)
            return sb.toString()
        }
        if (sb.length >= max) throw HttpError(400, "line too long")
        sb.append(c.toChar())
    }
}

internal abstract class Body : InputStream() {
    abstract val finished: Boolean
    open val length: Long? get() = null

    override fun read(): Int {
        val b = ByteArray(1)
        return if (read(b, 0, 1) < 0) -1 else b[0].toInt() and 0xff
    }

    /** Reads what's left, up to about max bytes; true when the whole body has been read. */
    fun drain(max: Long): Boolean {
        val buf = ByteArray(8192)
        var n = 0L
        while (!finished && n <= max) {
            val r = read(buf)
            if (r < 0) break
            n += r
        }
        return finished
    }
}

internal class Fixed(private val inp: InputStream, private val len: Long) : Body() {
    private var left = len
    override val length: Long get() = len
    override val finished: Boolean get() = left == 0L

    override fun read(b: ByteArray, off: Int, n: Int): Int {
        if (left == 0L) return -1
        val r = inp.read(b, off, minOf(n.toLong(), left).toInt())
        if (r < 0) throw EOFException("the body ended early")
        left -= r
        return r
    }
}

internal class Chunked(private val inp: InputStream) : Body() {
    private var left = 0L
    private var done = false
    override val finished: Boolean get() = done

    override fun read(b: ByteArray, off: Int, n: Int): Int {
        if (done) return -1
        if (left == 0L) {
            val line = readLine(inp, 1024) ?: throw EOFException()
            val size = line.substringBefore(';').trim().toLongOrNull(16)?.takeIf { it >= 0 } ?: throw HttpError(400, "bad chunk")
            if (size == 0L) {
                while (true) {
                    val t = readLine(inp, 8192) ?: throw EOFException()
                    if (t.isEmpty()) break
                }
                done = true
                return -1
            }
            left = size
        }
        val r = inp.read(b, off, minOf(n.toLong(), left).toInt())
        if (r < 0) throw EOFException()
        left -= r
        if (left == 0L) {
            val crlf = readLine(inp, 2) ?: throw EOFException()
            if (crlf.isNotEmpty()) throw HttpError(400, "bad chunk")
        }
        return r
    }
}
