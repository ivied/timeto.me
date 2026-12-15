package me.timeto.shared.backups

import io.ktor.client.HttpClient
import io.ktor.client.request.header
import io.ktor.client.request.parameter
import io.ktor.client.request.put
import io.ktor.client.request.setBody
import io.ktor.client.statement.bodyAsText
import io.ktor.http.ContentType
import io.ktor.http.contentType
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.merge
import kotlinx.coroutines.flow.update
import kotlinx.datetime.TimeZone
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import me.timeto.shared.db.ActivityDb
import me.timeto.shared.db.ChecklistDb
import me.timeto.shared.db.ChecklistItemDb
import me.timeto.shared.db.IntervalDb
import me.timeto.shared.db.KvDb
import me.timeto.shared.db.NoteDb
import me.timeto.shared.db.ShortcutDb
import me.timeto.shared.db.TaskDb
import me.timeto.shared.db.TaskFolderDb
import me.timeto.shared.initKmpDeferred
import me.timeto.shared.launchExIo
import me.timeto.shared.time
import me.timeto.shared.zlog
import kotlin.time.Duration.Companion.minutes
import kotlin.time.Duration.Companion.seconds

/**
 * One-way sync of all app data to the user's own server (see /server).
 *
 * The phone is the source of truth. After any change it uploads the same JSON
 * the app writes as a backup; the server works out what was created, changed
 * and deleted. Nothing is ever downloaded into the local database.
 *
 * Off unless the platform code calls configure() with an address and a token.
 */
object ServerSync {

    data class State(
        val isEnabled: Boolean = false,
        val isSyncing: Boolean = false,
        val lastSuccessTime: Int? = null,
        val lastError: String? = null,
    )

    val stateFlow = MutableStateFlow(State())

    /**
     * Call at launch and whenever the user edits the sync settings.
     * Blank or invalid values turn the sync off.
     * The values must live outside of the database: a restore replaces all of it.
     */
    fun configure(url: String?, token: String?) {
        val config = buildConfigOrNull(url, token)
        lastFullTime = 0
        configFlow.value = config
        stateFlow.update { it.copy(isEnabled = config != null, lastError = null) }
        startOnce()
    }

    fun syncNow() {
        manualTriggerFlow.update { it + 1 }
    }

    ///

    internal class Config(
        val url: String,
        val token: String,
    )

    // A token must never travel over plain http, except to a server on this very machine.
    internal fun buildConfigOrNull(url: String?, token: String?): Config? {
        val cleanUrl: String = url?.trim()?.trimEnd('/') ?: return null
        val cleanToken: String = token?.trim() ?: return null
        if (cleanUrl.isEmpty() || cleanToken.isEmpty())
            return null
        val isLocal: Boolean = localPrefixes.any { cleanUrl.startsWith(it) }
        if (!cleanUrl.startsWith("https://") && !isLocal)
            return null
        return Config(url = cleanUrl, token = cleanToken)
    }

    // The app account credentials stay on the phone.
    internal fun withoutSecrets(json: String): String {
        val root = Json.parseToJsonElement(json).jsonObject
        val kv = root["kv"]?.jsonArray ?: return json
        val cleanKv = kv.filter { it.jsonArray[0].jsonPrimitive.content !in secretKvKeys }
        return JsonObject(root + ("kv" to JsonArray(cleanKv))).toString()
    }

    @Throws(Exception::class)
    internal suspend fun upload(
        config: Config,
        json: String,
        intervalsLimit: Int?,
        timeZone: String,
    ) {
        HttpClient().use { client ->
            val response = client.put("${config.url}/api/sync/backup") {
                header("Authorization", "Bearer ${config.token}")
                contentType(ContentType.Application.Json)
                parameter("tz", timeZone)
                if (intervalsLimit != null)
                    parameter("intervals_limit", intervalsLimit)
                setBody(json)
            }
            val status: Int = response.status.value
            if (status !in 200..299)
                throw Exception("HTTP $status ${response.bodyAsText().take(200)}")
        }
    }

    ///

    private const val FULL_SYNC_PERIOD_SECONDS: Int = 24 * 3_600

    // Between full syncs only the latest intervals are sent: about a month of history.
    private const val PARTIAL_INTERVALS_LIMIT: Int = 1_000

    private val changeDebounce = 20.seconds
    private val retryDelay = 5.minutes

    private val localPrefixes = listOf("http://127.0.0.1", "http://localhost", "http://10.0.2.2")
    private val secretKvKeys: Set<String> = setOf(KvDb.KEY.TOKEN.name, KvDb.KEY.TOKEN_PASSWORD.name)

    private val configFlow = MutableStateFlow<Config?>(null)
    private val manualTriggerFlow = MutableStateFlow(0)
    private var isStarted = false
    private var lastFullTime = 0

    private fun startOnce() {
        if (isStarted)
            return
        isStarted = true
        launchExIo {
            initKmpDeferred.join()
            merge(
                configFlow,
                manualTriggerFlow,
                IntervalDb.anyChangeFlow(),
                ActivityDb.anyChangeFlow(),
                TaskFolderDb.anyChangeFlow(),
                TaskDb.anyChangeFlow(),
                ChecklistDb.anyChangeFlow(),
                ChecklistItemDb.anyChangeFlow(),
                ShortcutDb.anyChangeFlow(),
                NoteDb.anyChangeFlow(),
                KvDb.anyChangeFlow(),
            ).collectLatest {
                // A new change cancels the wait and starts it again,
                // so a burst of edits ends in one upload.
                delay(changeDebounce)
                while (!syncSafe())
                    delay(retryDelay)
            }
        }
    }

    /** Returns false if the upload has to be tried again. */
    private suspend fun syncSafe(): Boolean {
        val config: Config = configFlow.value ?: return true
        val now: Int = time()
        val isFull: Boolean = (now - lastFullTime) >= FULL_SYNC_PERIOD_SECONDS
        val intervalsLimit: Int? = if (isFull) null else PARTIAL_INTERVALS_LIMIT
        stateFlow.update { it.copy(isSyncing = true) }
        try {
            val json: String = Backup.create(
                type = "sync",
                intervalsLimit = intervalsLimit ?: Int.MAX_VALUE,
            )
            upload(
                config = config,
                json = withoutSecrets(json),
                intervalsLimit = intervalsLimit,
                timeZone = TimeZone.currentSystemDefault().id,
            )
            if (isFull)
                lastFullTime = now
            stateFlow.update { it.copy(isSyncing = false, lastSuccessTime = now, lastError = null) }
            return true
        } catch (e: CancellationException) {
            stateFlow.update { it.copy(isSyncing = false) }
            throw e
        } catch (e: Throwable) {
            // Only the local log: reportApi() would send the server address to a third party.
            zlog("ServerSync error: $e")
            stateFlow.update { it.copy(isSyncing = false, lastError = e.message ?: e.toString()) }
            return false
        }
    }
}
