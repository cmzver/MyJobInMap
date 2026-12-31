/**
 * FieldWorker k6 Load Test
 * ========================
 * Smoke / load-профиль для проверки API и масштабирования WEB_CONCURRENCY > 1.
 *
 * Запуск:
 *   BASE_URL=http://127.0.0.1:8001 USERNAME=admin PASSWORD=secret k6 run scripts/loadtest.js
 *
 * Профили:
 *   STAGE=smoke  (по умолчанию: 5 VUs, 30s)
 *   STAGE=load   (25 VUs, 2m — проверка p95 и пула БД)
 */

import http from 'k6/http'
import { check, sleep } from 'k6'

const BASE_URL = (__ENV.BASE_URL || 'http://127.0.0.1:8001').replace(/\/$/, '')
const USERNAME = __ENV.USERNAME || 'admin'
const PASSWORD = __ENV.PASSWORD || 'admin'
const STAGE = __ENV.STAGE || 'smoke'

export const options = {
  stages:
    STAGE === 'load'
      ? [
          { duration: '20s', target: 10 },
          { duration: '60s', target: 25 },
          { duration: '20s', target: 0 },
        ]
      : [
          { duration: '10s', target: 5 },
          { duration: '20s', target: 5 },
          { duration: '5s', target: 0 },
        ],
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<500', 'p(99)<1200'],
  },
}

export function setup() {
  const health = http.get(`${BASE_URL}/health/ready`)
  check(health, { 'ready 200': (r) => r.status === 200 })

  const loginRes = http.post(
    `${BASE_URL}/api/auth/login`,
    `username=${encodeURIComponent(USERNAME)}&password=${encodeURIComponent(PASSWORD)}`,
    { headers: { 'Content-Type': 'application/x-www-form-urlencoded' } },
  )
  check(loginRes, { 'login 200': (r) => r.status === 200 })
  const token = loginRes.json('access_token')
  if (!token) {
    throw new Error(`Login failed: HTTP ${loginRes.status} ${loginRes.body}`)
  }
  return { token }
}

export default function (data) {
  const headers = { Authorization: `Bearer ${data.token}` }

  const tasksRes = http.get(`${BASE_URL}/api/tasks?page=1&size=20`, { headers })
  check(tasksRes, { 'tasks 200': (r) => r.status === 200 })

  const addrRes = http.get(`${BASE_URL}/api/addresses?page=1&size=20`, { headers })
  check(addrRes, { 'addresses 200': (r) => r.status === 200 })

  const notifRes = http.get(`${BASE_URL}/api/notifications`, { headers })
  check(notifRes, { 'notifications 200': (r) => r.status === 200 })

  const meRes = http.get(`${BASE_URL}/api/auth/me`, { headers })
  check(meRes, { 'auth/me 200': (r) => r.status === 200 })

  sleep(0.5)
}
