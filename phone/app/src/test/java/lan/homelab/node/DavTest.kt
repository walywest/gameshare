package lan.homelab.node

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.net.InetAddress
import java.nio.file.Files
import java.util.Base64

/** Dav over raw request bytes: what rclone's webdav backend sends, and what an attacker on the LAN might. */
class DavTest {
    private lateinit var root: File
    private lateinit var internal: File
    private var token: String? = "s3cret-token"
    private var reserve = 0L
    private lateinit var dav: Dav
    private val lan = InetAddress.getByName("192.168.1.11")

    class Resp(val code: Int, val headers: Map<String, String>, val body: ByteArray) {
        val text get() = String(body, Charsets.UTF_8)
    }

    @Before
    fun setUp() {
        root = Files.createTempDirectory("dav").toFile()
        internal = File(root, "internal").apply { mkdirs() }
        File(root, "secret.txt").writeText("not lent")
        dav = Dav({ listOf(Volume("internal", internal, reserve)) }, { token })
    }

    private fun send(raw: ByteArray, peer: InetAddress = lan, iface: String? = "wlan0", noBody: Boolean = false): List<Resp> {
        val out = ByteArrayOutputStream()
        dav.session(ByteArrayInputStream(raw), out, peer, iface)
        val b = out.toByteArray()
        val res = ArrayList<Resp>()
        var i = 0
        while (i < b.size) {
            val end = String(b, i, b.size - i, Charsets.ISO_8859_1).indexOf("\r\n\r\n")
            val lines = String(b, i, end, Charsets.ISO_8859_1).split("\r\n")
            val h = lines.drop(1).associate { it.substringBefore(':').lowercase() to it.substringAfter(':').trim() }
            i += end + 4
            val code = lines[0].split(' ')[1].toInt()
            if (code == 100) continue
            val n = if (noBody) 0 else h["content-length"]?.toInt() ?: 0
            res += Resp(code, h, b.copyOfRange(i, i + n))
            i += n
        }
        return res
    }

    private fun req(method: String, path: String, headers: Map<String, String> = emptyMap(), body: ByteArray = ByteArray(0),
                    auth: String? = "Bearer s3cret-token", peer: InetAddress = lan, iface: String? = "wlan0"): Resp {
        val sb = StringBuilder("$method $path HTTP/1.1\r\nHost: phone\r\n")
        if (auth != null) sb.append("Authorization: $auth\r\n")
        for ((k, v) in headers) sb.append("$k: $v\r\n")
        if (body.isNotEmpty() && "Transfer-Encoding" !in headers) sb.append("Content-Length: ${body.size}\r\n")
        sb.append("Connection: close\r\n\r\n")
        return send(sb.toString().toByteArray(Charsets.ISO_8859_1) + body, peer, iface, method == "HEAD").single()
    }

    @Test
    fun auth() {
        assertEquals(401, req("PROPFIND", "/", auth = null).code)
        assertTrue(req("GET", "/", auth = null).headers["www-authenticate"]!!.startsWith("Basic"))
        assertEquals(401, req("PROPFIND", "/", auth = "Bearer wrong").code)
        assertEquals(401, req("PROPFIND", "/", auth = "Bearer s3cret-token-and-more").code)
        assertEquals(207, req("PROPFIND", "/", mapOf("Depth" to "0")).code)
        val basic = "Basic " + Base64.getEncoder().encodeToString("homelab:s3cret-token".toByteArray())
        assertEquals(200, req("GET", "/", auth = basic).code)
        assertEquals(401, req("GET", "/", auth = "Basic " + Base64.getEncoder().encodeToString("homelab:nope".toByteArray())).code)
        token = null  // not paired yet
        assertEquals(503, req("GET", "/").code)
    }

    @Test
    fun lanOnly() {
        assertEquals(403, req("GET", "/", peer = InetAddress.getByName("8.8.8.8")).code)
        assertEquals(403, req("GET", "/", peer = InetAddress.getByName("100.64.0.1")).code)
        assertEquals(403, req("GET", "/", iface = "rmnet_data0").code)  // a carrier's 10.x on mobile data
        assertEquals(403, req("GET", "/", iface = null).code)
        assertEquals(200, req("GET", "/", peer = InetAddress.getByName("10.0.0.5")).code)
        assertEquals(200, req("GET", "/", peer = InetAddress.getByName("fe80::1"), iface = "wlan0").code)
        assertTrue(Dav.lanPeer(InetAddress.getByName("fd00::5")))
        assertFalse(Dav.lanPeer(InetAddress.getByName("2001:db8::1")))
        assertFalse(Dav.lanPeer(InetAddress.getByName("172.32.0.1")))
    }

