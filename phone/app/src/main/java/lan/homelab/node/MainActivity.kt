package lan.homelab.node

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.text.InputType
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast

/** The one screen: start/stop, the homelab's address, how much to keep free, and the warnings. */
class MainActivity : Activity() {
    private lateinit var p: Prefs
    private lateinit var status: TextView
    private lateinit var vols: TextView
    private lateinit var startBtn: Button
    private lateinit var updBtn: Button
    private val ui = Handler(Looper.getMainLooper())
    private val refresh = object : Runnable {
        override fun run() { show(); ui.postDelayed(this, 2000) }
    }

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        p = Prefs(this)
        val pad = (16 * resources.displayMetrics.density).toInt()
        val col = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(pad, pad, pad, pad) }
        fun text(s: String = "", size: Float = 15f) =
            TextView(this).apply { textSize = size; text = s; setPadding(0, pad / 2, 0, pad / 2) }.also { col.addView(it) }
        fun button(s: String, f: () -> Unit) = Button(this).apply { text = s; setOnClickListener { f() } }.also { col.addView(it) }

        text("Homelab node", 24f)
        status = text()
        vols = text()
        startBtn = button("Start") { toggle() }
        button("Share a folder (read-only)") {
            try {
                startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT_TREE), PICK_FOLDER)
            } catch (e: Exception) {
                Toast.makeText(this, "No folder picker on this phone", Toast.LENGTH_LONG).show()
            }
        }
        button("Stop sharing a folder") {
            val list = Shares.list(this)
            if (list.isEmpty()) {
                Toast.makeText(this, "No folder is shared", Toast.LENGTH_SHORT).show()
            } else {
                AlertDialog.Builder(this).setTitle("Stop sharing")
                    .setItems(list.map { it.name }.toTypedArray()) { _, i -> Shares.remove(this, list[i]); show() }
                    .setNegativeButton("Cancel", null).show()
            }
        }
        // Android 14 installs the app's own updates without a tap only once "Install unknown apps" is on for it.
        updBtn = button("Allow automatic updates") {
            startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:$packageName")))
        }
        col.addView(Switch(this).apply {
            text = "Start when the phone boots"
            isChecked = p.boot
            setOnCheckedChangeListener { _, c -> p.boot = c }
        })
        text("Homelab address (host:port)")
        val master = EditText(this).apply {
            setText(p.master); isSingleLine = true
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
        }.also { col.addView(it) }
        text("Keep this much free on the phone's own storage (GB)")
        val keep = EditText(this).apply {
            setText(p.keepFreeGb.toString()); isSingleLine = true; inputType = InputType.TYPE_CLASS_NUMBER
        }.also { col.addView(it) }
        button("Save") {
            val m = master.text.toString().trim()
            val k = keep.text.toString().trim().toIntOrNull()
            if (!MASTER_RE.matches(m) || k == null || k < 1) {
                Toast.makeText(this, "Address must be host:port, and keep at least 1 GB", Toast.LENGTH_LONG).show()
            } else {
                p.master = m; p.keepFreeGb = k; checkinNow()
                Toast.makeText(this, "Saved", Toast.LENGTH_SHORT).show()
            }
        }
        button("Battery: let it run in the background") {
            startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName")))
        }
        button("Re-pair") {
            AlertDialog.Builder(this)
                .setMessage("Ask the homelab for a new key? It works only after pressing Re-pair for this phone on the homelab page.")
                .setPositiveButton("Re-pair") { _, _ -> p.token = null; checkinNow() }
                .setNegativeButton("Cancel", null).show()
        }
        text("Only this app's own folders are lent, plus the folders you share above. It has no permission to see " +
            "your photos, downloads or other apps' files, and the homelab can't reach anything else on the phone.\n\n" +
            "A shared folder is read-only: the homelab can copy from it, never change or delete it. Android doesn't " +
            "let apps share the top of the storage or the Download folder itself; pick a folder inside them.\n\n" +
            "Uninstalling this app erases everything it stores: Android deletes an app's folders with it.\n\n" +
            "It stays plugged in: turn on Settings → Battery → More battery settings → Protect battery (stops at 85 %).\n\n" +
            "In App info → Battery, pick Unrestricted, or One UI may stop it.", 13f)
        setContentView(ScrollView(this).apply { addView(col) })
    }

    override fun onResume() { super.onResume(); ui.post(refresh) }
    override fun onPause() { super.onPause(); ui.removeCallbacks(refresh) }

    private fun show() {
        val on = NodeService.running
        status.text = buildString {
            append(if (on) "Running: the homelab reaches it at ${wifiIp() ?: "(no Wi-Fi)"}:$PORT" else "Stopped")
            if (p.name.isNotEmpty()) append("\nName on the homelab: ${p.name}")
            append(if (p.token == null) "\nNot paired yet" else "\nPaired")
            if (p.status.isNotEmpty()) append("\n${p.status}")
        }
        vols.text = (volumes(this).map {
            "${it.name}: lends ${gb(it.free())} (keeps ${gb(it.reserve)} free of ${gb(it.total())})"
        } + Shares.list(this).map { "shared/${it.name}: read-only" }).joinToString("\n").ifEmpty { "No storage available" }
        startBtn.text = if (on) "Stop" else "Start"
        updBtn.text = if (packageManager.canRequestPackageInstalls()) "Automatic updates: on (version $APP_VERSION)"
                      else "Allow automatic updates (tap, then turn on \"Allow from this source\")"
    }

    private fun toggle() {
        if (NodeService.running) {
            stopService(Intent(this, NodeService::class.java))
        } else {
            if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)
            }
            startForegroundService(Intent(this, NodeService::class.java))
        }
        ui.postDelayed({ show() }, 500)
    }

    @Deprecated("the framework Activity's own result callback; this app has no androidx")
    override fun onActivityResult(req: Int, res: Int, data: Intent?) {
        super.onActivityResult(req, res, data)
        val tree = data?.data
        if (req != PICK_FOLDER || res != RESULT_OK || tree == null) return
        try {
            Shares.add(this, tree)
            Toast.makeText(this, "Shared, read-only", Toast.LENGTH_SHORT).show()
        } catch (e: SecurityException) {
            Toast.makeText(this, "Android didn't let the app keep that folder: ${e.message}", Toast.LENGTH_LONG).show()
        }
        show()
    }

    private fun checkinNow() {
        if (NodeService.running) startService(Intent(this, NodeService::class.java).setAction(NodeService.ACTION_CHECKIN))
    }

    companion object {
        private const val PICK_FOLDER = 7
    }
}
