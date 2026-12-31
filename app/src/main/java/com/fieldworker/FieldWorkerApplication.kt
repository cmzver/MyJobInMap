package com.fieldworker

import android.annotation.SuppressLint
import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.media.AudioAttributes
import android.net.Uri
import android.os.Build
import android.util.Log
import androidx.hilt.work.HiltWorkerFactory
import androidx.work.Configuration
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import coil.ImageLoader
import coil.ImageLoaderFactory
import com.fieldworker.data.api.TasksApi
import com.fieldworker.data.dto.deviceRegisterWithInfo
import com.fieldworker.data.notification.FCMService
import com.fieldworker.data.preferences.AppPreferences
import com.google.android.gms.common.ConnectionResult
import com.google.android.gms.common.GoogleApiAvailability
import dagger.hilt.android.HiltAndroidApp
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import org.osmdroid.config.Configuration as OsmConfiguration
import javax.inject.Inject

/**
 * Application класс с инициализацией Hilt и osmdroid.
 */
@HiltAndroidApp
class FieldWorkerApplication : Application(), Configuration.Provider, ImageLoaderFactory {
    
    companion object {
        private const val TAG = "FieldWorkerApp"
    }
    
    @Inject
    lateinit var workerFactory: HiltWorkerFactory
    
    @Inject
    lateinit var preferences: AppPreferences
    
    @Inject
    lateinit var tasksApi: TasksApi

    @Inject
    lateinit var coilImageLoader: ImageLoader

    /**
     * Coil подхватывает этот фабричный метод автоматически — теперь все
     * `AsyncImage` в приложении используют наш OkHttp с [AuthHeaderInterceptor],
     * единый disk/memory cache и общий пул соединений.
     */
    override fun newImageLoader(): ImageLoader = coilImageLoader

    // Конфигурация WorkManager с HiltWorkerFactory
    override val workManagerConfiguration: Configuration
        get() = Configuration.Builder()
            .setWorkerFactory(workerFactory)
            .setMinimumLoggingLevel(if (BuildConfig.DEBUG) Log.DEBUG else Log.WARN)
            .build()
    
    override fun onCreate() {
        super.onCreate()
        
        // Настройка osmdroid - ОБЯЗАТЕЛЬНО установить userAgentValue
        OsmConfiguration.getInstance().apply {
            userAgentValue = packageName
            // Путь для кеша тайлов карты
            osmdroidBasePath = filesDir
            osmdroidTileCache = cacheDir
        }
        
        // Создаём каналы уведомлений
        createNotificationChannels()
        
        // Проверяем наличие Google Play Services
        if (isGooglePlayServicesAvailable()) {
            Log.d(TAG, "Google Play Services available, using FCM")
            registerFCMToken()
        } else {
            Log.w(TAG, "Google Play Services NOT available, using WebSocket fallback")
            preferences.setRealtimeFallbackEnabled(true)
            startRealtimeFallback()
        }
    }
    
    /**
     * Проверяет доступность Google Play Services
     */
    private fun isGooglePlayServicesAvailable(): Boolean {
        val googleApiAvailability = GoogleApiAvailability.getInstance()
        val resultCode = googleApiAvailability.isGooglePlayServicesAvailable(this)
        return resultCode == ConnectionResult.SUCCESS
    }
    
    /**
     * Создаёт каналы уведомлений (для Android 8.0+)
     *
     * Свои звуки — необязательные файлы res/raw/notification_task и
     * notification_emergency (docs/custom_sounds.md). Их может не быть,
     * поэтому поиск по имени (getIdentifier), а не R.raw.
     */
    @SuppressLint("DiscouragedApi")
    private fun createNotificationChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val notificationManager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            
            // Канал для новых задач с кастомным звуком
            val tasksChannel = NotificationChannel(
                FCMService.CHANNEL_ID_TASKS,
                "Новые задачи",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Уведомления о новых назначенных задачах"
                enableVibration(true)
                vibrationPattern = longArrayOf(0, 300, 200, 300) // Двойная вибрация
                enableLights(true)
                
                // Кастомный звук уведомления (если файл существует)
                val soundResId = resources.getIdentifier("notification_task", "raw", packageName)
                if (soundResId != 0) {
                    val soundUri = Uri.parse("android.resource://$packageName/$soundResId")
                    val audioAttributes = AudioAttributes.Builder()
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                        .build()
                    setSound(soundUri, audioAttributes)
                    Log.d(TAG, "Custom notification sound set")
                } else {
                    Log.d(TAG, "Custom sound not found, using default")
                }
            }
            