    @Test
    fun traversalRefused() {
        File(internal, "ok.txt").writeText("ok")
        assertEquals(200, req("GET", "/internal/ok.txt").code)
        for (p in listOf("/internal/../secret.txt", "/internal/%2e%2e/secret.txt", "/internal/%2E%2E/secret.txt",
                         "/internal/..%2fsecret.txt", "/internal/a%5c..%5c..%5csecret.txt", "/internal/x%00",
                         "/internal/.partial/x", "/internal/%zz", "/internal/%c3%28")) {
            val r = req("GET", p)
            assertTrue("$p -> ${r.code}", r.code == 400 || r.code == 403)
            assertFalse(p, r.text.contains("not lent"))
        }
        assertEquals(404, req("GET", "/elsewhere/secret.txt").code)
        assertEquals(403, req("DELETE", "/internal").code)
        assertTrue(internal.isDirectory)
        assertEquals(403, req("MOVE", "/internal/ok.txt", mapOf("Destination" to "/internal/../moved.txt")).code)
        assertTrue(File(internal, "ok.txt").isFile)
    }

    @Test
    fun range() {
        val data = ByteArray(100) { it.toByte() }
        File(internal, "f.bin").writeBytes(data)
        val full = req("GET", "/internal/f.bin")
        assertEquals(200, full.code)
        assertArrayEquals(data, full.body)
        val r = req("GET", "/internal/f.bin", mapOf("Range" to "bytes=10-19"))
        assertEquals(206, r.code)
        assertEquals("bytes 10-19/100", r.headers["content-range"])
        assertArrayEquals(data.copyOfRange(10, 20), r.body)
        assertArrayEquals(data.copyOfRange(95, 100), req("GET", "/internal/f.bin", mapOf("Range" to "bytes=-5")).body)
        assertArrayEquals(data.copyOfRange(90, 100), req("GET", "/internal/f.bin", mapOf("Range" to "bytes=90-")).body)
        assertArrayEquals(data.copyOfRange(98, 100), req("GET", "/internal/f.bin", mapOf("Range" to "bytes=98-500")).body)
        val bad = req("GET", "/internal/f.bin", mapOf("Range" to "bytes=200-300"))
        assertEquals(416, bad.code)
        assertEquals("bytes */100", bad.headers["content-range"])
        val head = req("HEAD", "/internal/f.bin")
        assertEquals("100", head.headers["content-length"])
    }

    @Test
    fun propfind() {
        File(internal, "a b ü.txt").writeText("12345")
        File(internal, "sub").mkdir()
        File(internal, ".partial").mkdir()
        val d0 = req("PROPFIND", "/internal/", mapOf("Depth" to "0"))
        assertEquals(207, d0.code)
        assertEquals(1, Regex("<D:response>").findAll(d0.text).count())
        assertTrue(d0.text.contains("<D:collection/>"))
        assertTrue(d0.text.contains("<D:quota-available-bytes>"))
        val d1 = req("PROPFIND", "/internal/", mapOf("Depth" to "1"))
        assertEquals(3, Regex("<D:response>").findAll(d1.text).count())
        assertTrue(d1.text, d1.text.contains("<D:href>/internal/a%20b%20%C3%BC.txt</D:href>"))
        assertTrue(d1.text.contains("<D:getcontentlength>5</D:getcontentlength>"))
        assertTrue(d1.text.contains("<D:href>/internal/sub/</D:href>"))
        assertFalse(d1.text.contains(".partial"))
        assertTrue(Regex("<D:getlastmodified>\\w{3}, \\d{2} \\w{3} \\d{4} \\d{2}:\\d{2}:\\d{2} GMT</D:getlastmodified>").containsMatchIn(d1.text))
        val top = req("PROPFIND", "/", mapOf("Depth" to "1"))
        assertTrue(top.text.contains("<D:href>/internal/</D:href>"))
        assertEquals(404, req("PROPFIND", "/internal/nope", mapOf("Depth" to "0")).code)
    }

