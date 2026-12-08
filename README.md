# yt-media-bot

[🇷🇺 Русский](#russian) | [🇬🇧 English](#english)

<a id="russian"></a>

Асинхронный Telegram-бот, который скачивает медиа через **yt-dlp**, конвертирует и обрезает его с помощью **FFmpeg** и отправляет результат пользователю.
Стек: Python 3.12 · aiogram 3 · Taskiq + Redis · PostgreSQL (SQLAlchemy 2 async + Alembic) · FastAPI · Docker Compose.

```
Telegram ─► bot (aiogram) ──kiq──► очередь Redis ──► worker (taskiq) ──► yt-dlp ─► ffmpeg ─► загрузка в Telegram
               │  кэш / лимиты                          │ редактирует статус-сообщение, пишет кэш file_id
               └──────────► PostgreSQL ◄────────────────┘            api (FastAPI): /health, /api/v1/stats
```

## Возможности
- **Форматы:** после отправки ссылки бот анализирует её через yt-dlp и показывает только реально доступные разрешения (1440p/1080p/720p/480p/360p, у каждого — оценка размера и ⚠️, если файл не поместится в лимит Telegram), а также MP3 (320kbps + теги) и WAV. Видео скачивается по селектору `bv*[height<=H]+ba/b[height<=H]` и склеивается в MP4 через ffmpeg, поэтому звук есть всегда. Также доступен режим **✂️ Clip / Trim** (ответьте `00:30-01:15`, или `1:30-` — «до конца»).
- **MP3 — настоящий MP3:** всегда `libmp3lame` CBR 320k (никаких m4a/webm), теги ID3v2.3 `title`/`artist`/`album`, очищенные из названия видео (убираются `(Official Video)`, `[Lyrics]`, `(Audio)` и т. п.; `Artist - Title` разбирается на части), встроенная квадратная обложка 1:1 (центральная обрезка JPEG). Отправляется через `sendAudio` как `Artist - Title.mp3` с полями `performer`, `title`, `thumbnail`.
- **Статус в реальном времени:** одно сообщение редактируется по ходу работы: `Queued → Downloading (с %) → Converting → Uploading → Done`.
- **Не блокирует бота:** вся работа yt-dlp / ffmpeg выполняется в воркерах Taskiq, бот только ставит задачи в очередь.
- **Лимит Telegram:** 50 МБ (2000 МБ, если в `TELEGRAM_API_URL` указан локальный Bot API сервер). Слишком большое видео не ухудшается молча: бот сообщает об этом и предлагает одной кнопкой максимальное разрешение, которое поместится (или MP3). Битрейт MP3 снижается автоматически, WAV при необходимости заменяется на MP3, обрезанные клипы при необходимости пережимаются.
- **Кэш:** одинаковый нормализованный URL + формат + диапазон клипа → сохранённый Telegram `file_id` отправляется мгновенно, без повторной загрузки.
- **Лимит запросов:** максимум одновременных активных задач на пользователя (счётчик в Redis, `MAX_ACTIVE_JOBS_PER_USER`, по умолчанию 2).
- **Очистка:** временная папка каждой задачи удаляется в блоке `finally`.

## Быстрый старт
```bash
cp .env.example .env          # укажите BOT_TOKEN (получите у @BotFather)
docker compose up --build -d  # postgres, redis, migrate (разово), bot, worker, api
curl localhost:8000/health
curl localhost:8000/api/v1/stats
```
Затем отправьте боту ссылку на YouTube/SoundCloud.

### Локальный Bot API сервер (файлы до 2 ГБ)
Запустите [`aiogram/telegram-bot-api`](https://github.com/aiogram/telegram-bot-api) (нужны `TELEGRAM_API_ID` / `TELEGRAM_API_HASH`) и укажите
`TELEGRAM_API_URL=http://telegram-bot-api:8081` в `.env`. Лимит загрузки станет 2000 МБ (можно переопределить через `MAX_UPLOAD_MB`).
Важно: уже работающего бота нужно сначала вывести из облачного API методом `logOut`, и только потом подключать к локальному серверу.

## Конфигурация
См. [`.env.example`](.env.example). Основные переменные: `BOT_TOKEN`, `DATABASE_URL`, `REDIS_URL`, `TELEGRAM_API_URL`,
`MAX_UPLOAD_MB`, `MAX_ACTIVE_JOBS_PER_USER`, `MAX_DURATION_SECONDS`, `ADMIN_TOKEN` (защищает `/api/v1/stats` заголовком `X-Admin-Token`).

## API
| Эндпоинт | Описание |
|---|---|
| `GET /health` | 200, если Postgres и Redis отвечают, иначе 503 |
| `GET /api/v1/stats?recent=10` | `queue_size`, `active_jobs`, `total_jobs`, `cache{entries,hits,misses,hit_rate}`, `recent_jobs[]` |

## Разработка и тесты
```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
Тесты используют SQLite (aiosqlite) и fakeredis, а yt-dlp, ffmpeg и Telegram подменяются моками. Покрыто: разбор таймкодов, нормализация URL,
попадания в кэш, постановка в очередь, лимиты, расчёт размеров, выбор разрешений и защита от превышения размера, полный конвейер воркера и API.
Два теста запускают настоящий ffmpeg/ffprobe (проверяют, что MP3 корректный, с ID3-тегами и квадратной обложкой); без ffmpeg они пропускаются.

Запуск без Docker: поднимите Postgres/Redis, выполните `alembic upgrade head`, затем
`python -m app.bot.main`, `taskiq worker app.worker.broker:broker app.worker.tasks`, `uvicorn app.api.main:app`
(в `PATH` должен быть `ffmpeg`).

## Структура
```
app/bot/      обработчики aiogram, клавиатуры, точка входа
app/worker/   брокер taskiq, задачи (конвейер), media (yt-dlp/ffmpeg), tagging (теги и обложки)
app/api/      FastAPI-приложение для мониторинга
app/db/       модели SQLAlchemy и сессии;  migrations/ — Alembic
app/services/ постановка задач (кэш → лимит → очередь)
app/common/   таймкоды, форматы и нормализация URL, лимитер, хранилище запросов, помощники Telegram
```

## Примечания
- Скачивайте только тот контент, на который у вас есть права, и соблюдайте правила используемых сайтов.
- Держите `yt-dlp` актуальным (`pip install -U yt-dlp` или пересоберите образ) — сайты часто меняются.
- Telegram `file_id` привязаны к конкретному боту; при смене токена очистите таблицу `file_cache`.

---

<a id="english"></a>

# 🇬🇧 English

An asynchronous Telegram bot that downloads media with **yt-dlp**, converts and trims it with **FFmpeg**, and sends the result to the user.
Stack: Python 3.12 · aiogram 3 · Taskiq + Redis · PostgreSQL (async SQLAlchemy 2 + Alembic) · FastAPI · Docker Compose.

## Features
- **Formats:** only the resolutions actually available (1440p to 360p) with size estimates, plus MP3 and WAV. Video is merged into MP4 with audio. **✂️ Clip / Trim** mode accepts `00:30-01:15`, or `1:30-` for "to the end".
- **Real MP3:** `libmp3lame` CBR 320k, ID3v2.3 tags cleaned from the video title, and an embedded square cover.
- **Live status:** one message is edited through `Queued → Downloading (%) → Converting → Uploading → Done`.
- **Non-blocking:** all yt-dlp / FFmpeg work runs in Taskiq workers.
- **Telegram size limit:** 50 MB (2000 MB with a local Bot API server). For oversized video the bot offers the highest resolution that fits, or MP3. MP3 bitrate is lowered automatically, WAV falls back to MP3, and clips are re-encoded if needed.
- **Cache:** the same URL + format + clip range is answered instantly with the stored Telegram `file_id`.
- **Rate limit:** `MAX_ACTIVE_JOBS_PER_USER` active jobs per user (default 2), counted in Redis.
- **Cleanup:** each job's temporary folder is removed in a `finally` block.

## Quick start
```bash
cp .env.example .env          # set BOT_TOKEN (from @BotFather)
docker compose up --build -d  # postgres, redis, migrate (one-shot), bot, worker, api
curl localhost:8000/health
curl localhost:8000/api/v1/stats
```
Then send the bot a YouTube or SoundCloud link.

### Local Bot API server (files up to 2 GB)
Run [`aiogram/telegram-bot-api`](https://github.com/aiogram/telegram-bot-api) (needs `TELEGRAM_API_ID` / `TELEGRAM_API_HASH`) and set
`TELEGRAM_API_URL=http://telegram-bot-api:8081` in `.env`. The upload limit becomes 2000 MB (override with `MAX_UPLOAD_MB`).
A bot already running on the cloud API must call `logOut` before connecting to a local server.

## Configuration
See [`.env.example`](.env.example). Main variables: `BOT_TOKEN`, `DATABASE_URL`, `REDIS_URL`, `TELEGRAM_API_URL`,
`MAX_UPLOAD_MB`, `MAX_ACTIVE_JOBS_PER_USER`, `MAX_DURATION_SECONDS`, `ADMIN_TOKEN` (protects `/api/v1/stats` via the `X-Admin-Token` header).

## API
| Endpoint | Description |
|---|---|
| `GET /health` | 200 if Postgres and Redis respond, otherwise 503 |
| `GET /api/v1/stats?recent=10` | `queue_size`, `active_jobs`, `total_jobs`, `cache{entries,hits,misses,hit_rate}`, `recent_jobs[]` |

## Development and tests
```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
Tests use SQLite (aiosqlite) and fakeredis, with yt-dlp, FFmpeg and Telegram mocked.
Two tests run real ffmpeg/ffprobe and are skipped when FFmpeg is not installed.

Without Docker: start Postgres and Redis, run `alembic upgrade head`, then
`python -m app.bot.main`, `taskiq worker app.worker.broker:broker app.worker.tasks`, `uvicorn app.api.main:app`
(`ffmpeg` must be on `PATH`).

## Layout
```
app/bot/      aiogram handlers, keyboards, entry point
app/worker/   Taskiq broker, pipeline tasks, media (yt-dlp/FFmpeg), tagging
app/api/      FastAPI monitoring app
app/db/       SQLAlchemy models and sessions;  migrations/ — Alembic
app/services/ job submission (cache → limit → queue)
app/common/   timestamps, formats and URL normalization, rate limiter, request store, Telegram helpers
```

## Notes
- Only download content you have the rights to, and follow the rules of the sites you use.
- Keep `yt-dlp` up to date (`pip install -U yt-dlp` or rebuild the image).
- Telegram `file_id`s are bound to one bot; clear the `file_cache` table if you change the token.
