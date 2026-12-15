package me.timeto.app.ui.settings

import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import me.timeto.app.ServerSyncAndroid
import me.timeto.app.ui.H_PADDING
import me.timeto.app.ui.Screen
import me.timeto.app.ui.c
import me.timeto.app.ui.form.FormInput
import me.timeto.app.ui.form.button.FormButton
import me.timeto.app.ui.form.padding.FormPaddingSectionSection
import me.timeto.app.ui.form.padding.FormPaddingTop
import me.timeto.app.ui.header.Header
import me.timeto.app.ui.header.HeaderActionButton
import me.timeto.app.ui.header.HeaderCancelButton
import me.timeto.app.ui.navigation.LocalNavigationLayer
import me.timeto.shared.UnixTime
import me.timeto.shared.backups.ServerSync

@Composable
fun SettingsServerSyncFs() {

    val navigationLayer = LocalNavigationLayer.current

    val url = remember { mutableStateOf(ServerSyncAndroid.url) }
    val token = remember { mutableStateOf(ServerSyncAndroid.token) }
    val syncState = ServerSync.stateFlow.collectAsState().value

    Screen {

        val scrollState = rememberLazyListState()

        Header(
            title = "Server Sync",
            scrollState = scrollState,
            actionButton = HeaderActionButton(
                text = "Save",
                isEnabled = true,
                onClick = {
                    ServerSyncAndroid.save(url = url.value, token = token.value)
                    navigationLayer.close()
                },
            ),
            cancelButton = HeaderCancelButton(
                text = "Cancel",
                onClick = {
                    navigationLayer.close()
                },
            ),
        )

        LazyColumn(
            modifier = Modifier
                .fillMaxSize(),
            state = scrollState,
        ) {

            item {

                FormPaddingTop()

                FormInput(
                    initText = url.value,
                    placeholder = "Server address, https://...",
                    onChange = { newUrl ->
                        url.value = newUrl
                    },
                    isFirst = true,
                    isLast = false,
                    isAutoFocus = false,
                    imeAction = ImeAction.Next,
                )

                FormInput(
                    initText = token.value,
                    placeholder = "Token",
                    onChange = { newToken ->
                        token.value = newToken
                    },
                    isFirst = false,
                    isLast = true,
                    isAutoFocus = false,
                    imeAction = ImeAction.Done,
                )

                Text(
                    text = "Both are on the Server tab of your server's web app. " +
                           "Leave them empty to turn the sync off.",
                    modifier = Modifier
                        .padding(horizontal = H_PADDING + 12.dp)
                        .padding(top = 8.dp),
                    color = c.secondaryText,
                    fontSize = 14.sp,
                )

                FormPaddingSectionSection()

                FormButton(
                    title = "Sync Now",
                    titleColor = c.blue,
                    isFirst = true,
                    isLast = true,
                    note = syncState.statusNote(),
                    onClick = {
                        ServerSync.syncNow()
                    },
                )

                val lastError: String? = syncState.lastError
                if (lastError != null) {
                    Text(
                        text = lastError,
                        modifier = Modifier
                            .padding(horizontal = H_PADDING + 12.dp)
                            .padding(top = 8.dp),
                        color = c.red,
                        fontSize = 14.sp,
                    )
                }
            }
        }
    }
}

fun ServerSync.State.statusNote(): String {
    val lastSuccessTime: Int? = this.lastSuccessTime
    return when {
        !isEnabled -> "Off"
        isSyncing -> "Syncing..."
        lastError != null -> "Error"
        lastSuccessTime != null -> "Synced " + UnixTime(lastSuccessTime).getStringByComponents(
            UnixTime.StringComponent.hhmm24,
        )
        else -> "On"
    }
}
