package me.timeto.shared.backups

import io.ktor.client.HttpClient
import io.ktor.client.request.post
import io.ktor.client.request.setBody
import io.ktor.client.statement.bodyAsText
import io.ktor.http.ContentType
import io.ktor.http.contentType
import me.timeto.shared.db.KvDb
import me.timeto.shared.zlog

object BackupSync {

    suspend fun uploadIfEnabled(jsonString: String, fileName: String) {
        try {
            val syncUrl = KvDb.KEY.BACKUP_SYNC_URL.selectStringOrNull()
            if (syncUrl.isNullOrBlank()) return

            zlog("BackupSync: uploading $fileName to $syncUrl")
            HttpClient().use { client ->
                val response = client.post(syncUrl) {
                    contentType(ContentType.Application.Json)
                    url {
                        parameters.append("filename", fileName)
                    }
                    setBody(jsonString)
                }
                val status = response.status.value
                val body = response.bodyAsText()
                if (status in 200..299) {
                    zlog("BackupSync: uploaded $fileName (status=$status)")
                } else {
                    zlog("BackupSync: upload failed (status=$status, body=$body)")
                }
            }
        } catch (e: Throwable) {
            // Never let sync failure break the local backup
            zlog("BackupSync: exception $e")
        }
    }
}
