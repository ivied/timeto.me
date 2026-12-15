package me.timeto.app

import android.content.Context
import android.content.SharedPreferences
import me.timeto.shared.backups.ServerSync

/**
 * Where the server address and token live on the phone.
 *
 * Not in the app database on purpose: the database is replaced by "Restore"
 * and is copied into every backup file, the token should be in neither.
 */
object ServerSyncAndroid {

    private const val PREFS_NAME = "server_sync"
    private const val KEY_URL = "url"
    private const val KEY_TOKEN = "token"

    private fun prefs(): SharedPreferences =
        App.instance.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    val url: String
        get() = prefs().getString(KEY_URL, null) ?: ""

    val token: String
        get() = prefs().getString(KEY_TOKEN, null) ?: ""

    /** Call once at launch, after initKmpAndroid(). */
    fun init() {
        ServerSync.configure(url = url, token = token)
        ServerSyncWorker.schedule(isEnabled = url.isNotBlank() && token.isNotBlank())
    }

    fun save(url: String, token: String) {
        prefs().edit()
            .putString(KEY_URL, url.trim())
            .putString(KEY_TOKEN, token.trim())
            .apply()
        ServerSync.configure(url = url, token = token)
        ServerSyncWorker.schedule(isEnabled = url.isNotBlank() && token.isNotBlank())
    }
}
