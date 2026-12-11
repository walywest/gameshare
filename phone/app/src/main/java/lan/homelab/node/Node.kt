package lan.homelab.node

import android.content.Context
import android.os.BatteryManager
import android.os.Build
import android.os.Environment
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.Inet4Address
import java.net.NetworkInterface
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

const val PORT = 8800
const val APP_VERSION = "1.2"
const val GB = 1L shl 30
const val SD_KEEP = 1L shl 30
val MASTER_RE = Regex("^[A-Za-z0-9.-]{1,100}(:[0-9]{1,5})?$")

/** The app's own settings, private to it (no other app can read them; the token lives here). */
class Prefs(ctx: Context) {
    private val p = ctx.getSharedPreferences("node", Context.MODE_PRIVATE)

    val id: String
        get() = p.getString("id", null) ?: Dav.hex(16).also { p.edit().putString("id", it).apply() }
    var token: String?
        get() = p.getString("token", null)
        set(v) { p.edit().putString("token", v).apply() }
    var master: String
        get() = p.getString("master", null) ?: "192.168.1.11:8080"
        set(v) { p.edit().putString("master", v).apply() }
    var boot: Boolean
        get() = p.getBoolean("boot", true)
        set(v) { p.edit().putBoolean("boot", v).apply() }
    var keepFreeGb: Int
        get() = p.getInt("keepFreeGb", 10)
        set(v) { p.edit().putInt("keepFreeGb", v).apply() }
    var name: String
        get() = p.getString("name", null) ?: ""
        set(v) { p.edit().putString("name", v).apply() }
    var status: String
        get() = p.getString("status", null) ?: ""
        set(v) { p.edit().putString("status", v).apply() }
    /** The last version the updater tried to install, and when (see Updater). */
    var updateTried: Long
        get() = p.getLong("updateTried", 0)
        set(v) { p.edit().putLong("updateTried", v).apply() }
    var updateAt: Long
        get() = p.getLong("updateAt", 0)
        set(v) { p.edit().putLong("updateAt", v).apply() }
}

/** The app-specific folders: internal storage first, then each SD card. No storage permission needed. */
fun volumes(ctx: Context): List<Volume> {
    val keep = Prefs(ctx).keepFreeGb.coerceAtLeast(1) * GB
    val out = ArrayList<Volume>()
    var sd = 0
    for (d in ctx.getExternalFilesDirs(null)) {
        if (d == null || Environment.getExternalStorageState(d) != Environment.MEDIA_MOUNTED) continue
        val removable = try { Environment.isExternalStorageRemovable(d) } catch (e: IllegalArgumentException) { true }
        val name = if (!removable && out.none { it.name == "internal" }) "internal" else if (sd++ == 0) "sd" else "sd$sd"
        d.mkdirs()
        out += Volume(name, d, if (removable) SD_KEEP else keep)
    }
    return out
}

fun wifiIp(): String? = try {
    NetworkInterface.getNetworkInterfaces().toList()
        .filter { it.isUp && listOf("wlan", "eth").any { p -> it.name.startsWith(p) } }
        .flatMap { it.inetAddresses.toList() }
        .firstOrNull { it is Inet4Address && !it.isLoopbackAddress }?.hostAddress
} catch (e: Exception) {
    null
}

fun gb(n: Long): String = if (n >= 100 * GB) "${n / GB} GB" else String.format(Locale.US, "%.1f GB", n.toDouble() / GB)

/** The check-in: POST /svc/nodes/api/phone/hello. The first reply carries the token; it's kept, never shown. */
fun hello(ctx: Context): String {
    val p = Prefs(ctx)
    val master = p.master
    if (!MASTER_RE.matches(master)) return "The homelab address \"$master\" isn't host:port"
    val bm = ctx.getSystemService(BatteryManager::class.java)
    val body = JSONObject()
        .put("id", p.id)
        .put("model", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
        .put("android", Build.VERSION.RELEASE)
        .put("app", APP_VERSION)
        .put("ip", wifiIp() ?: "")
        .put("port", PORT)
        .put("battery", bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY))
        .put("charging", bm.isCharging)
        .put("volumes", JSONArray(volumes(ctx).map {
            JSONObject().put("name", it.name).put("free", it.free()).put("total", it.total()).put("reserve", it.reserve)
        }))
    val c = URL("http://$master/svc/nodes/api/phone/hello").openConnection() as HttpURLConnection
    return try {
        c.connectTimeout = 10_000
        c.readTimeout = 15_000
        c.requestMethod = "POST"
        c.doOutput = true
        c.setRequestProperty("Content-Type", "application/json")
        p.token?.let { c.setRequestProperty("Authorization", "Bearer $it") }
        c.outputStream.use { it.write(body.toString().toByteArray()) }
        val code = c.responseCode
        val text = (if (code < 400) c.inputStream else c.errorStream)?.bufferedReader()?.use { it.readText() } ?: ""
        val j = try { JSONObject(text) } catch (e: JSONException) { JSONObject() }
        if (code != 200) return "The homelab said: " + j.optString("error", "HTTP $code")
        j.optString("token").takeIf { it.isNotEmpty() }?.let { p.token = it }
        j.optString("name").takeIf { it.isNotEmpty() }?.let { p.name = it }
        "Checked in as ${p.name} at " + SimpleDateFormat("HH:mm", Locale.US).format(Date())
    } catch (e: IOException) {
        "Can't reach the homelab at $master: ${e.message}"
    } finally {
        c.disconnect()
    }
}
