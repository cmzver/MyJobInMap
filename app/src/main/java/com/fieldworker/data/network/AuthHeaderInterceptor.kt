package com.fieldworker.data.network

import com.fieldworker.data.preferences.AppPreferences
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.Interceptor
import okhttp3.Response
import javax.inject.Inject
import javax.inject.Singleton

/**
 * Лёгкий интерцептор, добавляющий `Authorization: Bearer <token>` в запрос,
 * если заголовок ещё не задан вызывающей стороной И целевой хост/порт
 * совпадает с текущим сервером FieldWorker (защита от утечки JWT на сторонние домены).
 *
 * В отличие от [AuthInterceptor], этот не реагирует на 401 и не инициирует logout —
 * для картинок ошибка 401 не должна разлогинивать пользователя.
 */
@Singleton
class AuthHeaderInterceptor @Inject constructor(
    private val prefs: AppPreferences,
) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        if (request.header("Authorization") != null) {
            return chain.proceed(request)
        }
        val serverUrl = prefs.getFullServerUrl().toHttpUrlOrNull()
        val sameOrigin = serverUrl != null &&
            request.url.host.equals(serverUrl.host, ignoreCase = true) &&
            request.url.port == serverUrl.port
        if (!sameOrigin) {
            return chain.proceed(request)
        }
        val token = prefs.getAuthToken() ?: return chain.proceed(request)
        val authorized = request.newBuilder()
            .addHeader("Authorization", "Bearer $token")
            .build()
        return chain.proceed(authorized)
    }
}
