"""
Telegram-бот диспетчер заявок для FieldWorker.

Бот читает сообщения в групповом чате и отправляет их на сервер для парсинга
и создания заявок. Вся логика парсинга находится на сервере.

Поддержка автоназначения: бот в группе "заявки Иванов" автоматически
назначает заявки пользователю ivanov. Маппинг задаётся на сервере или через
переменную окружения GROUP_WORKER_MAP (JSON).
"""

import asyncio
from collections import OrderedDict, deque
import hashlib
import json
import logging
import os
import re
import signal
import threading
import time

import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.error import Conflict, NetworkError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# Загружаем переменные окружения из .env
load_dotenv()


def _parse_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value >= minimum else default
    except ValueError:
        logging.warning("Некорректное число %s=%r, используется %d", name, raw, default)
        return default


def _parse_int_set_env(name: str) -> set[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return set()
    result: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            result.add(int(token))
        except ValueError:
            logging.warning("Пропущен некорректный ID в %s: %r", name, token)
    return result


# ============== КОНФИГУРАЦИЯ ==============
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8001").rstrip("/")
API_TOKEN = os.getenv("API_TOKEN", "").strip()
API_USERNAME = os.getenv("API_USERNAME", "").strip()
API_PASSWORD = os.getenv("API_PASSWORD", "")
API_TOKEN_LOCK = threading.Lock()

# Белые списки доступа (через запятую в .env)
ALLOWED_CHAT_IDS: set[int] = _parse_int_set_env("ALLOWED_CHAT_IDS")
ADMIN_USER_IDS: set[int] = _parse_int_set_env("ADMIN_USER_IDS")

# Ограничения сообщений и антифлуд
MIN_MESSAGE_LENGTH = _parse_int_env("MIN_MESSAGE_LENGTH", 20, minimum=1)
MAX_MESSAGE_LENGTH = _parse_int_env("MAX_MESSAGE_LENGTH", 4000, minimum=100)
BOT_RATE_LIMIT_CALLS = _parse_int_env("BOT_RATE_LIMIT_CALLS", 15, minimum=1)
BOT_RATE_LIMIT_WINDOW = _parse_int_env("BOT_RATE_LIMIT_WINDOW", 60, minimum=5)

# Маппинг "подстрока названия группы" → "username работника"
# Загружается из серверного API, с фолбэком на env-переменную GROUP_WORKER_MAP
_group_worker_raw = os.getenv("GROUP_WORKER_MAP", "")
_ENV_GROUP_WORKER_MAP: dict[str, str] = {}
if _group_worker_raw:
    try:
        parsed_map = json.loads(_group_worker_raw)
        if isinstance(parsed_map, dict):
            _ENV_GROUP_WORKER_MAP = {
                str(k).lower().strip(): str(v).strip()
                for k, v in parsed_map.items()
                if str(k).strip() and str(v).strip()
            }
        else:
            logging.warning("GROUP_WORKER_MAP должен быть JSON-объектом, маппинг пуст")
    except (json.JSONDecodeError, AttributeError) as exc:
        logging.warning("GROUP_WORKER_MAP — невалидный JSON, маппинг пуст: %s", exc)

# Кэш маппинга, загруженного с сервера
_SETTINGS_LOCK = threading.Lock()
_CACHED_BOT_SETTINGS: dict = {}
_CACHE_TIMESTAMP: float = 0.0
CACHE_TTL_SECONDS = _parse_int_env("BOT_CACHE_TTL", 300, minimum=10)

# Переиспользуемая HTTP-сессия (keep-alive + пул соединений)
_HTTP_SESSION = requests.Session()
_STOP_EVENT = threading.Event()
# ==========================================


def _configure_logging() -> None:
    log_format = os.getenv("LOG_FORMAT", "text").strip().lower()
    if log_format == "json":
        class _JsonFormatter(logging.Formatter):
            def format(self, record: logging.LogRecord) -> str:
                payload = {
                    "timestamp": self.formatTime(record, self.datefmt),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                }
                if record.exc_info:
                    payload["exception"] = self.formatException(record.exc_info)
                return json.dumps(payload, ensure_ascii=False)

        handler = logging.StreamHandler()
        handler.setFormatter(_JsonFormatter())
        logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    else:
        logging.basicConfig(
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            level=logging.INFO,
            force=True,
        )


_configure_logging()
# httpx на INFO пишет URL каждого запроса — а в URL Bot API токен бота.
# Плюс getUpdates раз в 10 секунд забивал лог.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


class _BootstrapNoiseFilter(logging.Filter):
    """PTB при недоступном Telegram пишет ERROR с полной трассировкой на
    каждую попытку старта; эту ошибку main() ловит и пишет одной строкой."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (
            record.name.startswith("telegram")
            and "Network Retry Loop (Bootstrap" in record.getMessage()
        )


# На обработчике корня: запись приходит от дочернего логгера PTB, а фильтр
# логгера дочерние записи не видит
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_BootstrapNoiseFilter())


class _SlidingWindowRateLimiter:
    """Потокобезопасный лимитер частоты сообщений на ключ (chat_id / user_id)."""

    def __init__(self, max_calls: int, window_seconds: int, max_keys: int = 2000):
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self.window_seconds
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            else:
                self._hits.move_to_end(key)

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_calls:
                return False

            bucket.append(ts)
            while len(self._hits) > self.max_keys:
                self._hits.popitem(last=False)
            return True


_RATE_LIMITER = _SlidingWindowRateLimiter(
    max_calls=BOT_RATE_LIMIT_CALLS,
    window_seconds=BOT_RATE_LIMIT_WINDOW,
)


def is_chat_allowed(chat_id: int | None) -> bool:
    """Разрешён ли чат для приёма заявок. Если ALLOWED_CHAT_IDS пуст — разрешено всем."""
    if not ALLOWED_CHAT_IDS:
        return True
    return chat_id in ALLOWED_CHAT_IDS


def is_admin_user(user_id: int | None) -> bool:
    """Разрешён ли пользователь для административных команд (/status)."""
    return user_id is not None and user_id in ADMIN_USER_IDS


def _login_for_token() -> str:
    if not API_USERNAME or not API_PASSWORD:
        return ""

    try:
        response = _HTTP_SESSION.post(
            f"{API_BASE_URL}/api/auth/login",
            data={"username": API_USERNAME, "password": API_PASSWORD},
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        token = data.get("access_token", "")
        if not token:
            logger.error("API login succeeded but access_token is missing in response")
            return ""
        return token
    except requests.exceptions.RequestException as exc:
        logger.error("API login failed: %s", type(exc).__name__)
        return ""


def get_api_token(force_refresh: bool = False) -> str:
    global API_TOKEN
    with API_TOKEN_LOCK:
        if API_TOKEN and not force_refresh:
            return API_TOKEN
        if not API_USERNAME or not API_PASSWORD:
            return API_TOKEN if not force_refresh else ""
        token = _login_for_token()
        if token:
            API_TOKEN = token
        return API_TOKEN


def get_api_headers(force_refresh: bool = False) -> dict | None:
    token = get_api_token(force_refresh=force_refresh)
    if not token:
        return None
    return {"Authorization": f"Bearer {token}"}


def _api_request(method: str, path: str, **kwargs) -> requests.Response | None:
    """
    Запрос к API с авторизацией и одной повторной попыткой при 401
    (токен мог истечь — обновляем и повторяем).
    """
    kwargs.setdefault("timeout", 10)
    url = f"{API_BASE_URL}{path}"

    headers = get_api_headers()
    if not headers:
        return None
    resp = _HTTP_SESSION.request(method, url, headers=headers, **kwargs)
    if resp.status_code == 401:
        headers = get_api_headers(force_refresh=True)
        if not headers:
            return None
        resp = _HTTP_SESSION.request(method, url, headers=headers, **kwargs)
    return resp


def _fetch_bot_settings() -> dict:
    """
    Загружает настройки бота с сервера (маппинг групп, флаги).
    Кэширует на CACHE_TTL_SECONDS секунд.
    При ошибке возвращает последний кэш или env-фолбэк.
    """
    global _CACHED_BOT_SETTINGS, _CACHE_TIMESTAMP

    now = time.time()
    with _SETTINGS_LOCK:
        if _CACHED_BOT_SETTINGS and (now - _CACHE_TIMESTAMP) < CACHE_TTL_SECONDS:
            return dict(_CACHED_BOT_SETTINGS)

    try:
        resp = _api_request("GET", "/api/public/telegram-bot/mappings")
        if resp is None:
            raise RuntimeError("No auth headers")
        resp.raise_for_status()
        data = resp.json()
        with _SETTINGS_LOCK:
            _CACHED_BOT_SETTINGS = data
            _CACHE_TIMESTAMP = now
        logger.debug(
            "Настройки бота обновлены с сервера: %d маппингов",
            len(data.get("mappings", {})),
        )
        return dict(data)
    except Exception as exc:
        logger.warning(
            "Не удалось загрузить настройки бота с сервера: %s", type(exc).__name__
        )
        with _SETTINGS_LOCK:
            if _CACHED_BOT_SETTINGS:
                return dict(_CACHED_BOT_SETTINGS)
        return {"enabled": True, "mappings": _ENV_GROUP_WORKER_MAP, "dedup_enabled": True}


def get_group_worker_map() -> dict[str, str]:
    """Получить текущий маппинг группа → работник (из сервера или env)."""
    bot_settings = _fetch_bot_settings()
    return bot_settings.get("mappings", _ENV_GROUP_WORKER_MAP)


# Ограниченный LRU-кэш уже отправленных групп (chat_id → title)
_GROUPS_LOCK = threading.Lock()
_MAX_REPORTED_GROUPS = 500
_REPORTED_GROUPS: OrderedDict[int, str] = OrderedDict()


def _report_group(chat_id: int, title: str) -> None:
    """
    Сообщить серверу о группе, в которой бот находится.
    Отправляет только если группа новая или название изменилось.
    """
    with _GROUPS_LOCK:
        if _REPORTED_GROUPS.get(chat_id) == title:
            _REPORTED_GROUPS.move_to_end(chat_id)
            return
    try:
        resp = _api_request(
            "POST",
            "/api/public/telegram-bot/report-group",
            json={"chat_id": chat_id, "title": title},
            timeout=5,
        )
        if resp is not None and resp.ok:
            with _GROUPS_LOCK:
                _REPORTED_GROUPS[chat_id] = title
                _REPORTED_GROUPS.move_to_end(chat_id)
                while len(_REPORTED_GROUPS) > _MAX_REPORTED_GROUPS:
                    _REPORTED_GROUPS.popitem(last=False)
            logger.debug("Группа зарегистрирована: chat_id=%s", chat_id)
    except Exception as exc:
        logger.debug("Не удалось зарегистрировать группу: %s", type(exc).__name__)


# Маркеры, с которых начинаются ответы самого бота — такие сообщения игнорируем
_BOT_REPLY_PREFIXES = ("✅", "📝", "❌", "⚠️", "📊", "📖", "👋")


def is_potential_task(text: str) -> bool:
    """
    Быстрая проверка, похоже ли сообщение на заявку.
    Не парсит — только проверяет наличие ключевых признаков.
    """
    if len(text) < MIN_MESSAGE_LENGTH or len(text) > MAX_MESSAGE_LENGTH:
        return False

    stripped = text.strip()

    # Игнорируем сообщения, которые выглядят как ответы бота
    if stripped.startswith(_BOT_REPLY_PREFIXES):
        return False

    text_lower = text.lower()

    # Внешний номер диспетчерской (№123456) — где угодно в тексте,
    # даже если сообщение начинается с приветствия.
    if re.search(r"№\s*\d{3,}", stripped):
        return True

    # Явные метки заявки. Слово «заявка» — только как отдельное слово,
    # чтобы переписка вроде «по заявкам можем прописать?» не считалась заявкой.
    if (
        re.search(r"\bзаявка\b", text_lower)
        or "#заявка" in text_lower
        or "адрес:" in text_lower
        or "клиент:" in text_lower
    ):
        return True

    # Признаки адреса
    address_markers = ["ул.", "пр.", "д.", "корп.", "подъезд", "кв."]
    if sum(1 for m in address_markers if m in text_lower) >= 2:
        return True

    return False


def resolve_worker_username(chat_title: str | None) -> str | None:
    """
    Определяет username работника по названию Telegram-группы.
    Ищет совпадение ключей маппинга как подстрок в названии чата.
    """
    if not chat_title:
        return None
    mapping = get_group_worker_map()
    if not mapping:
        return None
    title_lower = chat_title.lower()
    for key, username in mapping.items():
        if key in title_lower:
            return username
    return None


def send_to_server(
    text: str,
    sender: str,
    assigned_username: str | None = None,
) -> dict:
    """
    Отправляет текст на сервер для парсинга и создания заявки.
    """
    payload = {
        "text": text[:MAX_MESSAGE_LENGTH],
        "source": "telegram",
        "sender": sender,
    }
    if assigned_username:
        payload["assigned_username"] = assigned_username

    response = None
    try:
        response = _api_request(
            "POST", "/api/tasks/from-text", json=payload, timeout=15
        )
        if response is None:
            logger.error("API token is not configured for bot and API credentials are missing")
            return {"success": False, "error": "Бот не авторизован на сервере"}
        response.raise_for_status()
        return response.json()
    except requests.exceptions.ConnectionError:
        logger.error("Не удалось подключиться к API серверу")
        return {"success": False, "error": "Сервер недоступен"}
    except requests.exceptions.Timeout:
        logger.error("Таймаут при отправке заявки")
        return {"success": False, "error": "Таймаут сервера"}
    except requests.exceptions.HTTPError as exc:
        logger.error("HTTP ошибка при отправке заявки: %s", type(exc).__name__)
        try:
            error_data = response.json()
            return {
                "success": False,
                "error": error_data.get("detail", f"Ошибка {response.status_code}"),
            }
        except (ValueError, AttributeError):
            code = response.status_code if response is not None else "?"
            return {"success": False, "error": f"Ошибка сервера ({code})"}
    except Exception as exc:
        logger.error("Неизвестная ошибка при отправке заявки: %s", type(exc).__name__)
        return {"success": False, "error": "Внутренняя ошибка при обработке заявки"}


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Обработчик входящих сообщений.
    Проверяет доступ чата, rate limit, настройки и отправляет на сервер.
    """
    if not update.message or not update.message.text:
        return

    # Игнорируем сообщения от самого бота
    if update.message.from_user and update.message.from_user.is_bot:
        return

    chat = update.message.chat
    user = update.message.from_user
    if not is_chat_allowed(chat.id if chat else None):
        logger.warning("Игнорируется сообщение из неразрешённого чата chat_id=%s", getattr(chat, "id", None))
        return

    text = update.message.text

    # Быстрая проверка — похоже ли на заявку
    if not is_potential_task(text):
        return

    # Проверяем, не отключён ли парсер в настройках сервера
    bot_settings = await asyncio.to_thread(_fetch_bot_settings)
    if not bot_settings.get("enabled", True):
        return

    # Антифлуд по чату
    if not _RATE_LIMITER.allow(f"chat:{chat.id}"):
        logger.warning("Превышен лимит сообщений для chat_id=%s", chat.id)
        return

    # Регистрируем группу на сервере (если ещё не отправляли).
    if chat.title and chat.id:
        await asyncio.to_thread(_report_group, chat.id, chat.title)

    # Определяем отправителя
    sender = (
        (user.username or user.first_name or str(user.id))
        if user is not None
        else "unknown"
    )

    # Определяем работника для автоназначения по названию группы
    assigned_username = await asyncio.to_thread(resolve_worker_username, chat.title)

    logger.info(
        "Потенциальная заявка: chat_id=%s len=%d%s",
        chat.id,
        len(text),
        f" → назначение={assigned_username}" if assigned_username else "",
    )

    # Отправляем на сервер для парсинга и создания
    result = await asyncio.to_thread(
        send_to_server, text, sender, assigned_username=assigned_username
    )

    # Формируем ответ
    if result.get("success"):
        task = result.get("task", {})
        task_number = task.get("task_number", "?")
        address = task.get("raw_address", "")
        lat = task.get("lat")
        lon = task.get("lon")
        assigned_name = task.get("assigned_user_name")
        parsed = result.get("parsed_data", {})

        if result.get("updated_existing"):
            reply = f"📝 Заявка {task_number} дополнена комментарием"
        elif lat and lon and lat != 0 and lon != 0:
            reply = (
                f"✅ Заявка {task_number} принята!\n"
                f"📍 Адрес: {address}\n"
                f"🗺 Координаты: {lat:.5f}, {lon:.5f}"
            )
        else:
            reply = (
                f"✅ Заявка {task_number} принята!\n"
                f"📍 Адрес: {address}\n"
                f"⚠️ Координаты не определены"
            )

        if assigned_name:
            reply += f"\n👷 Назначена: {assigned_name}"

        phone = parsed.get("contact_phone")
        if phone:
            reply += f"\n📞 {phone}"
    else:
        error = result.get("error", "Неизвестная ошибка")
        if "Не удалось распознать" in error:
            logger.info(
                "Сообщение не распознано как заявка: chat_id=%s len=%d",
                chat.id,
                len(text),
            )
            return
        reply = f"❌ Ошибка: {error}"

    await update.message.reply_text(reply)


# Подписка заявителя: ссылка со страницы статуса t.me/<бот>?start=<токен>
_SUBSCRIBE_CODE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def _bot_secret() -> str:
    """Чем бот подтверждает себя серверу: хеш собственного токена."""
    return hashlib.sha256(TELEGRAM_BOT_TOKEN.encode()).hexdigest()


def _public_post(path: str, payload: dict) -> requests.Response:
    return _HTTP_SESSION.post(
        f"{API_BASE_URL}/api/public/tasks/{path}",
        json=payload,
        headers={"X-Bot-Secret": _bot_secret()},
        timeout=10,
    )


async def subscribe_applicant(update: Update, code: str) -> None:
    chat_id = str(update.effective_chat.id)
    if not _RATE_LIMITER.allow(f"sub:{chat_id}"):
        await update.message.reply_text("Слишком много запросов. Попробуйте через минуту.")
        return

    try:
        response = await asyncio.to_thread(
            _public_post, "telegram/subscribe", {"code": code, "chat_id": chat_id}
        )
    except requests.exceptions.RequestException as exc:
        logger.error("Подписка на заявку: сервер недоступен (%s)", type(exc).__name__)
        await update.message.reply_text("Сервер недоступен, попробуйте позже.")
        return
    if response.status_code == 404:
        await update.message.reply_text("Ссылка устарела или неверна.")
        return
    if response.status_code == 409:
        await update.message.reply_text("Уведомления в Telegram отключены организацией.")
        return
    if not response.ok:
        logger.error("Подписка на заявку: HTTP %s", response.status_code)
        await update.message.reply_text("Не удалось подписаться, попробуйте позже.")
        return
    try:
        data = response.json()
        number = data["number"]
        status_label = data["status_label"]
    except (ValueError, KeyError, TypeError):
        logger.error("Подписка на заявку: некорректный JSON ответа сервера")
        await update.message.reply_text("Не удалось подписаться, попробуйте позже.")
        return

    text = (
        f"Готово! Сообщу, когда изменится статус заявки {number}.\n"
        f"Сейчас: {status_label}."
    )
    if data.get("url"):
        text += f"\n{data['url']}"
    text += "\n\nОтписаться: /stop"
    await update.message.reply_text(text, disable_web_page_preview=True)


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отписаться от уведомлений обо всех заявках."""
    chat_id = str(update.effective_chat.id)
    if not _RATE_LIMITER.allow(f"stop:{chat_id}"):
        return
    try:
        response = await asyncio.to_thread(
            _public_post,
            "telegram/unsubscribe",
            {"chat_id": chat_id},
        )
        ok = response.ok
    except requests.exceptions.RequestException:
        ok = False
    await update.message.reply_text(
        "Вы отписаны от уведомлений о заявках."
        if ok
        else "Не удалось отписаться, попробуйте позже."
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик команды /start (с кодом — подписка заявителя на заявку)."""
    if context.args and _SUBSCRIBE_CODE.match(context.args[0]):
        await subscribe_applicant(update, context.args[0])
        return
    await update.message.reply_text(
        "👋 Привет! Я бот-диспетчер заявок.\n\n"
        "📝 <b>Поддерживаемые форматы:</b>\n\n"
        "<b>1. Формат диспетчерской:</b>\n"
        "<code>№123456 Текущая. Адрес, подъезд 1. Категория. Описание. кв.45 +79110000000</code>\n\n"
        "<b>2. Свободный формат:</b>\n"
        "<code>Заявка. Клиент: Название. Адрес: Полный адрес. Задача: Описание.</code>\n\n"
        "Я автоматически распознаю заявку и отправлю на сервер.",
        parse_mode="HTML",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик команды /help."""
    await update.message.reply_text(
        "📖 <b>Как создать заявку:</b>\n\n"
        "<b>Формат диспетчерской (автоматический):</b>\n"
        "<code>№1173544 Текущая. Центральная ул., д.3, "
        "Лен. обл. гп. Новоселье, подъезд 1. "
        "Брелки. Не работает брелок. кв.45 +79110000000</code>\n\n"
        "<b>Что распознаётся:</b>\n"
        "• №XXXXXX — номер заявки\n"
        "• Адрес с подъездом\n"
        "• Категория работ\n"
        "• Описание проблемы\n"
        "• Квартира (кв.XX)\n"
        "• Телефон (+7XXXXXXXXXX)\n"
        "• Имя контакта\n\n"
        "<b>Свободный формат:</b>\n"
        "<code>Заявка. Клиент: Магазин. Адрес: Москва, ул. Ленина 1. Задача: Ремонт.</code>\n\n"
        "💡 Парсинг выполняется на сервере.",
        parse_mode="HTML",
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик команды /status — проверка связи с сервером (только для ADMIN_USER_IDS)."""
    user = update.effective_user
    if not is_admin_user(user.id if user else None):
        await update.message.reply_text("⛔ Команда /status доступна только администраторам.")
        return

    if not _RATE_LIMITER.allow(f"status:{user.id}"):
        await update.message.reply_text("Слишком много запросов. Попробуйте позже.")
        return

    try:
        response = await asyncio.to_thread(
            _api_request, "GET", "/api/dashboard/stats", timeout=5
        )
        if response is None:
            await update.message.reply_text("❌ Бот не авторизован на сервере")
            return
        if response.ok:
            stats = response.json()
            await update.message.reply_text(
                "✅ Сервер доступен\n\n"
                f"📊 <b>Статистика заявок:</b>\n"
                f"🔴 Новых: {stats.get('newTasks', 0)}\n"
                f"🟠 В работе: {stats.get('inProgressTasks', 0)}\n"
                f"🟢 Выполнено: {stats.get('completedTasks', 0)}\n"
                f"📋 Всего: {stats.get('totalTasks', 0)}\n\n"
                f"👷 Работников: {stats.get('totalWorkers', 0)} "
                f"(активных: {stats.get('activeWorkers', 0)})",
                parse_mode="HTML",
            )
        else:
            await update.message.reply_text(
                f"⚠️ Сервер вернул ошибку: HTTP {response.status_code}"
            )
    except requests.exceptions.ConnectionError:
        await update.message.reply_text("❌ Сервер недоступен")
    except Exception as exc:
        logger.error("Ошибка в /status: %s", type(exc).__name__)
        await update.message.reply_text("❌ Не удалось получить статус сервера")


def _install_signal_handlers() -> None:
    def _handle_stop(signum, _frame):
        logger.info("Получен сигнал %s — завершаем работу бота", signum)
        _STOP_EVENT.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_stop)
        except (ValueError, OSError):
            pass


def main() -> None:
    """Запуск бота."""
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        logger.error(
            "❌ Токен бота не настроен!\n"
            "   Создайте файл .env и добавьте:\n"
            "   TELEGRAM_BOT_TOKEN=ваш_токен"
        )
        return

    _install_signal_handlers()
    logger.info("🚀 Запуск бота...")
    if not ALLOWED_CHAT_IDS:
        logger.warning(
            "ALLOWED_CHAT_IDS не задан — бот принимает заявки из любых чатов, где состоит"
        )
    if not ADMIN_USER_IDS:
        logger.warning("ADMIN_USER_IDS не задан — команда /status отключена для всех")

    # Telegram недоступен (сеть, блокировка) — не падать с трассировкой и не
    # крутиться в рестартах контейнера, а ждать с нарастающей паузой.
    delay = RETRY_START_SECONDS
    while not _STOP_EVENT.is_set():
        try:
            _build_application().run_polling(
                allowed_updates=Update.ALL_TYPES,
                close_loop=False,
            )
            return
        except NetworkError as exc:  # TimedOut — его подкласс
            logger.warning(
                "Telegram недоступен (%s), повтор через %d с",
                type(exc).__name__,
                delay,
            )
            if _STOP_EVENT.wait(timeout=delay):
                return
            delay = min(delay * 2, RETRY_MAX_SECONDS)


RETRY_START_SECONDS = 30
RETRY_MAX_SECONDS = 600


def _build_application():
    """Приложение с обработчиками — заново на каждую попытку подключения."""

    async def _connected(app) -> None:
        logger.info("✅ Бот подключён к Telegram и готов к работе")

    application = (
        ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(_connected).build()
    )

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("stop", stop_command))

    # Текстовые сообщения (не команды)
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        if isinstance(context.error, Conflict):
            logger.warning("Conflict: другой экземпляр бота уже работает, пропускаю")
            return
        if isinstance(context.error, NetworkError):
            logger.warning("Telegram: сетевой сбой (%s)", type(context.error).__name__)
            return
        logger.error("Необработанная ошибка бота", exc_info=context.error)

    application.add_error_handler(error_handler)
    return application


if __name__ == "__main__":
    main()
