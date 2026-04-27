package me.timeto.shared.backups

import io.ktor.client.HttpClient
import io.ktor.client.request.get
import io.ktor.client.request.post
import io.ktor.client.request.setBody
import io.ktor.client.statement.bodyAsText
import io.ktor.http.ContentType
import io.ktor.http.contentType
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.*
import me.timeto.shared.*
import me.timeto.shared.db.*
import kotlin.random.Random

object SyncClient {

    /**
     * Push local snapshot to server as operations.
     * Registers device on first call.
     */
    suspend fun push(jsonSnapshot: String): PushResult {
        try {
            val syncUrl = KvDb.KEY.BACKUP_SYNC_URL.selectStringOrNull()
            if (syncUrl.isNullOrBlank()) {
                return PushResult(success = false, error = "BACKUP_SYNC_URL not set")
            }

            // Ensure device is registered
            val deviceId = ensureDeviceRegistered(syncUrl)
            if (deviceId == null) {
                return PushResult(success = false, error = "Failed to register device")
            }

            // Parse snapshot and convert to operations
            val operations = snapshotToOperations(jsonSnapshot)
            if (operations.isEmpty()) {
                zlog("SyncClient.push: no operations to push")
                return PushResult(success = true, version = 0)
            }

            // Push operations
            zlog("SyncClient.push: pushing ${operations.size} operations to $syncUrl")
            HttpClient().use { client ->
                val request = PushRequest(
                    device_id = deviceId,
                    operations = operations
                )
                val response = client.post("$syncUrl/api/sync/push") {
                    contentType(ContentType.Application.Json)
                    setBody(Json.encodeToString(PushRequest.serializer(), request))
                }

                val status = response.status.value
                val body = response.bodyAsText()

                if (status in 200..299) {
                    val pushResponse = Json.decodeFromString<PushResponse>(body)
                    // Save version
                    KvDb.KEY.SYNC_LAST_PUSHED_VERSION.upsertInt(pushResponse.version)
                    zlog("SyncClient.push: success, version=${pushResponse.version}, applied=${pushResponse.operations_applied}")
                    return PushResult(success = true, version = pushResponse.version)
                } else {
                    zlog("SyncClient.push: failed, status=$status, body=$body")
                    return PushResult(success = false, error = "HTTP $status: $body")
                }
            }
        } catch (e: Throwable) {
            zlog("SyncClient.push: exception $e")
            return PushResult(success = false, error = e.message ?: e.toString())
        }
    }

    /**
     * Pull operations from server and apply to local DB.
     */
    suspend fun pullAndApply(): PullResult {
        try {
            val syncUrl = KvDb.KEY.BACKUP_SYNC_URL.selectStringOrNull()
            if (syncUrl.isNullOrBlank()) {
                return PullResult(success = false, error = "BACKUP_SYNC_URL not set")
            }

            val deviceId = KvDb.KEY.SYNC_DEVICE_ID.selectStringOrNull()
            if (deviceId.isNullOrBlank()) {
                return PullResult(success = false, error = "Device not registered")
            }

            val sinceVersion = KvDb.KEY.SYNC_LAST_PULLED_VERSION.selectStringOrNull()?.toIntOrNull() ?: 0

            zlog("SyncClient.pullAndApply: pulling since version $sinceVersion from $syncUrl")
            HttpClient().use { client ->
                val response = client.get("$syncUrl/api/sync/pull?device_id=$deviceId&since_version=$sinceVersion")
                val status = response.status.value
                val body = response.bodyAsText()

                if (status in 200..299) {
                    val pullResponse = Json.decodeFromString<PullResponse>(body)

                    if (pullResponse.operations.isEmpty()) {
                        zlog("SyncClient.pullAndApply: no new operations")
                        return PullResult(success = true, operationsApplied = 0, version = pullResponse.current_version)
                    }

                    // Apply operations in transaction
                    applyOperations(pullResponse.operations)

                    // Save new version
                    KvDb.KEY.SYNC_LAST_PULLED_VERSION.upsertInt(pullResponse.current_version)

                    zlog("SyncClient.pullAndApply: applied ${pullResponse.operations.size} operations, version=${pullResponse.current_version}")
                    return PullResult(
                        success = true,
                        operationsApplied = pullResponse.operations.size,
                        version = pullResponse.current_version
                    )
                } else {
                    zlog("SyncClient.pullAndApply: failed, status=$status, body=$body")
                    return PullResult(success = false, error = "HTTP $status: $body")
                }
            }
        } catch (e: Throwable) {
            zlog("SyncClient.pullAndApply: exception $e")
            return PullResult(success = false, error = e.message ?: e.toString())
        }
    }

