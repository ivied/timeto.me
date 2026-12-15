package me.timeto.app

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import me.timeto.app.widget.MyWidgetReceiver
import me.timeto.shared.backups.ServerSync
import java.util.concurrent.TimeUnit

/**
 * Sync with the server while the app is not on screen.
 * Android runs it about every 15 minutes at best, later when the phone is dozing.
 */
class ServerSyncWorker(
    context: Context,
    params: WorkerParameters,
) : CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val isChangedFromWeb: Boolean = ServerSync.syncInBackground()
        // Timer notifications are scheduled by MainActivity. Same as after
        // a tap on the widget: let it reschedule them on the next resume.
        if (isChangedFromWeb)
            MyWidgetReceiver.needRestart = true
        AppUpdate.checkAndNotifySafe()
        return Result.success()
    }

    companion object {

        private const val WORK_NAME = "server_sync"

        fun schedule(isEnabled: Boolean) {
            val workManager = WorkManager.getInstance(App.instance)
            if (!isEnabled) {
                workManager.cancelUniqueWork(WORK_NAME)
                return
            }
            val request = PeriodicWorkRequestBuilder<ServerSyncWorker>(15, TimeUnit.MINUTES)
                .setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .build()
                )
                .build()
            workManager.enqueueUniquePeriodicWork(
                WORK_NAME,
                ExistingPeriodicWorkPolicy.KEEP,
                request,
            )
        }
    }
}