    @Test
    fun putWithLength() {
        val data = ByteArray(300_000) { (it * 7).toByte() }
        assertEquals(201, req("PUT", "/internal/x.bin", body = data).code)
        assertArrayEquals(data, File(internal, "x.bin").readBytes())
        assertEquals(204, req("PUT", "/internal/x.bin", body = "new".toByteArray()).code)
        assertEquals("new", File(internal, "x.bin").readText())
        assertEquals(409, req("PUT", "/internal/no/such/x.bin", body = data).code)
        assertTrue(File(internal, ".partial").listFiles()!!.isEmpty())
    }

    @Test
    fun putChunked() {  // rclone rcat streams this way
        val data = ByteArray(1_000_003) { (it % 251).toByte() }
        val body = ByteArrayOutputStream()
        var i = 0
        while (i < data.size) {
            val n = minOf(65_536 + i % 7, data.size - i)
            body.write("${n.toString(16)};ext=1\r\n".toByteArray()); body.write(data, i, n); body.write("\r\n".toByteArray())
            i += n
        }
        body.write("0\r\nX-Trailer: y\r\n\r\n".toByteArray())
        val r = req("PUT", "/internal/stream.bin", mapOf("Transfer-Encoding" to "chunked"), body.toByteArray())
        assertEquals(201, r.code)
        assertArrayEquals(data, File(internal, "stream.bin").readBytes())
        assertEquals(1, dav.chunkedPuts.get())
        // a stream cut short leaves nothing behind
        val cut = "PUT /internal/cut.bin HTTP/1.1\r\nAuthorization: Bearer s3cret-token\r\nTransfer-Encoding: chunked\r\n\r\n10\r\nonly-part".toByteArray()
        assertTrue(send(cut).isEmpty())
        assertFalse(File(internal, "cut.bin").exists())
        assertTrue(File(internal, ".partial").listFiles()!!.isEmpty())
    }

    @Test
    fun reserveRefusesUploads() {
        reserve = internal.usableSpace + (1L shl 30)  // more than is free: nothing can be lent
        assertEquals(507, req("PUT", "/internal/a.bin", body = ByteArray(10)).code)
        assertEquals(507, req("PUT", "/internal/b.bin", mapOf("Transfer-Encoding" to "chunked"), "3\r\nabc\r\n0\r\n\r\n".toByteArray()).code)
        assertFalse(File(internal, "a.bin").exists())
        assertFalse(File(internal, "b.bin").exists())
        assertTrue(req("PROPFIND", "/", mapOf("Depth" to "0")).text.contains("<D:quota-available-bytes>0</D:quota-available-bytes>"))
    }

    /** A picked folder, as the phone's folder picker would give it, backed by a plain folder. */
    class DirShare(override val name: String, private val dir: File) : Share {
        private fun f(rel: List<String>) = if (rel.isEmpty()) dir else File(dir, rel.joinToString("/"))
        private fun e(x: File) = Entry(x.name, x.isDirectory, if (x.isFile) x.length() else 0, x.lastModified())
        override fun stat(rel: List<String>) = f(rel).takeIf { it.exists() }?.let { e(it) }
        override fun list(rel: List<String>) = f(rel).listFiles()?.map { e(it) } ?: emptyList()
        override fun open(rel: List<String>, from: Long) = f(rel).inputStream().also { it.skip(from) }
    }

