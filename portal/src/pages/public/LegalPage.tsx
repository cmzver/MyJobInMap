import { Link } from 'react-router-dom'
import { ArrowLeft, FileText, ShieldCheck } from 'lucide-react'
import { usePublicLoginBranding } from '@/hooks/useSettings'

interface LegalPageProps {
  kind: 'privacy' | 'terms'
}

export default function LegalPage({ kind }: LegalPageProps) {
  const { data: branding } = usePublicLoginBranding()
  const appName = branding?.appName || 'FieldWorker'
  const orgName = branding?.organizationName || appName
  const supportEmail = branding?.supportEmail || 'support@fieldworker.local'
  const supportPhone = branding?.supportPhone

  const isPrivacy = kind === 'privacy'

  return (
    <div className="min-h-screen bg-gray-50 px-4 py-10 text-gray-900 dark:bg-gray-950 dark:text-gray-100">
      <div className="mx-auto max-w-3xl rounded-xl border border-gray-200 bg-white p-6 shadow-sm dark:border-gray-800 dark:bg-gray-900 sm:p-8">
        <div className="mb-6 flex items-center justify-between gap-4 border-b border-gray-200 pb-4 dark:border-gray-800">
          <div className="flex items-center gap-3">
            {isPrivacy ? (
              <ShieldCheck className="h-6 w-6 text-primary-600 dark:text-primary-400" />
            ) : (
              <FileText className="h-6 w-6 text-primary-600 dark:text-primary-400" />
            )}
            <div>
              <h1 className="text-xl font-semibold">
                {isPrivacy
                  ? 'Политика обработки персональных данных'
                  : 'Пользовательское соглашение (Публичная оферта)'}
              </h1>
              <p className="text-xs text-gray-500 dark:text-gray-400">
                {orgName} · Редакция от 31.12.2026
              </p>
            </div>
          </div>
          <Link
            to="/login"
            className="inline-flex items-center gap-1.5 text-sm font-medium text-primary-600 hover:underline dark:text-primary-400"
          >
            <ArrowLeft className="h-4 w-4" />
            Назад
          </Link>
        </div>

        {isPrivacy ? (
          <div className="space-y-4 text-sm leading-relaxed text-gray-700 dark:text-gray-300">
            <section className="space-y-2">
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                1. Общие положения
              </h2>
              <p>
                Настоящая Политика определяет порядок обработки и защиты персональных данных
                пользователей системы {appName} (оператор — {orgName}) в соответствии с
                Федеральным законом от 27.07.2006 № 152-ФЗ «О персональных данных».
              </p>
            </section>

            <section className="space-y-2">
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                2. Состав обрабатываемых данных и цели
              </h2>
              <p>
                Обрабатываются только данные, необходимые для организации выездного обслуживания,
                диспетчеризации заявок, составления актов выполненных работ и уведомлений: ФИО,
                контактный телефон, электронная почта, служебная роль, адреса обслуживаемых объектов
                и журналы безопасности (IP-адрес, время входа).
              </p>
            </section>

            <section className="space-y-2">
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                3. Хранение и защита данных
              </h2>
              <p>
                Доступ к данным разграничен по организациям и ролям. Передача данных выполняется по
                защищённому протоколу HTTPS/TLS, пароли хранятся исключительно в виде криптографических
                хэшей (bcrypt), а сессии защищены HttpOnly-cookie и проверкой CSRF.
              </p>
            </section>

            <section className="space-y-2">
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                4. Права субъекта персональных данных
              </h2>
              <p>
                Авторизованный пользователь вправе в любой момент выгрузить копию своих персональных
                данных в формате JSON либо инициировать деактивацию и обезличивание учётной записи в
                разделе «Профиль → Персональные данные», а также направить обращение оператору.
              </p>
            </section>
          </div>
        ) : (
          <div className="space-y-4 text-sm leading-relaxed text-gray-700 dark:text-gray-300">
            <section className="space-y-2">
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                1. Предмет соглашения
              </h2>
              <p>
                Настоящее соглашение регулирует порядок использования веб-портала, кабинета клиента
                и мобильного приложения {appName}, предоставляемых {orgName} для учёта и выполнения
                выездных заявок.
              </p>
            </section>

            <section className="space-y-2">
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                2. Права и обязанности сторон
              </h2>
              <p>
                Пользователь обязуется сохранять конфиденциальность учётных данных, не передавать
                доступ третьим лицам и не предпринимать попыток несанкционированного доступа к
                данным других организаций. Оператор обеспечивает доступность сервиса, резервное
                копирование и техническую поддержку.
              </p>
            </section>

            <section className="space-y-2">
              <h2 className="text-base font-semibold text-gray-900 dark:text-white">
                3. Электронные акты и уведомления
              </h2>
              <p>
                Подписание актов выполненных работ по уникальной ссылке или в кабинете клиента
                фиксируется с указанием времени, идентификатора документа и контрольных реквизитов.
              </p>
            </section>
          </div>
        )}

        <div className="mt-8 flex flex-wrap items-center justify-between gap-3 border-t border-gray-200 pt-4 text-xs text-gray-500 dark:border-gray-800 dark:text-gray-400">
          <div>
            Контакты оператора: {supportEmail}
            {supportPhone ? ` · ${supportPhone}` : ''}
          </div>
          <div className="flex gap-4">
            <Link to="/legal/privacy" className="hover:underline">
              Политика конфиденциальности
            </Link>
            <Link to="/legal/terms" className="hover:underline">
              Оферта
            </Link>
          </div>
        </div>
      </div>
    </div>
  )
}
