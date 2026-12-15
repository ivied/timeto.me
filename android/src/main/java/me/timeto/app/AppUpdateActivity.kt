package me.timeto.app

import android.app.Activity
import android.graphics.Color
import android.os.Bundle
import android.view.Gravity
import android.widget.TextView
import kotlin.concurrent.thread

/**
 * Opened from the "Update is ready" notification and from Settings:
 * finds the newest build, downloads it and opens the system installer.
 */
class AppUpdateActivity : Activity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val textView = TextView(this).apply {
            setTextColor(Color.WHITE)
            setBackgroundColor(Color.BLACK)
            textSize = 18f
            gravity = Gravity.CENTER
            setPadding(48, 48, 48, 48)
            text = "Checking for an update..."
        }
        setContentView(textView)

        fun show(message: String) {
            runOnUiThread {
                textView.text = message
            }
        }

        thread {
            try {
                val release: AppUpdate.Release? = AppUpdate.fetchNewerOrNull()
                if (release == null) {
                    show("This is the latest build (${AppUpdate.currentBuild}).")
                    return@thread
                }
                show("Downloading build ${release.build}...")
                val file = AppUpdate.download(release) { percent ->
                    show("Downloading build ${release.build}... $percent%")
                }
                runOnUiThread {
                    AppUpdate.install(this, file)
                    finish()
                }
            } catch (e: Throwable) {
                show("Update failed.\n\n${e.message ?: e.toString()}")
            }
        }
    }
}