    @Test
    fun sharedFolders() {
        val dcim = File(root, "DCIM").apply { mkdirs() }
        File(dcim, "Camera").mkdir()
        val data = ByteArray(1000) { (it * 3).toByte() }
        File(dcim, "Camera/a b.jpg").writeBytes(data)
        dav = Dav({ listOf(Volume("internal", internal, reserve)) }, { token }, { listOf(DirShare("DCIM", dcim)) })

        val top = req("PROPFIND", "/", mapOf("Depth" to "1"))
        assertTrue(top.text, top.text.contains("<D:href>/shared/</D:href>"))
        assertTrue(req("GET", "/").text.contains("shared/"))
        val sh = req("PROPFIND", "/shared/", mapOf("Depth" to "1"))
        assertEquals(207, sh.code)
        assertTrue(sh.text.contains("<D:href>/shared/DCIM/</D:href>"))
        val cam = req("PROPFIND", "/shared/DCIM/Camera/", mapOf("Depth" to "1"))
        assertTrue(cam.text, cam.text.contains("<D:href>/shared/DCIM/Camera/a%20b.jpg</D:href>"))
        assertTrue(cam.text.contains("<D:getcontentlength>1000</D:getcontentlength>"))
        assertEquals(1, Regex("<D:getcontentlength>").findAll(req("PROPFIND", "/shared/DCIM/Camera/a%20b.jpg", mapOf("Depth" to "1")).text).count())

        assertArrayEquals(data, req("GET", "/shared/DCIM/Camera/a%20b.jpg").body)
        val r = req("GET", "/shared/DCIM/Camera/a%20b.jpg", mapOf("Range" to "bytes=100-199"))
        assertEquals(206, r.code)
        assertEquals("bytes 100-199/1000", r.headers["content-range"])
        assertArrayEquals(data.copyOfRange(100, 200), r.body)
        assertEquals("1000", req("HEAD", "/shared/DCIM/Camera/a%20b.jpg").headers["content-length"])
        assertEquals("a b.jpg\n", req("GET", "/shared/DCIM/Camera/").text)
        assertEquals(404, req("GET", "/shared/DCIM/nope.jpg").code)
        assertEquals(404, req("GET", "/shared/Other/x").code)

        // read-only: nothing in there changes, and nothing moves out of it or into it
        assertEquals(403, req("PUT", "/shared/DCIM/Camera/new.jpg", body = "x".toByteArray()).code)
        assertEquals(403, req("PUT", "/shared/DCIM/Camera/a%20b.jpg", body = "x".toByteArray()).code)
        assertEquals(403, req("DELETE", "/shared/DCIM/Camera/a%20b.jpg").code)
        assertEquals(403, req("DELETE", "/shared/DCIM").code)
        assertEquals(403, req("MKCOL", "/shared/DCIM/new").code)
        assertEquals(403, req("MOVE", "/shared/DCIM/Camera/a%20b.jpg", mapOf("Destination" to "/internal/a.jpg")).code)
        assertEquals(403, req("COPY", "/shared/DCIM/Camera/a%20b.jpg", mapOf("Destination" to "/internal/a.jpg")).code)
        File(internal, "x.txt").writeText("x")
        assertEquals(403, req("MOVE", "/internal/x.txt", mapOf("Destination" to "/shared/DCIM/x.txt")).code)
        assertArrayEquals(data, File(dcim, "Camera/a b.jpg").readBytes())
        assertEquals(listOf("Camera"), dcim.list()!!.toList())
        assertTrue(File(internal, "x.txt").isFile)

        // nothing outside the picked folder
        for (p in listOf("/shared/DCIM/../../secret.txt", "/shared/DCIM/%2e%2e/secret.txt", "/shared/DCIM/..%2f..%2fsecret.txt")) {
            val x = req("GET", p)
            assertTrue("$p -> ${x.code}", x.code == 400 || x.code == 403)
            assertFalse(x.text.contains("not lent"))
        }
    }

    @Test
    fun foldersMovesAndKeepAlive() {
        assertEquals(201, req("MKCOL", "/internal/d").code)
        assertEquals(405, req("MKCOL", "/internal/d").code)
        assertEquals(409, req("MKCOL", "/internal/x/y").code)
        File(internal, "d/f.txt").writeText("hi")
        assertEquals(201, req("COPY", "/internal/d/f.txt", mapOf("Destination" to "http://phone:8800/internal/g.txt")).code)
        assertEquals(412, req("MOVE", "/internal/d/f.txt", mapOf("Destination" to "/internal/g.txt", "Overwrite" to "F")).code)
        assertEquals(204, req("MOVE", "/internal/d/f.txt", mapOf("Destination" to "/internal/g.txt")).code)
        assertEquals("hi", File(internal, "g.txt").readText())
        assertEquals(204, req("DELETE", "/internal/d").code)
        assertFalse(File(internal, "d").exists())
        // two requests on one connection
        val two = ("OPTIONS / HTTP/1.1\r\nAuthorization: Bearer s3cret-token\r\n\r\n" +
                   "GET /internal/g.txt HTTP/1.1\r\nAuthorization: Bearer s3cret-token\r\nConnection: close\r\n\r\n").toByteArray()
        val rs = send(two)
        assertEquals(listOf(200, 200), rs.map { it.code })
        assertEquals("1", rs[0].headers["dav"])
        assertEquals("hi", rs[1].text)
    }
}
