package lan.homelab.node

import java.io.IOException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

/** Accepts connections for Dav: at most 16 at once, 60 s idle timeout. */
class DavServer(private val dav: Dav, port: Int, bind: InetAddress? = null) {
    private val ss = ServerSocket().apply {
        reuseAddress = true
        bind(InetSocketAddress(bind, port))
    }
    private val pool = ThreadPoolExecutor(1, 16, 30, TimeUnit.SECONDS, SynchronousQueue())
    val port: Int get() = ss.localPort

    fun start() {
        thread(isDaemon = true, name = "dav-accept") {
            while (!ss.isClosed) {
                val s = try { ss.accept() } catch (e: IOException) { break }
                try {
                    pool.execute { session(s) }
                } catch (e: RejectedExecutionException) {
                    s.close()
                }
            }
        }
    }

    private fun session(s: Socket) {
        s.use {
            try {
                it.soTimeout = 60_000
                it.tcpNoDelay = true
                val iface = try { NetworkInterface.getByInetAddress(it.localAddress)?.name } catch (e: Exception) { null }
                dav.session(it.getInputStream(), it.getOutputStream(), it.inetAddress, iface)
            } catch (e: IOException) {
                // the peer went away
            }
        }
    }

    fun stop() {
        try { ss.close() } catch (e: IOException) { }
        pool.shutdownNow()
    }
}
