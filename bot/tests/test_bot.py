"""Юнит-тесты Telegram-бота FieldWorker (stdlib unittest — не требует доп. зависимостей)."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
SPEC = importlib.util.spec_from_file_location("fieldworker_bot", BOT_PATH)
bot = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(bot)


def _make_update(text: str = "", chat_id: int = -1001, user_id: int = 42, is_bot: bool = False):
    reply_text = AsyncMock()
    user = SimpleNamespace(id=user_id, username="tester", first_name="Test", is_bot=is_bot)
    chat = SimpleNamespace(id=chat_id, title="Заявки Иванов")
    message = SimpleNamespace(text=text, from_user=user, chat=chat, reply_text=reply_text)
    return SimpleNamespace(
        message=message,
        effective_chat=chat,
        effective_user=user,
    )


class TestBotHelpers(unittest.TestCase):
    def test_is_potential_task_bounds_and_markers(self):
        self.assertFalse(bot.is_potential_task("коротко"))
        self.assertFalse(bot.is_potential_task("x" * (bot.MAX_MESSAGE_LENGTH + 1)))
        self.assertFalse(bot.is_potential_task("✅ Заявка 123 принята! длинный текст ответа бота"))
        self.assertTrue(bot.is_potential_task("№123456 Текущая. ул. Ленина д. 5 подъезд 1"))
        self.assertTrue(bot.is_potential_task("Заявка. Адрес: ул. Мира, д. 10, кв. 2"))

    def test_rate_limiter_enforces_window(self):
        limiter = bot._SlidingWindowRateLimiter(max_calls=2, window_seconds=60)
        self.assertTrue(limiter.allow("chat:1", now=100.0))
        self.assertTrue(limiter.allow("chat:1", now=110.0))
        self.assertFalse(limiter.allow("chat:1", now=120.0))
        self.assertTrue(limiter.allow("chat:1", now=161.0))

    def test_chat_and_admin_whitelists(self):
        with patch.object(bot, "ALLOWED_CHAT_IDS", {-1001}):
            self.assertTrue(bot.is_chat_allowed(-1001))
            self.assertFalse(bot.is_chat_allowed(-9999))
        with patch.object(bot, "ADMIN_USER_IDS", {777}):
            self.assertTrue(bot.is_admin_user(777))
            self.assertFalse(bot.is_admin_user(42))
            self.assertFalse(bot.is_admin_user(None))


class TestBotHandlers(unittest.TestCase):
    def test_status_rejects_non_admin(self):
        update = _make_update(user_id=100)
        ctx = SimpleNamespace(args=[])
        with patch.object(bot, "ADMIN_USER_IDS", {777}):
            asyncio.run(bot.status_command(update, ctx))
        update.message.reply_text.assert_awaited_once()
        reply = update.message.reply_text.call_args.args[0]
        self.assertIn("только администраторам", reply)

    def test_status_hides_api_url_and_raw_errors(self):
        update = _make_update(user_id=777)
        ctx = SimpleNamespace(args=[])
        fake_resp = MagicMock(ok=True)
        fake_resp.json.return_value = {"totalTasks": 10, "newTasks": 2}
        with (
            patch.object(bot, "ADMIN_USER_IDS", {777}),
            patch.object(bot, "_api_request", return_value=fake_resp),
        ):
            asyncio.run(bot.status_command(update, ctx))
        reply = update.message.reply_text.call_args.args[0]
        self.assertNotIn(bot.API_BASE_URL, reply)
        self.assertIn("Всего: 10", reply)

    def test_handle_message_blocks_disallowed_chat(self):
        update = _make_update(
            text="№123456 Текущая. ул. Ленина, д. 5, кв. 10. Не работает домофон.",
            chat_id=-9999,
        )
        ctx = SimpleNamespace(args=[])
        with (
            patch.object(bot, "ALLOWED_CHAT_IDS", {-1001}),
            patch.object(bot, "send_to_server") as send_mock,
        ):
            asyncio.run(bot.handle_message(update, ctx))
        send_mock.assert_not_called()

    def test_handle_message_respects_disabled_flag(self):
        update = _make_update(
            text="№123456 Текущая. ул. Ленина, д. 5, кв. 10. Не работает домофон.",
            chat_id=-1001,
        )
        ctx = SimpleNamespace(args=[])
        with (
            patch.object(bot, "ALLOWED_CHAT_IDS", {-1001}),
            patch.object(bot, "_fetch_bot_settings", return_value={"enabled": False, "mappings": {}}),
            patch.object(bot, "send_to_server") as send_mock,
        ):
            asyncio.run(bot.handle_message(update, ctx))
        send_mock.assert_not_called()

    def test_subscribe_handles_invalid_json(self):
        update = _make_update(chat_id=555)
        fake_resp = MagicMock(ok=True, status_code=200)
        fake_resp.json.side_effect = ValueError("not json")
        with patch.object(bot, "_public_post", return_value=fake_resp):
            asyncio.run(bot.subscribe_applicant(update, "A" * 24))
        reply = update.message.reply_text.call_args.args[0]
        self.assertIn("Не удалось подписаться", reply)

    def test_main_rejects_empty_token(self):
        with (
            patch.object(bot, "TELEGRAM_BOT_TOKEN", ""),
            patch.object(bot, "_build_application") as build_mock,
        ):
            bot.main()
        build_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
