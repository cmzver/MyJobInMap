/**
 * Утилиты клиентской безопасности: экранирование HTML, CSRF double-submit,
 * валидация внешних URL и клиентская проверка размера загружаемых файлов.
 */

const HTML_ESCAPE_MAP: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}

export function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (ch) => HTML_ESCAPE_MAP[ch] ?? ch)
}

export function getCsrfToken(cookieName = 'fw_csrf_token'): string | null {
  if (typeof document === 'undefined' || !document.cookie) return null
  const prefix = `${cookieName}=`
  for (const rawPart of document.cookie.split(';')) {
    const part = rawPart.trim()
    if (part.startsWith(prefix)) {
      return decodeURIComponent(part.slice(prefix.length))
    }
  }
  return null
}

export function sanitizeExternalUrl(url: string | null | undefined): string | null {
  if (!url) return null
  try {
    const parsed = new URL(url, typeof window !== 'undefined' ? window.location.origin : 'https://localhost')
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href
    }
    return null
  } catch {
    return null
  }
}

export function isFileWithinSizeLimit(file: File, maxMb: number): boolean {
  return file.size > 0 && file.size <= maxMb * 1024 * 1024
}
