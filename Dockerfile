# syntax=docker/dockerfile:1
FROM python:3.12-slim AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install -r requirements.txt

FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/opt/venv/bin:$PATH"
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /opt/venv /opt/venv
RUN useradd --create-home --uid 1000 app && mkdir -p /tmp/ytbot && chown app /tmp/ytbot
WORKDIR /app
COPY --chown=app alembic.ini ./
COPY --chown=app migrations ./migrations
COPY --chown=app app ./app
USER app
# yt-dlp установлен в venv (pip) и доступен в PATH как `yt-dlp`.
CMD ["python", "-m", "app.bot.main"]
