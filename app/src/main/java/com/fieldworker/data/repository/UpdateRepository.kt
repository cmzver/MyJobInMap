package com.fieldworker.data.repository

import android.content.Context
import android.util.Log
import com.fieldworker.data.api.AuthApi
import com.fieldworker.data.remote.generated.AppUpdateCheck
import com.google.firebase.crashlytics.FirebaseCrashlytics
import dagger.hilt.android.qualifiers.ApplicationContext
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import java.io.File
import java.security.MessageDigest
import javax.inject.Inject
import javax.inject.Singleton
import kotlin.coroutines.coroutineContext

/**
 * Репозиторий для проверки и загрузки обновлений приложения.
 */
@Singleton
class UpdateRepository @Inject constructor(
    private val authApi: AuthApi,
    @ApplicationContext private val context: Context
) {

    companion object {
        private const val TAG = "UpdateRepository"
    }

    /**
     * Проверить наличие обновления.
     *
     * @param currentVersionCode текущий versionCode приложения
     * @param currentVersionName текущая версия приложения
     * @return информация об обновлении или null если ошибка
     */
    suspend fun checkForUpdate(
        currentVersionCode: Int,
        currentVersionName: String
    ): Result<AppUpdateCheck> {
        return try {
            val response = authApi.checkUpdate(currentVersionCode, currentVersionName)
            if (response.isSuccessful && response.body() != null) {
                Result.success(response.body()!!)
            } else {
                Log.w(TAG, "Check update failed: ${response.code()}")
                Result.failure(Exception("Server error: ${response.code()}"))
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            Log.e(TAG, "Check update error", e)
            Result.failure(e)
        }
    }

    /**
     * Скачать APK файл обновления.
     *
     * Поддерживает отмену через coroutine cancellation — если корутина
     * отменена, загрузка прерывается и частичный файл удаляется.
     *
     * @param onProgress колбэк с прогрессом загрузки (0..100), вызывается на Main-потоке
     * @return путь к скачанному файлу
     */
    suspend fun downloadUpdate(
        expectedSha256: String? = null,
        onProgress: (DownloadProgress) -> Unit = {},
    ): Result<File> {
        return try {
            val response = authApi.downloadUpdate()
            if (!response.isSuccessful || response.body() == null) {
                return Result.failure(Exception("Download failed: ${response.code()}"))
            }

            val body = response.body()!!
            val totalBytes = body.contentLength()

            // Сохраняем в cache директорию приложения
            val apkDir = File(context.cacheDir, "updates")
            apkDir.mkdirs()

            // Удаляем старые APK
            apkDir.listFiles()?.forEach { it.delete() }

            val apkFile = File(apkDir, "update.apk")
            val digest = MessageDigest.getInstance("SHA-256")

            try {
                withContext(Dispatchers.IO) {
                    body.byteStream().use { input ->
                        apkFile.outputStream().use { output ->
                            val buffer = ByteArray(8192)
                            var bytesRead: Long = 0
                            var read: Int
                            var lastReportedBytes = -1L
                            var lastReportedPercent = -1

                            while (input.read(buffer).also { read = it } != -1) {
                                // Проверяем отмену корутины
                                coroutineContext.ensureActive()

                                output.write(buffer, 0, read)
                                digest.update(buffer, 0, read)
                                bytesRead += read

                                // Не на каждые 8 КБ: при каждом проценте или каждые 256 КБ
                                // (размер может быть неизвестен — тогда только по байтам)
                                val progress = DownloadProgress(bytesRead, totalBytes)
                                val percent = progress.percent ?: -1
                                if (percent != lastReportedPercent ||
                                    bytesRead - lastReportedBytes >= PROGRESS_STEP_BYTES
                                ) {
                                    lastReportedPercent = percent
                                    lastReportedBytes = bytesRead
                                    withContext(Dispatchers.Main) { onProgress(progress) }
                                }
                            }
                            // Финальная точка — даже если последний кусок не попал в шаг
                            if (bytesRead != lastReportedBytes) {
                                withContext(Dispatchers.Main) { onProgress(DownloadProgress(bytesRead, totalBytes)) }
                            }
                        }
                    }
                }
            } catch (e: kotlinx.coroutines.CancellationException) {
                // Удаляем частично загруженный файл
                apkFile.delete()
                Log.d(TAG, "Download cancelled, partial file deleted")
                throw e
            }

            if (!expectedSha256.isNullOrBlank()) {
                val actualSha256 = digest.digest().joinToString("") { "%02x".format(it) }
                if (!actualSha256.equals(expectedSha256.trim(), ignoreCase = true)) {
                    apkFile.delete()
                    val err = SecurityException("Контрольная сумма APK не совпадает")
                    Log.e(TAG, "APK SHA-256 mismatch: expected=$expectedSha256 actual=$actualSha256")
                    runCatching { FirebaseCrashlytics.getInstance().recordException(err) }
                    return Result.failure(err)
                }
            }

            Log.d(TAG, "APK downloaded: ${apkFile.length()} bytes")
            Result.success(apkFile)
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e // Не оборачиваем cancellation в Result.failure
        } catch (e: Exception) {
            Log.e(TAG, "Download error", e)
            runCatching { FirebaseCrashlytics.getInstance().recordException(e) }
            Result.failure(e)
        }
    }
}

/** Сколько скачано из скольки; [totalBytes] ≤ 0 — сервер не прислал размер. */
data class DownloadProgress(val downloadedBytes: Long, val totalBytes: Long) {
    val percent: Int?
        get() = if (totalBytes > 0) (downloadedBytes * 100 / totalBytes).toInt().coerceIn(0, 100) else null
}

private const val PROGRESS_STEP_BYTES = 256 * 1024L
