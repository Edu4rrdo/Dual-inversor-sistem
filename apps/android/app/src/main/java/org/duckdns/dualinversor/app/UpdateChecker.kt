package org.duckdns.dualinversor.app

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.widget.ProgressBar
import android.widget.Toast
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL

object UpdateChecker {
    private const val RELEASES_API =
        "https://api.github.com/repos/Edu4rrdo/Dual-inversor-sistem/releases/latest"

    fun checkForUpdates(activity: Activity) {
        val mainHandler = Handler(Looper.getMainLooper())
        Thread {
            try {
                val conn = (URL(RELEASES_API).openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = 8000
                    readTimeout = 8000
                    setRequestProperty("Accept", "application/vnd.github+json")
                    setRequestProperty("User-Agent", "MonitorSolarAndroid")
                }
                if (conn.responseCode != 200) {
                    conn.disconnect()
                    return@Thread
                }
                val body = conn.inputStream.bufferedReader().use { it.readText() }
                conn.disconnect()

                val json = JSONObject(body)
                val tagName = json.optString("tag_name", "").trim()
                val remoteVersion = tagName.removePrefix("v")
                val localVersion = BuildConfig.VERSION_NAME.removePrefix("v")

                if (remoteVersion.isEmpty() || !isNewerVersion(remoteVersion, localVersion)) {
                    return@Thread
                }

                val assets = json.optJSONArray("assets") ?: return@Thread
                var apkUrl: String? = null
                for (i in 0 until assets.length()) {
                    val asset = assets.getJSONObject(i)
                    val name = asset.optString("name", "")
                    if (name.endsWith(".apk", ignoreCase = true)) {
                        apkUrl = asset.optString("browser_download_url", "")
                        break
                    }
                }
                if (apkUrl.isNullOrBlank()) return@Thread

                val downloadUrl = apkUrl
                mainHandler.post {
                    if (activity.isFinishing || activity.isDestroyed) return@post
                    AlertDialog.Builder(activity)
                        .setTitle("Nueva actualización disponible ($tagName)")
                        .setMessage("Hay una versión más reciente de Monitor Solar Familiar. ¿Deseas descargarla e instalarla ahora?")
                        .setPositiveButton("Actualizar ahora") { _, _ ->
                            downloadAndInstall(activity, downloadUrl, tagName)
                        }
                        .setNegativeButton("Más tarde", null)
                        .show()
                }
            } catch (_: Exception) {
                // Silencioso si no hay red o GitHub no responde
            }
        }.start()
    }

    private fun isNewerVersion(remote: String, local: String): Boolean {
        val rParts = remote.split(".", "-").mapNotNull { it.toIntOrNull() }
        val lParts = local.split(".", "-").mapNotNull { it.toIntOrNull() }
        val maxLen = maxOf(rParts.size, lParts.size)
        for (i in 0 until maxLen) {
            val r = rParts.getOrElse(i) { 0 }
            val l = lParts.getOrElse(i) { 0 }
            if (r > l) return true
            if (r < l) return false
        }
        return false
    }

    private fun downloadAndInstall(activity: Activity, apkUrl: String, tagName: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O &&
            !activity.packageManager.canRequestPackageInstalls()
        ) {
            AlertDialog.Builder(activity)
                .setTitle("Permiso requerido")
                .setMessage("Para instalar la actualización $tagName, habilita \"Permitir de esta fuente\" para Monitor Solar y vuelve a intentar.")
                .setPositiveButton("Abrir ajuste") { _, _ ->
                    val intent = Intent(
                        Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:${activity.packageName}")
                    )
                    activity.startActivity(intent)
                }
                .setNegativeButton("Cancelar", null)
                .show()
            return
        }

        val progressBar = ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal).apply {
            isIndeterminate = false
            max = 100
            setPadding(48, 32, 48, 16)
        }
        val progressDialog = AlertDialog.Builder(activity)
            .setTitle("Descargando $tagName...")
            .setView(progressBar)
            .setCancelable(false)
            .show()

        val mainHandler = Handler(Looper.getMainLooper())
        Thread {
            try {
                val outDir = activity.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS) ?: activity.cacheDir
                val outFile = File(outDir, "Monitor-Solar-update.apk")
                if (outFile.exists()) outFile.delete()

                val conn = (URL(apkUrl).openConnection() as HttpURLConnection).apply {
                    instanceFollowRedirects = true
                    connectTimeout = 15000
                    readTimeout = 30000
                }
                val totalBytes = conn.contentLength.toLong()
                conn.inputStream.use { input ->
                    FileOutputStream(outFile).use { output ->
                        val buffer = ByteArray(8192)
                        var downloaded = 0L
                        var read: Int
                        while (input.read(buffer).also { read = it } != -1) {
                            output.write(buffer, 0, read)
                            downloaded += read
                            if (totalBytes > 0) {
                                val pct = ((downloaded * 100) / totalBytes).toInt()
                                mainHandler.post { progressBar.progress = pct }
                            }
                        }
                    }
                }
                conn.disconnect()

                mainHandler.post {
                    progressDialog.dismiss()
                    val apkUri = FileProvider.getUriForFile(
                        activity,
                        "${activity.packageName}.fileprovider",
                        outFile
                    )
                    val installIntent = Intent(Intent.ACTION_VIEW).apply {
                        setDataAndType(apkUri, "application/vnd.android.package-archive")
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    }
                    activity.startActivity(installIntent)
                }
            } catch (_: Exception) {
                mainHandler.post {
                    progressDialog.dismiss()
                    Toast.makeText(activity, "Error descargando la actualización.", Toast.LENGTH_LONG).show()
                }
            }
        }.start()
    }
}
