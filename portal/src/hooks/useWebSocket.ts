/**
 * useWebSocket — React hook для WebSocket уведомлений
 * ====================================================
 * 
 * Подключается к ws://host/ws?token=JWT и слушает события:
 * - task_created, task_updated, task_status_changed
 * - task_assigned, task_assigned_to_me, task_deleted
 * - chat_message, chat_message_edited, chat_message_deleted
 * - chat_reaction, chat_read, chat_typing
 * 
 * Автоматически реконнектится при потере соединения.
 * Инвалидирует React Query кэш при получении события.
 */

import { useEffect, useRef, useCallback } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import type { InfiniteData, QueryClient } from '@tanstack/react-query'
import axios from 'axios'
import { useAuthStore } from '@/store/authStore'
import { refreshAccessToken } from '@/api/client'
import { myTaskKeys } from '@/hooks/useTasks'
import { commentKeys } from '@/hooks/useComments'
import { chatApi } from '@/api/chat'
import { chatKeys } from '@/hooks/useChat'
import {
  appendMessageToCache,
  bumpConversationListCache,
  getMaxCachedMessageId,
  isConversationMuted,
  markMessageDeletedInCache,
  patchMessageInCache,
  replaceMessageInCache,
} from '@/utils/chatCache'
import type { MessageListResponse, MessageResponse } from '@/types/chat'
import toast from 'react-hot-toast'

export interface WsEvent {
  type: string
  data: Record<string, unknown>
  timestamp: string
}

type ChatTypingHandler = (conversationId: number, userId: number, isTyping: boolean) => void
type ChatReadHandler = (conversationId: number, userId: number, lastMessageId: number) => void

const RECONNECT_DELAY_MS = 3000
const MAX_RECONNECT_DELAY_MS = 30000
const PING_INTERVAL_MS = 30000

// Глобальный ref на WS для отправки из компонентов
let globalWs: WebSocket | null = null
let chatTypingListeners: ChatTypingHandler[] = []
let chatReadListeners: ChatReadHandler[] = []
// Открытый сейчас чат — чтобы не считать его непрочитанным и не спамить тостами.
let activeChatConversationId: number | null = null

export function sendWsMessage(message: Record<string, unknown>) {
  if (globalWs?.readyState === WebSocket.OPEN) {
    globalWs.send(JSON.stringify(message))
  }
}

/** Сообщить WS-слою, какой чат открыт (null — ни одного). */
export function setActiveChatConversation(conversationId: number | null) {
  activeChatConversationId = conversationId
}

export function onChatTyping(handler: ChatTypingHandler) {
  chatTypingListeners.push(handler)
  return () => {
    chatTypingListeners = chatTypingListeners.filter(h => h !== handler)
  }
}

export function onChatRead(handler: ChatReadHandler) {
  chatReadListeners.push(handler)
  return () => {
    chatReadListeners = chatReadListeners.filter(h => h !== handler)
  }
}

/**
 * Catch-up после реконнекта WS: пока соединение было разорвано, события не
 * приходили. Авторитетный список чатов перезапрашиваем (превью/непрочитанные/
 * новые чаты), а для каждого уже открытого чата дотягиваем сообщения новее
 * последнего известного id. Если пропущено больше страницы — полный рефетч,
 * чтобы не получить дыру в истории.
 */
async function reconnectSync(qc: QueryClient): Promise<void> {
  // События заявок за время обрыва потеряны — списки и карта перечитываются
  void qc.invalidateQueries({ queryKey: ['tasks'] })
  void qc.invalidateQueries({ queryKey: myTaskKeys.all })
  void qc.invalidateQueries({ queryKey: chatKeys.conversationsRoot() })

  const cached = qc.getQueriesData<InfiniteData<MessageListResponse>>({
    queryKey: chatKeys.messagesRoot(),
  })
  for (const [key] of cached) {
    const convId = key[key.length - 1]
    if (typeof convId !== 'number') continue
    const afterId = getMaxCachedMessageId(qc, convId)
    if (afterId == null) continue
    try {
      const res = await chatApi.getMessagesAfter(convId, afterId)
      if (res.has_more) {
        void qc.invalidateQueries({ queryKey: chatKeys.messages(convId) })
      } else {
        for (const message of res.items) appendMessageToCache(qc, convId, message)
      }
    } catch {
      // Сбой catch-up — безопасный фолбэк на полный рефетч истории чата.
      void qc.invalidateQueries({ queryKey: chatKeys.messages(convId) })
    }
  }
}

/**
 * Инвалидация кэша по событию заявки. Детальная карточка, карта, календарь и
 * маршрут дня живут под префиксом ['tasks']; «Мои заявки» — отдельно.
 * Смена статуса пишет в ленту системный комментарий — ленту тоже перечитываем;
 * создание/смена статуса/удаление меняют цифры дашборда (['analytics']).
 */