    ///
    /// Private helpers
    ///

    private suspend fun ensureDeviceRegistered(syncUrl: String): String? {
        // Check if already registered
        val existingDeviceId = KvDb.KEY.SYNC_DEVICE_ID.selectStringOrNull()
        val isRegistered = KvDb.KEY.SYNC_DEVICE_REGISTERED.selectStringOrNull() == "1"

        if (!existingDeviceId.isNullOrBlank() && isRegistered) {
            return existingDeviceId
        }

        // Generate new device ID if needed
        val deviceId = existingDeviceId?.takeIf { it.isNotBlank() }
            ?: generateDeviceId()

        // Register with server
        try {
            zlog("SyncClient: registering device $deviceId")
            HttpClient().use { client ->
                val platform = when {
                    SystemInfo.instance.os is SystemInfo.Os.Android -> "android"
                    SystemInfo.instance.os is SystemInfo.Os.Ios -> "ios"
                    SystemInfo.instance.os is SystemInfo.Os.Watchos -> "watchos"
                    else -> "unknown"
                }

                val request = DeviceRegisterRequest(
                    device_id = deviceId,
                    device_name = SystemInfo.instance.device,
                    platform = platform
                )

                val response = client.post("$syncUrl/api/sync/register") {
                    contentType(ContentType.Application.Json)
                    setBody(Json.encodeToString(DeviceRegisterRequest.serializer(), request))
                }

                val status = response.status.value
                if (status in 200..299) {
                    // Save device ID and registered flag
                    KvDb.KEY.SYNC_DEVICE_ID.upsertString(deviceId)
                    KvDb.KEY.SYNC_DEVICE_REGISTERED.upsertBoolean(true)
                    zlog("SyncClient: device registered successfully")
                    return deviceId
                } else {
                    val body = response.bodyAsText()
                    zlog("SyncClient: registration failed, status=$status, body=$body")
                    return null
                }
            }
        } catch (e: Throwable) {
            zlog("SyncClient: registration exception $e")
            return null
        }
    }

    private fun generateDeviceId(): String {
        // Generate UUID-like device ID using timestamp and random
        val timestamp = UnixTime().time
        val random = Random.nextInt(100000, 999999)
        return "device_${timestamp}_${random}"
    }

    private fun snapshotToOperations(jsonSnapshot: String): List<OperationItem> {
        val operations = mutableListOf<OperationItem>()
        val json = Json.parseToJsonElement(jsonSnapshot).jsonObject
        val timestamp = UnixTime().time.toDouble()

        // Map of collection names to entity types (server-side names)
        val collectionMap = mapOf(
            "goals" to "goals",
            "intervals" to "intervals",
            "tasks" to "tasks",
            "checklists" to "checklists",
            "checklist_items" to "checklist_items",
            "shortcuts" to "shortcuts",
            "repeatings" to "repeatings",
            "events" to "events",
            "event_templates" to "event_templates",
            "notes" to "notes",
            "kv" to "kv"
        )

        for ((collectionName, entityType) in collectionMap) {
            val collection = json[collectionName]?.jsonArray ?: continue

            for (item in collection) {
                val itemArray = item.jsonArray
                if (itemArray.isEmpty()) continue

                // First element is the ID
                val entityId = itemArray[0].jsonPrimitive.content

                // Convert item array to data object
                val data = itemArrayToDataObject(collectionName, itemArray)

                operations.add(
                    OperationItem(
                        op_type = "create",
                        entity_type = entityType,
                        entity_id = entityId,
                        data = data,
                        timestamp = timestamp,
                        client_op_id = null
                    )
                )
            }
        }

        return operations
    }

    private fun itemArrayToDataObject(collectionName: String, itemArray: JsonArray): Map<String, Any?> {
        // For now, store the raw array as data
        // The server will store it as-is, and we'll parse it back on pull
        return mapOf("_raw" to itemArray.toString())
    }

