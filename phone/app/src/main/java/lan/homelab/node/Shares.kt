package lan.homelab.node

import android.content.Context
import android.content.Intent
import android.database.Cursor
import android.net.Uri
import android.os.ParcelFileDescriptor
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import org.json.JSONArray
import java.io.FileNotFoundException
import java.io.IOException
import java.io.InputStream

/**
 * Folders the owner picked to share, read-only, through Android's folder picker (ACTION_OPEN_DOCUMENT_TREE).
 * Picking a folder grants this app that folder alone, with no storage permission; the grant is kept
 * (takePersistableUriPermission) until "Stop sharing". They're served under shared/<folder name>/.
 */
object Shares {
    private const val KEY = "shares"
    private val cache = HashMap<String, SafShare>()

    private fun saved(ctx: Context): List<String> {
        val s = ctx.getSharedPreferences("node", Context.MODE_PRIVATE).getString(KEY, null) ?: return emptyList()
        return try { JSONArray(s).let { a -> (0 until a.length()).map { a.getString(it) } } } catch (e: Exception) { emptyList() }
    }

    private fun save(ctx: Context, uris: List<String>) {
        ctx.getSharedPreferences("node", Context.MODE_PRIVATE).edit().putString(KEY, JSONArray(uris).toString()).apply()
    }

    /** Keeps the grant for a folder the picker returned, and shares it. */
    fun add(ctx: Context, tree: Uri) {
        ctx.contentResolver.takePersistableUriPermission(tree, Intent.FLAG_GRANT_READ_URI_PERMISSION)
        val s = tree.toString()
        if (s !in saved(ctx)) save(ctx, saved(ctx) + s)
    }

    /** Stops sharing it and gives the grant back. */
    fun remove(ctx: Context, share: SafShare) {
        save(ctx, saved(ctx) - share.tree.toString())
        synchronized(cache) { cache.remove(share.tree.toString()) }
        try {
            ctx.contentResolver.releasePersistableUriPermission(share.tree, Intent.FLAG_GRANT_READ_URI_PERMISSION)
        } catch (e: SecurityException) {
            // already gone
        }
    }

    /** The shared folders that still have their grant, with unique names. */
    fun list(ctx: Context): List<SafShare> {
        if (saved(ctx).isEmpty()) return emptyList()
        val granted = ctx.contentResolver.persistedUriPermissions.filter { it.isReadPermission }.map { it.uri.toString() }.toSet()
        val out = ArrayList<SafShare>()
        val names = HashSet<String>()
        for (u in saved(ctx)) {
            if (u !in granted) continue
            val base = synchronized(cache) { cache.getOrPut(u) { SafShare(ctx.applicationContext, Uri.parse(u)) } }
            var name = base.label
            var n = 2
            while (!names.add(name)) name = "${base.label} ${n++}"
            out += if (name == base.name) base else base.renamed(name)
        }
        return out
    }
}

class SafShare(private val ctx: Context, val tree: Uri, private val nameOverride: String? = null) : Share {
    private val cr = ctx.contentResolver
    private val treeId: String = DocumentsContract.getTreeDocumentId(tree)
    // Phone storage names documents by path ("primary:DCIM/Camera/x.jpg"): a path is one lookup.
    private val pathIds = tree.authority == "com.android.externalstorage.documents"

    /** The folder's own name, as the picker shows it. */
    val label: String by lazy {
        val n = (try { query(DocumentsContract.buildDocumentUriUsingTree(tree, treeId)).firstOrNull()?.name } catch (e: Exception) { null })
            ?: treeId.substringAfterLast('/').substringAfterLast(':')
        n.replace('/', '_').ifEmpty { "phone" }
    }
    override val name: String get() = nameOverride ?: label

    fun renamed(n: String) = SafShare(ctx, tree, n)

    private fun docId(rel: List<String>): String? {
        if (rel.isEmpty()) return treeId
        if (pathIds) return (if (treeId.endsWith(":")) treeId else "$treeId/") + rel.joinToString("/")
        var id = treeId
        for (seg in rel) {
            id = children(id).firstOrNull { it.first.name == seg }?.second ?: return null
        }
        return id
    }

    private fun row(c: Cursor) = Entry(
        c.getString(1) ?: "",
        c.getString(2) == Document.MIME_TYPE_DIR,
        if (c.isNull(3)) 0L else c.getLong(3),
        if (c.isNull(4)) 0L else c.getLong(4),
    )

    private fun query(uri: Uri): List<Entry> = queryIds(uri).map { it.first }

    private fun queryIds(uri: Uri): List<Pair<Entry, String>> =
        cr.query(uri, COLS, null, null, null)?.use { c ->
            val out = ArrayList<Pair<Entry, String>>()
            while (c.moveToNext()) out += row(c) to (c.getString(0) ?: "")
            out
        } ?: emptyList()

    private fun children(id: String): List<Pair<Entry, String>> =
        try { queryIds(DocumentsContract.buildChildDocumentsUriUsingTree(tree, id)) } catch (e: Exception) { emptyList() }

    override fun stat(rel: List<String>): Entry? {
        val id = docId(rel) ?: return null
        return try {
            query(DocumentsContract.buildDocumentUriUsingTree(tree, id)).firstOrNull()
        } catch (e: Exception) {  // not there, or outside the granted folder
            null
        }
    }

    override fun list(rel: List<String>): List<Entry> {
        val id = docId(rel) ?: return emptyList()
        return children(id).map { it.first }
    }

    override fun open(rel: List<String>, from: Long): InputStream {
        val id = docId(rel) ?: throw FileNotFoundException()
        val pfd = cr.openFileDescriptor(DocumentsContract.buildDocumentUriUsingTree(tree, id), "r")
            ?: throw IOException("can't open it")
        val inp = ParcelFileDescriptor.AutoCloseInputStream(pfd)
        if (from > 0) {
            try {
                inp.channel.position(from)
            } catch (e: IOException) {  // not seekable: skip to it
                var left = from
                while (left > 0) {
                    val n = inp.skip(left)
                    if (n <= 0) throw IOException("can't seek")
                    left -= n
                }
            }
        }
        return inp
    }

    companion object {
        private val COLS = arrayOf(Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME, Document.COLUMN_MIME_TYPE,
            Document.COLUMN_SIZE, Document.COLUMN_LAST_MODIFIED)
    }
}
