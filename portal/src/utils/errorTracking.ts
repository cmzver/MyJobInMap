/**
 * Лёгкий опциональный клиент отправки ошибок в Sentry / GlitchTip
 * без тяжёлых внешних зависимостей. Активируется только при заданной
 * переменной окружения VITE_SENTRY_DSN.
 */

interface ParsedDsn {
  endpoint: string
  publicKey: string
}

function parseDsn(raw: string): ParsedDsn | null {
  try {
    const url = new URL(raw.trim())
    const publicKey = url.username
    const projectId = url.pathname.replace(/^\/+/, '').split('/').pop()
    if (!publicKey || !projectId) return null
    const basePath = url.pathname.replace(/\/[^/]+$/, '')
    return {
      endpoint: `${url.protocol}//${url.host}${basePath}/api/${projectId}/store/`,
      publicKey,
    }
  } catch {
    return null
  }
}

const dsnRaw = (import.meta.env.VITE_SENTRY_DSN as string | undefined) ?? ''
const parsedDsn = dsnRaw ? parseDsn(dsnRaw) : null

export function reportError(error: unknown, context?: Record<string, unknown>): void {
  if (!parsedDsn) return

  const err = error instanceof Error ? error : new Error(String(error))
  const payload = {
    platform: 'javascript',
    level: 'error',
    environment: import.meta.env.MODE,
    message: err.message,
    exception: {
      values: [
        {
          type: err.name || 'Error',
          value: err.message,
        },
      ],
    },
    extra: context,
    request: {
      url: typeof window !== 'undefined' ? window.location.href : undefined,
    },
  }

  const authHeader = `Sentry sentry_version=7, sentry_client=fieldworker-portal/1.0, sentry_key=${parsedDsn.publicKey}`
  void fetch(parsedDsn.endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Sentry-Auth': authHeader,
    },
    body: JSON.stringify(payload),
    keepalive: true,
  }).catch(() => {
    // Ошибка доставки телеметрии не должна ломать UI
  })
}

export function initGlobalErrorTracking(): void {
  if (!parsedDsn || typeof window === 'undefined') return
  window.addEventListener('error', (event) => {
    reportError(event.error ?? event.message, { source: 'window.onerror' })
  })
  window.addEventListener('unhandledrejection', (event) => {
    reportError(event.reason, { source: 'unhandledrejection' })
  })
}
