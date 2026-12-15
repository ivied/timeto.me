package me.timeto.app

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import androidx.core.content.FileProvider
import me.timeto.shared.zlog
import org.json.JSONArray
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/**
 * Updates of a personal build of the fork.
 *
 * A build made by the fork's GitHub Actions knows its own number and the
 * repository it came from. It looks at that repository's releases, tells the
 * user when a newer build is out, downloads it and hands it to the system
 * installer. Android installs it only if it is signed with the same key.
 *
 * In any other build (the store, F-Droid, a local one) all of this is off.
 */
object AppUpdate {

    class Release(
        val build: Int,
        val apkUrl: String,
    )

    val currentBuild: Int = BuildConfig.PERSONAL_BUILD

    val isAvailable: Boolean = BuildConfig.UPDATE_REPO.isNotEmpty() && currentBuild > 0

    private const val TAG_PREFIX = "sync-"
    private const val NOTIFICATION_ID = 9_001

    private const val PREFS_NAME = "app_update"
    private const val KEY_LAST_CHECK_TIME = "last_check_time"
    private const val KEY_NOTIFIED_BUILD = "notified_build"
    private const val KEY_NOTIFIED_TIME = "notified_time"

    private const val CHECK_PERIOD_SECONDS = 3_600
    private const val REMIND_PERIOD_SECONDS = 12 * 3_600

    /** At launch: look for an update without holding anything up. */
    fun checkInBackground() {
        if (!isAvailable)
            return
        thread {
            checkAndNotifySafe()
        }
    }

    /** Looks for a newer build, not more often than once an hour, and tells the user. Blocking. */
    fun checkAndNotifySafe() {
        if (!isAvailable)
            return
        try {
            val prefs = App.instance.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            val now: Int = (System.currentTimeMillis() / 1_000).toInt()
            if (now - prefs.getInt(KEY_LAST_CHECK_TIME, 0) < CHECK_PERIOD_SECONDS)
                return
            val release: Release? = fetchNewerOrNull()
            prefs.edit().putInt(KEY_LAST_CHECK_TIME, now).apply()
            if (release == null)
                return
            val isAlreadyNotified: Boolean =
                prefs.getInt(KEY_NOTIFIED_BUILD, 0) == release.build &&
                (now - prefs.getInt(KEY_NOTIFIED_TIME, 0)) < REMIND_PERIOD_SECONDS
            if (isAlreadyNotified)
                return
            notify(release)
            prefs.edit()
                .putInt(KEY_NOTIFIED_BUILD, release.build)
                .putInt(KEY_NOTIFIED_TIME, now)
                .apply()
        } catch (e: Throwable) {
            zlog("AppUpdate.checkAndNotifySafe() $e")
        }
    }

    /** The newest published build that is newer than this one. Blocking. */
    @Throws(Exception::class)
    fun fetchNewerOrNull(): Release? {
        val url = URL("https://api.github.com/repos/${BuildConfig.UPDATE_REPO}/releases?per_page=20")
        val connection = url.openConnection() as HttpURLConnection
        try {
            connection.connectTimeout = 15_000
            connection.readTimeout = 15_000
            connection.setRequestProperty("Accept", "application/vnd.github+json")
            if (connection.responseCode != 200)
                throw Exception("GitHub answered ${connection.responseCode}")
            val releases = JSONArray(connection.inputStream.bufferedReader().use { it.readText() })
            var newest: Release? = null
            for (i in 0 until releases.length()) {
                val release = releases.getJSONObject(i)
                if (release.optBoolean("draft"))
                    continue
                val tag: String = release.optString("tag_name")
                if (!tag.startsWith(TAG_PREFIX))
                    continue
                // sync-<version>-<build>
                val build: Int = tag.substringAfterLast('-').toIntOrNull() ?: continue
                if (build <= currentBuild || build <= (newest?.build ?: 0))
                    continue
                val assets = release.getJSONArray("assets")
                for (j in 0 until assets.length()) {
                    val asset = assets.getJSONObject(j)
                    val apkUrl: String = asset.optString("browser_download_url")
                    if (asset.optString("name").endsWith(".apk") && apkUrl.startsWith("https://"))
                        newest = Release(build = build, apkUrl = apkUrl)
                }
            }
            return newest
        } finally {
            connection.disconnect()
        }
    }

    /** Blocking. onProgress gets 0..100. */
    @Throws(Exception::class)
    fun download(
        release: Release,
        onProgress: (Int) -> Unit,
    ): File {
        val dir = File(App.instance.cacheDir, "updates")
        dir.mkdirs()
        dir.listFiles()?.forEach { it.delete() }
        val file = File(dir, "timeto-${release.build}.apk")
        val connection = URL(release.apkUrl).openConnection() as HttpURLConnection
        try {
            connection.connectTimeout = 15_000
            connection.readTimeout = 30_000
            if (connection.responseCode != 200)
                throw Exception("Download answered ${connection.responseCode}")
            val total: Long = connection.contentLengthLong
            var done = 0L
            var lastPercent = -1
            connection.inputStream.use { input ->
                file.outputStream().use { output ->
                    val buffer = ByteArray(64 * 1_024)
                    while (true) {
                        val read: Int = input.read(buffer)
                        if (read < 0)
                            break
                        output.write(buffer, 0, read)
                        done += read
                        if (total > 0) {
                            val percent: Int = (done * 100 / total).toInt()
                            if (percent != lastPercent) {
                                lastPercent = percent
                                onProgress(percent)
                            }
                        }
                    }
                }
            }
            return file
        } finally {
            connection.disconnect()
        }
    }

    /** Hands the file to the system installer; the user confirms there. */
    fun install(context: Context, file: File) {
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.updates", file)
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "application/vnd.android.package-archive")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(intent)
    }

    private fun notify(release: Release) {
        val context: Context = App.instance
        val channel = NotificationsUtils.upsertChannel("app_update", "App Update", null)
        val pIntent = PendingIntent.getActivity(
            context,
            NOTIFICATION_ID,
            Intent(context, AppUpdateActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notification = NotificationCompat.Builder(context, channel.id)
            .setSmallIcon(R.drawable.readme_notification_alarm)
            .setContentTitle("Update is ready")
            .setContentText("Build ${release.build}. Tap to download and install.")
            .setContentIntent(pIntent)
            .setAutoCancel(true)
            .build()
        NotificationsUtils.manager.notify(NOTIFICATION_ID, notification)
    }
}
