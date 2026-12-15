package me.timeto.shared.backups

import io.ktor.client.HttpClient
import io.ktor.client.request.get
import io.ktor.client.request.header
import io.ktor.client.request.parameter
import io.ktor.client.request.put
import io.ktor.client.request.setBody
import io.ktor.client.statement.HttpResponse
import io.ktor.client.statement.bodyAsText
import io.ktor.http.ContentType
import io.ktor.http.contentType
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.drop
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.merge
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.withContext
import kotlinx.datetime.TimeZone
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.int
import kotlinx.serialization.json.intOrNull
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
import me.timeto.shared.db.db
import me.timeto.shared.db.dbIo
import me.timeto.shared.initKmpDeferred
import me.timeto.shared.launchExIo
import me.timeto.shared.time
import me.timeto.shared.zlog
import kotlin.time.Duration.Companion.minutes
import kotlin.time.Duration.Companion.seconds

/**
 * Sync with the user's own server (see /server).
 *
 * The phone is the source of truth. A sync does two things:
 *
 * 1. Takes the changes made in the server's web app (start an activity, edit
 *    or delete an interval) and applies them to the local database.
 * 2. Uploads the same JSON the app writes as a backup; the server works out
 *    what was created, changed and deleted.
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

    /** Sync right away: the app came to the foreground or the user asked for it. */
    fun syncNow() {
        nowTriggerFlow.update { it + 1 }
    }

    ///

    internal class Config(
        val url: String,
        val token: String,
    )

    internal class Command(
        val id: Int,
        val op: String,
        val targetId: Int?,
        val time: Int?,
        val activityId: Int?,
        val note: String?,
    )

    // A token must never travel over plain http, except to a server on this very machine.
    internal fun buildConfigOrNull(url: String?, token: String?): Config? {
        val cleanUrl: String = url?.trim()?.trimEnd('/') ?: return null
        val cleanToken: String = token?.trim() ?: return null
        if (cleanUrl.isEmpty() || cleanToken.isEmpty())
            return null
        val isLocal: Boolean = localPrefixes.any { cleanUrl.startsWith(it, ignoreCase = true) }
        if (!cleanUrl.startsWith("https://", ignoreCase = true) && !isLocal)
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

    internal fun parseCommands(json: String): List<Command> =
        Json.parseToJsonElement(json).jsonObject["commands"]!!.jsonArray.map {
            val j = it.jsonObject
            Command(
                id = j["id"]!!.jsonPrimitive.int,
                op = j["op"]!!.jsonPrimitive.content,
                targetId = j["target_id"]?.jsonPrimitive?.intOrNull,
                time = j["time"]?.jsonPrimitive?.intOrNull,
                activityId = j["activity_id"]?.jsonPrimitive?.intOrNull,
                note = j["note"]?.jsonPrimitive?.contentOrNull,
            )
        }

    @Throws(Exception::class)
    internal suspend fun fetchCommands(
        config: Config,
        after: Int,
    ): List<Command> = HttpClient().use { client ->
        val response = client.get("${config.url}/api/sync/commands") {
            header("Authorization", "Bearer ${config.token}")
            parameter("after", after)
        }
        parseCommands(response.bodyOrThrow())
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
            response.bodyOrThrow()
        }
    }

    ///

    private enum class Trigger { now, change }

    private const val FULL_SYNC_PERIOD_SECONDS: Int = 24 * 3_600

    // Between full syncs only the latest intervals are sent: about a month of history.
    private const val PARTIAL_INTERVALS_LIMIT: Int = 1_000

    // The record of applied server commands. It is a row of the key-value table
    // on purpose: it is written in the same transaction as the commands' effects
    // and travels to the server inside the snapshot that contains those effects.
    private const val STATE_KV_KEY = "SERVER_SYNC_STATE"
    private const val FAILED_COMMANDS_TO_KEEP = 20

    private val changeDebounce = 20.seconds
    private val retryDelay = 5.minutes

    private val localPrefixes = listOf("http://127.0.0.1", "http://localhost", "http://10.0.2.2")
    private val secretKvKeys: Set<String> = setOf(KvDb.KEY.TOKEN.name, KvDb.KEY.TOKEN_PASSWORD.name)

    private val configFlow = MutableStateFlow<Config?>(null)
    private val nowTriggerFlow = MutableStateFlow(0)
    private var isStarted = false
    private var lastFullTime = 0

    private fun startOnce() {
        if (isStarted)
            return
        isStarted = true
        launchExIo {
            initKmpDeferred.join()
            merge(
                // At launch, on new settings, on app resume: at once.
                configFlow.map { Trigger.now },
                nowTriggerFlow.map { Trigger.now },
                // After a change in the app: once the changes have settled.
                // drop(1): a database flow emits its current state first.
                merge(
                    IntervalDb.anyChangeFlow().drop(1),
                    ActivityDb.anyChangeFlow().drop(1),
                    TaskFolderDb.anyChangeFlow().drop(1),
                    TaskDb.anyChangeFlow().drop(1),
                    ChecklistDb.anyChangeFlow().drop(1),
                    ChecklistItemDb.anyChangeFlow().drop(1),
                    ShortcutDb.anyChangeFlow().drop(1),
                    NoteDb.anyChangeFlow().drop(1),
                    KvDb.anyChangeFlow().drop(1),
                ).map { Trigger.change },
            ).collectLatest { trigger ->
                // A new change cancels the wait and starts it again,
                // so a burst of edits ends in one upload.
                if (trigger == Trigger.change)
                    delay(changeDebounce)
                while (!syncSafe())
                    delay(retryDelay)
            }
        }
    }

    /**
     * Returns false if the sync has to be tried again.
     *
     * Not cancellable: applying the server's commands changes the database,
     * which triggers the next sync, and that must not cut this one short
     * between applying the commands and confirming them to the server.
     */
    private suspend fun syncSafe(): Boolean = withContext(NonCancellable) {
        val config: Config = configFlow.value ?: return@withContext true
        val now: Int = time()
        val isFull: Boolean = (now - lastFullTime) >= FULL_SYNC_PERIOD_SECONDS
        val intervalsLimit: Int? = if (isFull) null else PARTIAL_INTERVALS_LIMIT
        stateFlow.update { it.copy(isSyncing = true) }
        try {
            val lastCommandId: Int = dbIo { readState().first }
            val commands: List<Command> = fetchCommands(config, after = lastCommandId)
            if (commands.isNotEmpty())
                dbIo { applyCommands(commands) }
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
            true
        } catch (e: Throwable) {
            // Only the local log: reportApi() would send the server address to a third party.
            zlog("ServerSync error: $e")
            stateFlow.update { it.copy(isSyncing = false, lastError = e.message ?: e.toString()) }
            false
        }
    }

    private suspend fun HttpResponse.bodyOrThrow(): String {
        val body: String = bodyAsText()
        if (status.value !in 200..299)
            throw Exception("HTTP ${status.value} ${body.take(200)}")
        return body
    }

    //
    // Commands from the web app

    /** Last applied command id and the reasons of the commands that could not be applied. */
    private fun readState(): Pair<Int, Map<String, String>> {
        val raw: String = db.kVQueries.selectByKey(STATE_KV_KEY).executeAsOneOrNull()?.value_
            ?: return 0 to emptyMap()
        return try {
            val j = Json.parseToJsonElement(raw).jsonObject
            val last: Int = j["last"]?.jsonPrimitive?.intOrNull ?: 0
            val failed: Map<String, String> =
                j["failed"]?.jsonObject?.mapValues { it.value.jsonPrimitive.content } ?: emptyMap()
            last to failed
        } catch (_: Throwable) {
            0 to emptyMap()
        }
    }

    // One transaction: either every command and the record of it are saved, or nothing is.
    // Do not use coroutines inside, it crashes the transaction.
    private fun applyCommands(commands: List<Command>) {
        db.transaction {
            val (oldLast: Int, oldFailed: Map<String, String>) = readState()
            var last: Int = oldLast
            val failed: MutableMap<String, String> = oldFailed.toMutableMap()
            commands.sortedBy { it.id }.forEach { command ->
                if (command.id <= last)
                    return@forEach
                try {
                    applyCommand(command)
                } catch (e: Throwable) {
                    failed[command.id.toString()] = e.message ?: e.toString()
                }
                last = command.id
            }
            val failedToKeep: Map<String, String> = failed.entries
                .sortedBy { it.key.toIntOrNull() ?: 0 }
                .takeLast(FAILED_COMMANDS_TO_KEEP)
                .associate { it.key to it.value }
            val newState = JsonObject(
                mapOf(
                    "last" to JsonPrimitive(last),
                    "failed" to JsonObject(failedToKeep.mapValues { JsonPrimitive(it.value) }),
                )
            )
            db.kVQueries.upsert(key = STATE_KV_KEY, value_ = newState.toString())
        }
    }

    // The same rules as IntervalDb.updateEx() and IntervalDb.delete().
    @Throws(Exception::class)
    private fun applyCommand(command: Command) {
        when (command.op) {
            "create" -> {
                val newTime: Int = command.time ?: throw Exception("No time")
                val activityId: Int = requireActivityId(command)
                if (db.intervalQueries.selectByTime(newTime).executeAsList().isNotEmpty())
                    throw Exception("Time is unavailable")
                db.intervalQueries.insertAutoIncremented(
                    time = newTime,
                    activityId = activityId,
                    note = command.note,
                )
            }
            "update" -> {
                val intervalDb: IntervalDb = requireIntervalDb(command)
                val newTime: Int = command.time ?: throw Exception("No time")
                val activityId: Int = requireActivityId(command)
                val isTimeTaken: Boolean = db.intervalQueries.selectByTime(newTime).executeAsList()
                    .any { it.id != intervalDb.id }
                if (isTimeTaken)
                    throw Exception("Time is unavailable")
                db.intervalQueries.updateById(
                    time = newTime,
                    activityId = activityId,
                    note = command.note,
                    id = intervalDb.id,
                )
            }
            "delete" -> {
                val intervalDb: IntervalDb = requireIntervalDb(command)
                if (db.intervalQueries.selectCount().executeAsOne().toInt() <= 1)
                    throw Exception("The only entry")
                db.intervalQueries.deleteById(intervalDb.id)
            }
            else -> throw Exception("Unknown command ${command.op}")
        }
    }

    private fun requireActivityId(command: Command): Int {
        val activityId: Int = command.activityId ?: throw Exception("No activity")
        if (ActivityDb.selectAllSync().none { it.id == activityId })
            throw Exception("No activity")
        return activityId
    }

    private fun requireIntervalDb(command: Command): IntervalDb {
        val id: Int = command.targetId ?: throw Exception("No interval")
        return IntervalDb.selectAscSync(Int.MAX_VALUE).firstOrNull { it.id == id }
            ?: throw Exception("No interval")
    }
}
