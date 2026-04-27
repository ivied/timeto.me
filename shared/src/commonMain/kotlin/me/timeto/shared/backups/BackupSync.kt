package me.timeto.shared.backups

import me.timeto.shared.db.KvDb
import me.timeto.shared.zlog

object BackupSync {

    suspend fun uploadIfEnabled(jsonString: String, fileName: String) {
        try {
            val syncUrl = KvDb.KEY.BACKUP_SYNC_URL.selectStringOrNull()
            if (syncUrl.isNullOrBlank()) return

            zlog("BackupSync: uploading $fileName via SyncClient")
            val result = SyncClient.push(jsonString)
            if (result.success) {
                zlog("BackupSync: uploaded $fileName successfully (version=${result.version})")
            } else {
                zlog("BackupSync: upload failed: ${result.error}")
            }
        } catch (e: Throwable) {
            // Never let sync failure break the local backup
            zlog("BackupSync: exception $e")
        }
    }
}
