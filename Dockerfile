# One process, one worker, always on. The bot keeps its context in memory, so it must never run as several instances/workers.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# only the bot: no dataset, no tests, no .env (see .dockerignore). Secrets come from the platform's environment variables.
COPY server.py bot.py conversation_handlers.py ./
COPY vera ./vera

RUN useradd --create-home --uid 10001 vera && chown -R vera /app
USER vera

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/v1/healthz' % os.environ.get('PORT','8080'), timeout=2)" || exit 1

# --workers 1 on purpose: in-memory state. `sh -c exec` so $PORT (Render/Railway set it) is honoured AND uvicorn is PID 1 (gets SIGTERM).
CMD ["sh", "-c", "exec uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1 --no-access-log"]
