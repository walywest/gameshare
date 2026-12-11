package lan.homelab.node

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import java.io.IOException
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/** Runs while the phone lends its storage: the WebDAV server on PORT, a check-in every 60 s,
 *  a partial wake lock and a Wi-Fi lock so the homelab can reach it with the screen off. */
class NodeService : Service() {
    private var server: DavServer? = null
    private var wake: PowerManager.WakeLock? = null
    private var wifi: WifiManager.WifiLock? = null
    private val tick = Executors.newSingleThreadScheduledExecutor()

    override fun onBind(i: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        getSystemService(NotificationManager::class.java)
            .createNotificationChannel(NotificationChannel(CHANNEL, "Lending storage", NotificationManager.IMPORTANCE_LOW))
        val n = notification("Lending storage to the homelab", "Starting…")
        if (Build.VERSION.SDK_INT >= 34) startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        else startForeground(1, n)
        wake = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "homelab:node").apply { setReferenceCounted(false); acquire() }
        @Suppress("DEPRECATION")
        wifi = getSystemService(WifiManager::class.java)
            .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "homelab:node").apply { setReferenceCounted(false); acquire() }
        val p = Prefs(this)
        val dav = Dav({ volumes(this) }, { p.token }, { Shares.list(this) })
        dav.cleanPartials()
        server = try {
            DavServer(dav, PORT).also { it.start() }
        } catch (e: IOException) {
            p.status = "Can't listen on port $PORT: ${e.message}"
            null
        }
        running = true
        tick.scheduleWithFixedDelay({ checkin() }, 0, 60, TimeUnit.SECONDS)
    }

    override fun onStartCommand(i: Intent?, flags: Int, startId: Int): Int {
        if (i?.action == ACTION_CHECKIN) tick.execute { checkin() }
        return START_STICKY
    }

    private fun checkin() {
        try {
            val s = hello(this)
            Prefs(this).status = s
            val free = volumes(this).sumOf { it.free() }
            getSystemService(NotificationManager::class.java).notify(1, notification("Lending ${gb(free)} to the homelab", s))
        } catch (e: Throwable) {
            Prefs(this).status = "Check-in failed: $e"
        }
        try {
            Updater.maybeCheck(this)
        } catch (e: Throwable) {
            Prefs(this).status = "Update check failed: $e"
        }
    }

    override fun onDestroy() {
        running = false
        tick.shutdownNow()
        server?.stop()
        wake?.release()
        wifi?.release()
        super.onDestroy()
    }

    private fun notification(title: String, text: String): Notification =
        Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle(title)
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE))
            .build()

    companion object {
        const val CHANNEL = "node"
        const val ACTION_CHECKIN = "lan.homelab.node.CHECKIN"
        @Volatile var running = false
    }
}

/** Starts the service at boot, and again after an update (Android stops the app to replace it). An update the app
 *  installed itself happened while the service ran, so it comes back even with "start at boot" off. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(c: Context, i: Intent) {
        val p = Prefs(c)
        val start = when (i.action) {
            Intent.ACTION_BOOT_COMPLETED -> p.boot
            Intent.ACTION_MY_PACKAGE_REPLACED -> p.boot || p.updateTried == Updater.installed(c)
            else -> false
        }
        if (start) c.startForegroundService(Intent(c, NodeService::class.java))
    }
}