    private suspend fun applyOperations(operations: List<OperationOut>) {
        if (operations.isEmpty()) return

        db.transaction {
            // Group operations by entity type and apply
            val grouped = operations.groupBy { it.entity_type }

            for ((entityType, ops) in grouped) {
                for (op in ops) {
                    try {
                        when (op.op_type) {
                            "create", "update" -> {
                                // Extract raw data
                                val rawData = op.data?.get("_raw") as? String
                                if (rawData != null) {
                                    val itemJson = Json.parseToJsonElement(rawData)
                                    restoreEntity(entityType, itemJson)
                                }
                            }
                            "delete" -> {
                                deleteEntity(entityType, op.entity_id)
                            }
                        }
                    } catch (e: Throwable) {
                        zlog("SyncClient.applyOperations: failed to apply op ${op.id} (${op.entity_type}/${op.entity_id}): $e")
                    }
                }
            }
        }
    }

    private fun restoreEntity(entityType: String, json: JsonElement) {
        when (entityType) {
            "goals" -> Goal2Db.backupable__restore(json)
            "intervals" -> IntervalDb.backupable__restore(json)
            "tasks" -> TaskDb.backupable__restore(json)
            "checklists" -> ChecklistDb.backupable__restore(json)
            "checklist_items" -> ChecklistItemDb.backupable__restore(json)
            "shortcuts" -> ShortcutDb.backupable__restore(json)
            "repeatings" -> RepeatingDb.backupable__restore(json)
            "events" -> EventDb.backupable__restore(json)
            "event_templates" -> EventTemplateDb.backupable__restore(json)
            "notes" -> NoteDb.backupable__restore(json)
            "kv" -> KvDb.backupable__restore(json)
            else -> zlog("SyncClient.restoreEntity: unknown entity type $entityType")
        }
    }

    private fun deleteEntity(entityType: String, entityId: String) {
        val id = entityId.toIntOrNull() ?: return
        when (entityType) {
            "goals" -> db.goal2Queries.deleteById(id)
            "intervals" -> db.intervalQueries.deleteById(id)
            "tasks" -> db.taskQueries.deleteById(id)
            "checklists" -> db.checklistQueries.deleteById(id)
            "checklist_items" -> db.checklistItemQueries.deleteById(id)
            "shortcuts" -> db.shortcutQueries.deleteById(id)
            "repeatings" -> db.repeatingQueries.deleteById(id)
            "events" -> db.eventQueries.deleteById(id)
            "event_templates" -> db.eventTemplateQueries.deleteById(id)
            "notes" -> db.noteQueries.deleteById(id)
            "kv" -> db.kVQueries.deleteByKey(entityId) // KV uses string key
            else -> zlog("SyncClient.deleteEntity: unknown entity type $entityType")
        }
    }

    ///
    /// Data classes
    ///

    @Serializable
    data class DeviceRegisterRequest(
        val device_id: String,
        val device_name: String,
        val platform: String
    )

    @Serializable
    data class PushRequest(
        val device_id: String,
        val operations: List<OperationItem>
    )

    @Serializable
    data class OperationItem(
        val op_type: String,
        val entity_type: String,
        val entity_id: String,
        val data: Map<String, Any?>? = null,
        val timestamp: Double,
        val client_op_id: String? = null
    )

    @Serializable
    data class PushResponse(
        val version: Int,
        val operations_applied: Int,
        val conflicts: List<ConflictInfo> = emptyList()
    )

    @Serializable
    data class ConflictInfo(
        val entity_type: String,
        val entity_id: String,
        val winning_device_id: String,
        val losing_device_id: String,
        val resolution: String
    )

    @Serializable
    data class PullResponse(
        val operations: List<OperationOut>,
        val current_version: Int
    )

    @Serializable
    data class OperationOut(
        val id: Int,
        val version: Int,
        val device_id: String,
        val op_type: String,
        val entity_type: String,
        val entity_id: String,
        val data: Map<String, Any?>? = null,
        val timestamp: Double,
        val client_op_id: String? = null,
        val created_at: String
    )

    data class PushResult(
        val success: Boolean,
        val version: Int = 0,
        val error: String? = null
    )

    data class PullResult(
        val success: Boolean,
        val operationsApplied: Int = 0,
        val version: Int = 0,
        val error: String? = null
    )
}
