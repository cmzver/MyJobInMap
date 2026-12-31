# Telegram Bot для FieldWorker
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Ставим lock: все транзитивные версии закреплены и сверяются по хешам
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# Создаём непривилегированного пользователя
RUN groupadd -r appgroup && useradd -r -g appgroup -d /app appuser

# Копируем код
COPY --chown=appuser:appgroup . .

USER appuser

HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import pathlib; assert 'bot.py' in pathlib.Path('/proc/1/cmdline').read_text()"

# Запуск бота
CMD ["python", "bot.py"]
