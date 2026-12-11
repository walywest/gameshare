package lan.homelab.node

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/**
 * Updates itself from the homelab. `<share>/Phone/homelab-node.json` ({versionCode, versionName, sha256, size},
 * written by publish.sh) says which version is there. A newer one is downloaded (homelab-node.apk next to it),
 * checked against that hash, its package name and version, and installed with PackageInstaller without a tap:
 * an app updating itself with UPDATE_PACKAGES_WITHOUT_USER_ACTION (Android 12+). Android takes it only when it's
 * signed with the same key, so nothing else can be slipped in this way. If Android still wants a tap, a
 * notification asks for it. After the update, BootReceiver starts the service again (MY_PACKAGE_REPLACED).
 */
object Updater {
    private const val EVERY_MS = 5 * 60_000L     // how often to look
    private const val RETRY_MS = 15 * 60_000L    // a failed version is tried again after this
    private const val MAX_APK = 64L shl 20
    private val SHA = Regex("^[0-9a-f]{64}$")
    @Volatile private var lastLook = 0L

    /** Called from each check-in; looks every EVERY_MS. */
    fun maybeCheck(ctx: Context) {
        val now = System.currentTimeMillis()
        if (now - lastLook < EVERY_MS) return
        lastLook = now
        check(ctx)
    }

    fun installed(ctx: Context): Long = ctx.packageManager.getPackageInfo(ctx.packageName, 0).longVersionCode

    fun check(ctx: Context) {
        val p = Prefs(ctx)
        val master = p.master
        if (!MASTER_RE.matches(master)) return
        val j = try {
            JSONObject(get("http://$master/dl?path=Phone/homelab-node.json") ?: return)
        } catch (e: Exception) {
            return  // the homelab is away, or has no update file
        }
        val code = j.optLong("versionCode", -1)
        val sha = j.optString("sha256").lowercase()
        val size = j.optLong("size", -1)
        val name = j.optString("versionName").ifEmpty { code.toString() }
        if (code <= installed(ctx) || !SHA.matches(sha) || size !in 1..MAX_APK) return
        if (p.updateTried == code && System.currentTimeMillis() - p.updateAt < RETRY_MS) return
        p.updateTried = code
        p.updateAt = System.currentTimeMillis()
        val apk = File(ctx.cacheDir, "update.apk")
        try {
            download("http://$master/dl?path=Phone/homelab-node.apk", apk, size, sha)
            val info = ctx.packageManager.getPackageArchiveInfo(apk.path, 0) ?: throw IOException("not an APK")
            if (info.packageName != ctx.packageName || info.longVersionCode != code) {
                throw IOException("the APK isn't version $name of this app")
            }
            p.status = "Installing update $name…"
            install(ctx, apk)
        } catch (e: Exception) {
            p.status = "Update to $name failed: ${e.message}"
        } finally {
            apk.delete()
        }
    }

    private fun get(url: String): String? {
        val c = URL(url).openConnection() as HttpURLConnection
        return try {
            c.connectTimeout = 10_000
            c.readTimeout = 15_000
            if (c.responseCode != 200) return null
            val b = ByteArrayOutputStream()
            c.inputStream.use { inp ->
                val buf = ByteArray(8192)
                while (b.size() < 64 * 1024) {
                    val r = inp.read(buf)
                    if (r < 0) break
                    b.write(buf, 0, r)
                }
            }
            b.toString("UTF-8")
        } finally {
            c.disconnect()
        }
    }

    private fun download(url: String, to: File, size: Long, sha: String) {
        val c = URL(url).openConnection() as HttpURLConnection
        try {
            c.connectTimeout = 10_000
            c.readTimeout = 30_000
            if (c.responseCode != 200) throw IOException("HTTP ${c.responseCode}")
            val md = MessageDigest.getInstance("SHA-256")
            var n = 0L
            c.inputStream.use { inp ->
                to.outputStream().use { out ->
                    val buf = ByteArray(1 shl 16)
                    while (true) {
                        val r = inp.read(buf)
                        if (r < 0) break
                        n += r
                        if (n > size) throw IOException("bigger than announced")
                        md.update(buf, 0, r)
                        out.write(buf, 0, r)
                    }
                }
            }
            val got = md.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
            if (n != size || got != sha) throw IOException("the download doesn't match its hash (the homelab may be mid-publish)")
        } finally {
            c.disconnect()
        }
    }

    private fun install(ctx: Context, apk: File) {
        val pi = ctx.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(ctx.packageName)
            setSize(apk.length())
            if (Build.VERSION.SDK_INT >= 31) setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        }
        val id = pi.createSession(params)
        try {
            pi.openSession(id).use { s ->
                s.openWrite("base.apk", 0, apk.length()).use { out ->
                    apk.inputStream().use { it.copyTo(out, 1 shl 16) }
                    s.fsync(out)
                }
                // The installer fills in the result, so the intent must be mutable (it's explicit: only ours gets it).
                val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
                s.commit(PendingIntent.getBroadcast(ctx, 0, Intent(ctx, UpdateReceiver::class.java), flags).intentSender)
            }
        } catch (e: Exception) {
            try { pi.abandonSession(id) } catch (x: Exception) { }
            throw e
        }
    }
}

/** The installer's answer. Success usually never arrives here: Android stops the old app to put the new one in. */
class UpdateReceiver : BroadcastReceiver() {
    override fun onReceive(c: Context, i: Intent) {
        val p = Prefs(c)
        when (val st = i.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                val confirm = (if (Build.VERSION.SDK_INT >= 33) i.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
                               else @Suppress("DEPRECATION") i.getParcelableExtra(Intent.EXTRA_INTENT)) ?: return
                confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                p.status = "An update is ready: tap its notification to install it"
                val nm = c.getSystemService(NotificationManager::class.java)
                nm.createNotificationChannel(NotificationChannel(UPDATE_CHANNEL, "Updates", NotificationManager.IMPORTANCE_DEFAULT))
                nm.notify(2, Notification.Builder(c, UPDATE_CHANNEL)
                    .setSmallIcon(R.drawable.ic_stat)
                    .setContentTitle("Homelab node: update ready")
                    .setContentText("Tap to install it")
                    .setAutoCancel(true)
                    .setContentIntent(PendingIntent.getActivity(c, 2, confirm, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT))
                    .build())
            }
            PackageInstaller.STATUS_SUCCESS -> p.status = "Updated"
            else -> p.status = "Update failed: " + (i.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "status $st")
        }
    }

    companion object {
        const val UPDATE_CHANNEL = "update"
    }
}
