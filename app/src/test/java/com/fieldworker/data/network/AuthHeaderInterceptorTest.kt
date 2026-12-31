package com.fieldworker.data.network

import com.fieldworker.data.preferences.AppPreferences
import io.mockk.every
import io.mockk.mockk
import okhttp3.Interceptor
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class AuthHeaderInterceptorTest {

    @Test
    fun `attaches Bearer token for same server origin`() {
        val prefs = mockk<AppPreferences> {
            every { getFullServerUrl() } returns "https://fw.example.com"
            every { getAuthToken() } returns "secret-jwt"
        }
        val interceptor = AuthHeaderInterceptor(prefs)
        var captured: Request? = null
        val req = Request.Builder().url("https://fw.example.com/api/photos/1.jpg").build()
        val chain = mockk<Interceptor.Chain> {
            every { request() } returns req
            every { proceed(any()) } answers {
                captured = firstArg()
                Response.Builder()
                    .request(firstArg())
                    .protocol(Protocol.HTTP_1_1)
                    .code(200)
                    .message("OK")
                    .body("".toResponseBody())
                    .build()
            }
        }

        interceptor.intercept(chain)
        assertEquals("Bearer secret-jwt", captured?.header("Authorization"))
    }

    @Test
    fun `does not leak Bearer token to external host`() {
        val prefs = mockk<AppPreferences> {
            every { getFullServerUrl() } returns "https://fw.example.com"
            every { getAuthToken() } returns "secret-jwt"
        }
        val interceptor = AuthHeaderInterceptor(prefs)
        var captured: Request? = null
        val req = Request.Builder().url("https://evil.example.org/tracker.png").build()
        val chain = mockk<Interceptor.Chain> {
            every { request() } returns req
            every { proceed(any()) } answers {
                captured = firstArg()
                Response.Builder()
                    .request(firstArg())
                    .protocol(Protocol.HTTP_1_1)
                    .code(200)
                    .message("OK")
                    .body("".toResponseBody())
                    .build()
            }
        }

        interceptor.intercept(chain)
        assertNull(captured?.header("Authorization"))
    }
}