            // Канал для аварийных заявок (максимальный приоритет)
            val emergencyChannel = NotificationChannel(
                FCMService.CHANNEL_ID_EMERGENCY,
                "Аварийные заявки",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Срочные уведомления об аварийных заявках"
                enableVibration(true)
                vibrationPattern = longArrayOf(0, 500, 200, 500, 200, 500) // Тройная длинная вибрация
                enableLights(true)
                lightColor = android.graphics.Color.RED
                
                // Кастомный звук для аварийных
                val soundResId = resources.getIdentifier("notification_emergency", "raw", packageName)
                if (soundResId != 0) {
                    val soundUri = Uri.parse("android.resource://$packageName/$soundResId")
                    val audioAttributes = AudioAttributes.Builder()
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                        .build()
                    setSound(soundUri, audioAttributes)
                    Log.d(TAG, "Emergency notification sound set")
                }
            }
            
            // Канал для изменения статуса
            val statusChannel = NotificationChannel(
                FCMService.CHANNEL_ID_STATUS,
                "Изменение статуса",
                NotificationManager.IMPORTANCE_DEFAULT
            ).apply {
                description = "Уведомления об изменении статуса задач"
            }
            
            // Канал для чата
            val chatChannel = NotificationChannel(
                FCMService.CHANNEL_ID_CHAT,
                "Сообщения в чате",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Уведомления о новых сообщениях в чатах"
                enableVibration(true)
                enableLights(true)
            }
            
            notificationManager.createNotificationChannels(listOf(tasksChannel, emergencyChannel, statusChannel, chatChannel))
            Log.d(TAG, "Notification channels created")
        }
    }
    
    /**
     * Регистрирует FCM токен на сервере
     */
    private fun registerFCMToken() {
        Log.d(TAG, "Attempting to get FCM token...")
        
        com.google.firebase.messaging.FirebaseMessaging.getInstance().token.addOnCompleteListener { task ->
            if (!task.isSuccessful) {
                Log.e(TAG, "❌ Failed to get FCM token", task.exception)
                // Включаем WebSocket fallback
                preferences.setRealtimeFallbackEnabled(true)
                startRealtimeFallback()
                return@addOnCompleteListener
            }
            
            val token = task.result
            Log.d(TAG, "✅ FCM Token received")
            
            // Сохраняем локально
            preferences.setFcmToken(token)

            if (!preferences.isLoggedIn()) {
                Log.d(TAG, "Skipping device registration until user is authenticated")
                return@addOnCompleteListener
            }
            
            // Отправляем на сервер
            CoroutineScope(Dispatchers.IO).launch {
                try {
                    val serverUrl = preferences.getFullServerUrl()
                    Log.d(TAG, "📡 Registering device on server: $serverUrl")
                    
                    val dto = deviceRegisterWithInfo(token)
                    Log.d(TAG, "   Device name: ${dto.deviceName}")
                    
                    val response = tasksApi.registerDevice(dto)
                    if (response.isSuccessful) {
                        Log.d(TAG, "✅ Device registered on server successfully")
                        // FCM работает, выключаем WebSocket fallback
                        preferences.setRealtimeFallbackEnabled(false)
                        stopRealtimeFallback()
                    } else {
                        Log.e(TAG, "❌ Failed to register device: ${response.code()} ${response.message()}")
                        Log.e(TAG, "   Error body: ${response.errorBody()?.string()}")
                    }
                } catch (e: Exception) {
                    Log.e(TAG, "❌ Error registering device", e)
                }
            }
        }
    }
    
    /**
     * Запускает фоновый WebSocket сервис для устройств без GMS
     */
    fun startRealtimeFallback() {
        Log.d(TAG, "Starting Realtime Push Service (WebSocket fallback)")
        com.fieldworker.data.realtime.RealtimePushService.startService(this)
    }
    
    /**
     * Останавливает фоновый WebSocket сервис
     */
    fun stopRealtimeFallback() {
        Log.d(TAG, "Stopping Realtime Push Service")
        com.fieldworker.data.realtime.RealtimePushService.stopService(this)
    }
}
