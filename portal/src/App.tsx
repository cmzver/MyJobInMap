import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import { useLocation } from 'react-router-dom'
import { Toaster } from 'react-hot-toast'
import { Suspense, lazy, useEffect, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useAuthStore } from '@/store/authStore'
import { getHomePathForRole, isOrgAdmin } from '@/config/menuConfig'
import { portalRoutes } from '@/config/portalRoutes'
import { APP_BASENAME } from '@/config/appConfig'
import type { AccessRole } from '@/types/user'
import { normalizeRoleForAccess } from '@/types/user'
import ErrorBoundary from '@/components/ErrorBoundary'
import Spinner from '@/components/Spinner'
import LoginPage from '@/pages/LoginPage'
import DashboardLayout from '@/layouts/DashboardLayout'
import { ROUTER_FUTURE } from '@/config/routerFuture'

// Страницы без входа: акт по ссылке, проверка подлинности и юридические документы
const PublicActPage = lazy(() => import('@/pages/public/PublicActPage'))
const ActVerifyPage = lazy(() => import('@/pages/public/ActVerifyPage'))
const PublicTaskPage = lazy(() => import('@/pages/public/PublicTaskPage'))
const LegalPage = lazy(() => import('@/pages/public/LegalPage'))
// Кабинет клиента (представители УК/ТСЖ) — своя сессия, отдельно от входа сотрудников
const CabinetApp = lazy(() => import('@/pages/cabinet/CabinetApp'))

// Fallback компонент для загрузки
function PageLoader() {
  return (
    <div className="flex items-center justify-center min-h-[400px]">
      <Spinner size="lg" />
    </div>
  )
}

// Компонент защищённого роута с проверкой роли
function ProtectedRoute({
  children,
  allowedRoles,
  excludeOrgAdmin = false,
  requiresOrganization = false,
}: {
  children: React.ReactNode
  allowedRoles?: AccessRole[]
  excludeOrgAdmin?: boolean
  requiresOrganization?: boolean
}) {
  const { isAuthenticated, user } = useAuthStore()
  const location = useLocation()

  if (!isAuthenticated) {
    return <Navigate to="/login" state={{ from: location.pathname + location.search }} replace />
  }

  if (
    allowedRoles &&
    user?.role &&
    !allowedRoles.includes(normalizeRoleForAccess(user.role, user.baseAccess))
  ) {
    return <Navigate to={getHomePathForRole(user.role, user.baseAccess)} replace />
  }

  if (excludeOrgAdmin && user?.role && isOrgAdmin(user.role, user.organizationId)) {
    return <Navigate to={getHomePathForRole(user.role, user.baseAccess)} replace />
  }

  if (requiresOrganization && user?.role && user.organizationId == null) {
    return <Navigate to={getHomePathForRole(user.role, user.baseAccess)} replace />
  }

  return <>{children}</>
}

function App() {
  const queryClient = useQueryClient()
  const { isAuthenticated, user } = useAuthStore()
  const refreshUser = useAuthStore((state) => state.refreshUser)
  const homePath = user?.role ? getHomePathForRole(user.role, user.baseAccess) : '/login'
  const authScopeRef = useRef<string | null>(null)

  // На старте подтягиваем актуальную роль/права (мог измениться состав группы),
  // чтобы навигация и лейбл роли соответствовали серверу без перелогина.
  useEffect(() => {
    if (isAuthenticated) {
      void refreshUser()
    }
  }, [isAuthenticated, refreshUser])

  useEffect(() => {
    const authScope = isAuthenticated
      ? `${user?.id ?? 'anonymous'}:${user?.organizationId ?? 'no-org'}:${user?.role ?? 'no-role'}`
      : 'guest'

    if (authScopeRef.current === null) {
      authScopeRef.current = authScope
      return
    }

    if (authScopeRef.current !== authScope) {
      queryClient.clear()
      authScopeRef.current = authScope
    }
  }, [isAuthenticated, queryClient, user?.id, user?.organizationId, user?.role])

  return (
    <ErrorBoundary>
      <BrowserRouter basename={APP_BASENAME} future={ROUTER_FUTURE}>
        <Toaster
          position="top-right"
          toastOptions={{
            duration: 4000,
            style: {
              background: '#1f2937',
              color: '#fff',
            },
            success: {
              iconTheme: {
                primary: '#16A34A',
                secondary: '#fff',
              },
            },
            error: {
              iconTheme: {
                primary: '#DC2626',
                secondary: '#fff',
              },
            },
          }}
        />
        <Routes>
          {/* Public routes */}
          <Route
            path="/login"
            element={isAuthenticated ? <Navigate to={homePath} replace /> : <LoginPage />}
          />
          <Route
            path="/a/:token"
            element={
              <Suspense fallback={<PageLoader />}>
                <PublicActPage />
              </Suspense>
            }
          />
          <Route
            path="/t/:token"
            element={
              <Suspense fallback={<PageLoader />}>
                <PublicTaskPage />
              </Suspense>
            }
          />
          <Route
            path="/client/*"
            element={
              <Suspense fallback={<PageLoader />}>
                <CabinetApp />
              </Suspense>
            }
          />
          <Route
            path="/acts/verify"
            element={
              <Suspense fallback={<PageLoader />}>
                <ActVerifyPage />
              </Suspense>
            }
          />
          <Route
            path="/legal/privacy"
            element={
              <Suspense fallback={<PageLoader />}>
                <LegalPage kind="privacy" />
              </Suspense>
            }
          />
          <Route
            path="/legal/terms"
            element={
              <Suspense fallback={<PageLoader />}>
                <LegalPage kind="terms" />
              </Suspense>
            }
          />

          {/* Protected routes */}
          <Route
            path="/*"
            element={
              <ProtectedRoute>
                <DashboardLayout>
                  <Suspense fallback={<PageLoader />}>
                    <Routes>
                      <Route index element={<Navigate to={homePath} replace />} />
                      {portalRoutes.map((route) => (
                        <Route
                          key={route.id}
                          path={route.path}
                          element={
                            <ProtectedRoute
                              allowedRoles={route.roles}
                              excludeOrgAdmin={route.excludeOrgAdmin}
                              requiresOrganization={route.requiresOrganization}
                            >
                              {route.redirectTo ? (
                                <Navigate to={route.redirectTo} replace />
                              ) : (
                                route.element
                              )}
                            </ProtectedRoute>
                          }
                        />
                      ))}
                    </Routes>
                  </Suspense>
                </DashboardLayout>
              </ProtectedRoute>
            }
          />
        </Routes>
      </BrowserRouter>
    </ErrorBoundary>
  )
}

export default App
