import axios, { type InternalAxiosRequestConfig } from 'axios'
// Цикл authStore → client безопасен: стор читается только внутри колбэков.
import { useAuthStore } from '@/store/authStore'
import { getCsrfToken } from '@/utils/security'

const apiClient = axios.create({
  baseURL: '/api',
  withCredentials: true,
  headers: { 'Content-Type': 'application/json' },
})
let refreshPromise: Promise<string> | null = null

export function refreshAccessToken(): Promise<string> {
  if (!refreshPromise) {
    refreshPromise = (async () => {
      const tokenBefore = useAuthStore.getState().token
      const csrf = getCsrfToken()
      const { data } = await axios.post<{ access_token: string }>(
        '/api/auth/refresh',
        undefined,
        {
          withCredentials: true,
          headers: csrf ? { 'X-CSRF-Token': csrf } : undefined,
        },
      )
      // Если пользователь успел разлогиниться/перелогиниться во время refresh
      if (
        !useAuthStore.getState().isAuthenticated ||
        useAuthStore.getState().token !== tokenBefore
      ) {
        throw new Error('Сессия изменена')
      }
      useAuthStore.setState({ token: data.access_token })
      return data.access_token
    })().finally(() => {
      refreshPromise = null
    })
  }
  return refreshPromise
}

apiClient.interceptors.request.use((config) => {
  const token = useAuthStore.getState().token
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

apiClient.interceptors.response.use(
  (response) => response,
  async (error) => {
    const config = error.config as
      | (InternalAxiosRequestConfig & { _retried?: boolean })
      | undefined
    if (
      error.response?.status !== 401 ||
      !config ||
      ['/auth/login', '/auth/refresh', '/auth/logout'].includes(config.url ?? '')
    ) {
      return Promise.reject(error)
    }
    if (config._retried) {
      if (config.headers.Authorization === `Bearer ${useAuthStore.getState().token}`) {
        useAuthStore.getState().logout()
      }
      return Promise.reject(error)
    }
    const latestToken = useAuthStore.getState().token
    config._retried = true
    try {
      const token =
        latestToken && config.headers.Authorization !== `Bearer ${latestToken}`
          ? latestToken
          : await refreshAccessToken()
      config.headers.Authorization = `Bearer ${token}`
      return apiClient(config)
    } catch (refreshError) {
      const status = axios.isAxiosError(refreshError)
        ? refreshError.response?.status
        : undefined
      const invalidRefresh = status === 401 || status === 403
      if (invalidRefresh && useAuthStore.getState().token === latestToken) {
        useAuthStore.getState().logout()
      }
      return Promise.reject(refreshError)
    }
  },
)

export default apiClient