export function invalidateForTaskEvent(qc: QueryClient, type: string, data: Record<string, unknown>) {
  void qc.invalidateQueries({ queryKey: ['tasks'] })
  void qc.invalidateQueries({ queryKey: myTaskKeys.all })
  if (type === 'task_created' || type === 'task_status_changed' || type === 'task_deleted') {
    void qc.invalidateQueries({ queryKey: ['analytics'] })
  }
  if (type === 'task_status_changed' && typeof data.task_id === 'number') {
    void qc.invalidateQueries({ queryKey: commentKeys.list(data.task_id) })
  }
}

export function useWebSocket() {
  const { token, isAuthenticated, user } = useAuthStore()
  const currentUserId = user?.id ?? 0
  const queryClient = useQueryClient()
  const wsRef = useRef<WebSocket | null>(null)
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pingTimerRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const reconnectDelayRef = useRef(RECONNECT_DELAY_MS)
  // false до первого успешного onopen; последующие open — это реконнект.
  const hasConnectedRef = useRef(false)

  const handleMessage = useCallback(
    (event: MessageEvent) => {
      try {
        const data = JSON.parse(event.data) as WsEvent
        if (data.type === 'pong') return

        // Инвалидируем кэш React Query при обновлении данных
        switch (data.type) {
          case 'task_created':
          case 'task_status_changed':
          case 'task_updated':
          case 'task_assigned':
          case 'task_assigned_to_me':
          case 'task_deleted':
            invalidateForTaskEvent(queryClient, data.type, data.data)
            if (data.type === 'task_created') {
              toast('📋 Новая заявка: ' + (data.data.task_number ?? ''), { icon: '🆕' })
            } else if (data.type === 'task_assigned_to_me') {
              toast('📌 Вам назначена заявка: ' + (data.data.task_number ?? ''), { icon: '👤' })
            }
            break

          // Клиент подписал акт по ссылке — без участия сотрудника
          case 'act_updated':
            queryClient.invalidateQueries({ queryKey: ['acts'] })
            if (typeof data.data.task_id === 'number') {
              queryClient.invalidateQueries({ queryKey: commentKeys.list(data.data.task_id) })
            }
            if (data.data.status === 'signed') {
              toast.success(`Клиент подписал акт №${String(data.data.number ?? '')}`)
            }
            break

          // ===== Chat events =====
          // Событие несёт полный MessageResponse → патчим кэш на месте,
          // без рефетча истории сообщений.
          case 'chat_message': {
            const message = data.data as unknown as MessageResponse
            const convId = message.conversation_id
            if (typeof convId !== 'number') break
            const isActive = convId === activeChatConversationId
            const mentionsMe = (message.mentions ?? []).some((m) => m.user_id === currentUserId)
            appendMessageToCache(queryClient, convId, message)
            bumpConversationListCache(queryClient, message, {
              incrementUnread: !isActive,
              mentionsMe,
            })
            // Тост — только для неоткрытого и незамьюченного чата.
            // Личное упоминание показываем даже в mute-чате (важное событие).
            if (!isActive && (mentionsMe || !isConversationMuted(queryClient, convId))) {
              if (mentionsMe) {
                toast(`💬 Вас упомянули: ${message.sender_name}`, { icon: '@', duration: 3000 })
              } else {
                toast('💬 Новое сообщение', { icon: '✉️', duration: 2000 })
              }
            }
            break
          }

          case 'chat_message_edited': {
            const convId = data.data.conversation_id as number | undefined
            if (typeof convId !== 'number') break
            if (data.data.message) {
              // Полное сообщение (например, после загрузки вложения) — замена целиком.
              replaceMessageInCache(queryClient, convId, data.data.message as unknown as MessageResponse)
            } else if (typeof data.data.message_id === 'number') {
              patchMessageInCache(queryClient, convId, data.data.message_id, {
                text: (data.data.text as string | null) ?? null,
                is_edited: true,
              })
            }
            break
          }

          case 'chat_message_deleted': {
            const convId = data.data.conversation_id as number | undefined
            if (typeof convId === 'number' && typeof data.data.message_id === 'number') {
              markMessageDeletedInCache(queryClient, convId, data.data.message_id)
            }
            // Превью чата могло смениться → лёгкая инвалидация списка (удаление редко).
            queryClient.invalidateQueries({ queryKey: chatKeys.conversationsRoot() })
            break
          }

          case 'chat_reaction':
            // Реакция несёт только emoji/user_id/action (без user_names) — патч
            // невозможен без рефетча; реакции редки, поэтому invalidate допустим.
            queryClient.invalidateQueries({ queryKey: chatKeys.messages(data.data.conversation_id as number) })
            break

          case 'chat_read':
            // Чужое прочтение не меняет мои счётчики — только read-receipts.
            if (
              typeof data.data.conversation_id === 'number' &&
              typeof data.data.user_id === 'number' &&
              typeof data.data.last_message_id === 'number'
            ) {
              chatReadListeners.forEach((handler) => handler(
                data.data.conversation_id as number,
                data.data.user_id as number,
                data.data.last_message_id as number,
              ))
            }
            break

          case 'chat_typing': {
            const convId = data.data.conversation_id as number
            const userId = data.data.user_id as number
            const isTyping = data.data.is_typing as boolean
            chatTypingListeners.forEach(h => h(convId, userId, isTyping))
            break
          }

          case 'chat_conversation_updated': {
            const convId = data.data.conversation_id as number | undefined
            const action = data.data.action as string | undefined
            queryClient.invalidateQueries({ queryKey: ['chat', 'conversations'] })
            if (typeof convId === 'number') {
              queryClient.invalidateQueries({ queryKey: ['chat', 'conversation', convId] })
              if (action !== 'conversation_renamed' && action !== 'conversation_updated') {
                queryClient.invalidateQueries({ queryKey: ['chat', 'messages', convId] })
              }
            }
            switch (action) {
              case 'conversation_renamed':
                toast('Чат переименован', { icon: '✏️', duration: 2000 })
                break
              case 'member_added':
                toast('В чат добавлен участник', { icon: '➕', duration: 2000 })
                break
              case 'member_removed':
                toast('Состав чата обновлён', { icon: '👥', duration: 2000 })
                break
              case 'member_role_updated':
                toast('Роль участника изменена', { icon: '🛡️', duration: 2000 })
                break
              case 'ownership_transferred':
                toast('Сменился владелец чата', { icon: '👑', duration: 2000 })
                break
            }
            break
          }

          case 'notification_created':
            queryClient.invalidateQueries({ queryKey: ['notifications'] })
            queryClient.invalidateQueries({ queryKey: ['support'] })
            if (data.data.type === 'support') {
              toast('Обновление по тикету поддержки', { icon: '🛟', duration: 2000 })
            }
            break

          default:
            // Для неизвестных типов — общая инвалидация
            break
        }
      } catch {
        // ignore parse errors
      }
    },
    [queryClient, currentUserId],
  )

  const connect = useCallback(() => {
    // Замыкание со старым токеном (реконнект, запланированный до обновления) —
    // соединение со свежим токеном уже открыл эффект.
    if (!isAuthenticated || !token || wsRef.current || token !== useAuthStore.getState().token) return

    // Определяем URL WebSocket
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const wsUrl = `${protocol}//${window.location.host}/ws?token=${encodeURIComponent(token)}`

    try {
      const ws = new WebSocket(wsUrl)
      let opened = false
      wsRef.current = ws
      globalWs = ws

      ws.onopen = () => {
        opened = true
        reconnectDelayRef.current = RECONNECT_DELAY_MS // reset delay on success

        // Реконнект (не первый коннект) → дотянуть пропущенное за время обрыва.
        if (hasConnectedRef.current) {
          void reconnectSync(queryClient)
        }
        hasConnectedRef.current = true

        // Запускаем ping/pong keepalive
        pingTimerRef.current = setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'ping' }))
          }
        }, PING_INTERVAL_MS)
      }

      ws.onmessage = handleMessage

      ws.onclose = () => {
        // Сокет закрыл cleanup эффекта (новый токен, логаут, размонтирование):
        // onclose приходит асинхронно, когда wsRef/ping уже принадлежат новому
        // соединению, — не трогаем их и не планируем «зомби»-реконнект.
        if (wsRef.current !== ws) return
        wsRef.current = null
        globalWs = null
        if (pingTimerRef.current) {
          clearInterval(pingTimerRef.current)
          pingTimerRef.current = null
        }

        // Автоматический реконнект с exponential backoff (живое состояние стора,
        // а не захваченное в замыкании).
        if (!useAuthStore.getState().isAuthenticated) return
        reconnectTimerRef.current = setTimeout(() => {
          reconnectDelayRef.current = Math.min(
            reconnectDelayRef.current * 2,
            MAX_RECONNECT_DELAY_MS,
          )
          if (opened) {
            connect()
            return
          }
          // Рукопожатие отвергнуто — обычно access-токен истёк, пока вкладка
          // простаивала без запросов (сервер отвечает 403 до accept, браузер код
          // не показывает). Новый токен перезапустит эффект, а с ним соединение.
          const tokenBefore = useAuthStore.getState().token
          refreshAccessToken().catch((error: unknown) => {
            const status = axios.isAxiosError(error) ? error.response?.status : undefined
            const sessionDead = status === 401 || status === 403
            if (sessionDead && useAuthStore.getState().token === tokenBefore) {
              useAuthStore.getState().logout()
            } else {
              connect()
            }
          })
        }, reconnectDelayRef.current)
      }

      ws.onerror = () => {
        // onclose будет вызван автоматически после onerror
      }
    } catch {
      // Ошибка создания WebSocket — retry
      reconnectTimerRef.current = setTimeout(connect, reconnectDelayRef.current)
    }
  }, [isAuthenticated, token, handleMessage, queryClient])

  useEffect(() => {
    connect()

    return () => {
      if (reconnectTimerRef.current) {
        clearTimeout(reconnectTimerRef.current)
      }
      if (pingTimerRef.current) {
        clearInterval(pingTimerRef.current)
      }
      if (wsRef.current) {
        wsRef.current.close()
        wsRef.current = null
        globalWs = null
      }
    }
  }, [connect])
}
