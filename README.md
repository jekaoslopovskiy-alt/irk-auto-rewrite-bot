# AI News Aggregation, Rewriting, Moderation & Cross-Posting Bot

![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![Aiogram](https://img.shields.io/badge/Aiogram-3.x-2CA5E0?logo=telegram&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-AsyncPG-4169E1?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-FSM-DC382D?logo=redis&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)

Продакшн-пайплайн на Python для автоматического сбора новостей из внешних источников, многоуровневой дедупликации, отложенного ИИ-рерайтинга (экономия токенов LLM), генерации регулярных дайджестов, редакционной и **мульти-чатовой антиспам-/антирекламной модерации Telegram-чатов**, а также кросс-постинга в **Telegram** и **MAX**.

---

## Архитектура

```mermaid
flowchart LR
    TG["Telegram-каналы (Telethon)"] --> ING["Ingestion Service"]
    RSS["RSS-ленты СМИ"] --> ING
    UGC["Предложка (Aiogram FSM)"] --> ING

    ING --> CF["Rule-based фильтр (ContentFilter)"]
    CF --> DEDUP["Deduplication (TF-IDF + Image dHash)"]
    DEDUP -->|Дубликат| ARCH["Архив"]
    DEDUP -->|Уникальный пост| POOL[("PostgreSQL (PENDING)")]

    POOL --> ED["Редакция (Aiogram 3 Review)"]
    POOL --> AUTO["Auto-Publisher (региональный приоритет)"]

    ED --> LAZY["Lazy AI Rewrite + Watermark"]
    AUTO --> LAZY

    LAZY --> PUB_TG["Telegram-канал"]
    LAZY --> PUB_MAX["MAX-канал (platform-api.max.ru)"]
```

---

## Ключевые инженерные решения

- **Экономия API-токенов (`LAZY_AI_REWRITE=True`):**
  - На этапе парсинга работают только бесплатные локальные фильтры и дедупликация (`TF-IDF` + `dHash`).
  - Дорогие вызовы LLM-рерайтинга и очистки/нанесения водяных знаков откладываются до момента реальной публикации (автопостингом или редактором).
  - Настраиваемый интервал опроса (`CHANNEL_POLL_INTERVAL_MINUTES`) и лимит новых постов на канал за цикл (`CHANNEL_POLL_MAX_NEW_PER_CHANNEL`).
- **Умный автопостинг с региональным приоритетом:**
  - Автопубликация выбирает свежие материалы из пула `PENDING` с максимальным приоритетом региональных источников и ключевых слов.
  - Автоматический ретрай до 3 кандидатов, если AI-фильтр отклоняет сырой черновик во время ленивого рерайта.
- **Кросс-постинг Telegram + MAX (`max_publisher.py`):**
  - Поддержка публикации фото, видео и альбомов в канал MAX через `platform-api.max.ru` с ожиданием готовности видео и сохранением медиа для повторов при сбоях.
- **Мульти-чатовая антиспам- и антирекламная модерация (`src/services/tg_chat_moderation/`):**
  - Автоматическая очистка спама, коммерческой рекламы (`ad_detector.py`), флуда (`flood_guard.py`) и спам-никнеймов (`nickname_checker.py`) сразу в нескольких городских Telegram-чатах (`COMMUNITY_CHAT_ID` + `COMMUNITY_MODERATION_CHAT_IDS`).
  - Общий белый список партнёров и учёт оплаченных слотов (`paid_slots.py`), отчёты редакции с названием чата и автоматическое уведомление нарушителя с условиями размещения рекламы.
  - Защита от XXE при разборе XML (`defusedxml`), покрытие автотестами (`103` unit-теста в GitHub Actions CI).
- **Устойчивость 24/7 (`schedule_window.py`):**
  - Supervisor long-polling с безопасной ротацией `aiohttp`-сессий без отмены активных `getUpdates`.
  - Адаптивный backoff для дайджестов и опроса каналов при кратковременных сбоях сети.
  - Единый клиент `llm_client.py` с поддержкой `LLM_REASONING_EFFORT` для OpenAI-совместимых шлюзов (DeepSeek / Gemini / OpenAI).
- **Обработка медиа и брендинг:**
  - Автоматическое удаление чужих водяных знаков с фото и видео (`OpenCV` / `FFmpeg`) и нанесение собственного логотипа.
  - Генерация карточек для утренних/обеденных/вечерних дорожных сводок и еженедельных дайджестов цен на топливо.

---

## Стек технологий

| Категория | Технологии |
| --- | --- |
| **Бот и сбор** | Python 3.12+, `Aiogram 3`, `Telethon`, `APScheduler`, `httpx` |
| **Хранение** | PostgreSQL (`SQLAlchemy` async + `asyncpg` + `Alembic`), Redis (FSM) |
| **AI / ML** | OpenAI-compatible API (DeepSeek / Gemini / OpenAI), `scikit-learn` (TF-IDF), `ImageHash` |
| **Медиа** | `Pillow`, `OpenCV`, `FFmpeg` |
| **Деплой** | Docker, Docker Compose, VPS (`scripts/setup_vps.sh`), Windows (`scripts/windows/`) |
| **Качество** | `pytest`, `pyproject.toml`, GitHub Actions CI |

---

## Структура проекта

```text
.
├── .github/workflows/ci.yml    # GitHub Actions: компиляция и 103 unit-теста (unittest)
├── alembic/                    # Миграции базы данных (PostgreSQL)
├── scripts/
│   ├── setup_vps.sh            # Автонастройка деплоя на VPS
│   ├── generate_session.py     # Генерация Telethon StringSession
│   └── windows/                # Скрипты запуска и портативной сборки (включая portable/)
├── src/
│   ├── main.py                 # Точка входа, polling supervisor и запуск сервисов
│   ├── config.py               # Типизированная конфигурация (Pydantic Settings)
│   ├── bot/                    # Aiogram-хендлеры (редакция, предложка, FSM), клавиатуры, форматирование
│   ├── database/               # SQLAlchemy-модели и управление сессиями
│   ├── services/               # Ingestion, дедупликация, LLM-клиент, рерайтер, publisher, MAX, дайджесты, водяные знаки, tg_chat_moderation/
│   ├── utils/                  # Системные алерты и окна планирования дайджестов
│   └── assets/                 # Шрифты, фоны карточек и шаблоны
├── tests/                      # Юнит- и интеграционные тесты (фильтры, дедуп, модерация чатов, хендлеры, сервисы)
├── tools/                      # Утилиты диагностики и автозапуска
├── Dockerfile                  # Контейнеризация приложения
├── docker-compose.yml          # Оркестрация бота, PostgreSQL и Redis
├── pyproject.toml              # Конфигурация линтера и инструментов
├── requirements.txt            # Зависимости Python
└── .env.example                # Шаблон переменных окружения (без секретов)
```

---

## Быстрый старт

### Docker Compose
```bash
git clone https://github.com/jekaoslopovskiy-alt/irk-auto-rewrite-bot.git
cd irk-auto-rewrite-bot
cp .env.example .env
# Заполните токены, ключи API и ID чатов в .env
docker compose up -d --build
```

### Локальный запуск
```bash
python -m venv .venv
.venv\Scripts\activate      # Windows
# source .venv/bin/activate # Linux/macOS
pip install -r requirements.txt
python -m src.main
```

### Основные переменные для экономии токенов (`.env`)
```env
CHANNEL_POLL_INTERVAL_MINUTES=60
CHANNEL_POLL_MAX_NEW_PER_CHANNEL=5
LAZY_AI_REWRITE=True
AUTO_PUBLISH_ENABLED=True
AUTO_PUBLISH_INTERVAL_MINUTES=60
LLM_REASONING_EFFORT=off
```
