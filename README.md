# POPS — ИИ-бот для Telegram на DeepSeek

Готовый к развёртыванию Telegram-бот: отвечает через DeepSeek (OpenAI-совместимый API),
помнит контекст беседы и умеет **кнопки, клавиатуры, реакции, цитаты, спойлеры и код** —
модель просит их в служебном JSON-блоке, а бот превращает в настоящие элементы Telegram.

```
Пользователь → Telegram → aiogram → память (SQLite) + промпт → DeepSeek API
                                                 ↓
                         парсер ответа: HTML + кнопки + реакция → сообщение в чат
```

## Что внутри

* **Модель DeepSeek** через `/chat/completions` (ключ, base URL и модель настраиваются —
  подойдёт официальный API, бесплатный прокси или OpenRouter).
* **Память**: последние `HISTORY_MESSAGES` сообщений + скользящее резюме всей беседы
  в SQLite. Старое не теряется и не раздувает запрос.
* **Системный промпт** (`bot/prompts.py`) учит модель разметке Telegram и DSL кнопок:
  инлайн-кнопки с payload, URL-кнопки, постоянная клавиатура, эмодзи-реакции.
* **Валидация и защита**: HTML чистится до разрешённых тегов и балансируется, кнопки
  проверяются по лимитам Telegram, длинные ответы делятся на части, ошибки модели не роняют бота.
* **Эффективность**: статичный system-промпт (кэш префикса DeepSeek), окно истории вместо
  всей переписки, резюме в фоне, семафор на запросы, лимит частоты, общий пул HTTP-соединений,
  SQLite WAL.
* **Деплой**: Docker + `deploy.sh` одной командой, либо systemd-юнит без Docker.

---

## 1. Быстрый старт (локально)

Нужен Python 3.11+.

1. Создайте бота у [@BotFather](https://t.me/BotFather) и скопируйте токен.
2. Получите ключ API модели (DeepSeek Platform, OpenRouter или ваш бесплатный прокси).
3. Создайте `.env`:

```bash
cp .env.example .env
```

Откройте `.env` и заполните минимум:

```dotenv
BOT_TOKEN=123456789:AA...
DEEPSEEK_API_KEY=sk-...
```

4. Установите зависимости и запустите:

```bash
python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m bot.main
```

В логах появится `Подключён как @ваш_бот` — пишите боту в Telegram.
Вместо `python -m bot.main` можно запускать `python main.py` — это совместимый вход
для PaaS-площадок.

> **Имена переменных.** Кроме `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`
> бот понимает `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` (их выдают RelaxDev
> и подобные платформы), а также `AI_*` и `OPENAI_*`. Приоритет — у `DEEPSEEK_*`.

> **Бесплатный ключ.** Если это не официальный DeepSeek, а совместимый провайдер
> (например OpenRouter), задайте `DEEPSEEK_BASE_URL` и `DEEPSEEK_MODEL`:
> `DEEPSEEK_BASE_URL=https://openrouter.ai/api/v1`,
> `DEEPSEEK_MODEL=deepseek/deepseek-chat-v3.1:free`. Бот переживает 429/5xx: делает
> до `AI_MAX_RETRIES` повторов с нарастающей паузой.

---

## 2. Кнопки: как модель их создаёт

В конце ответа модель может добавить один служебный блок:

```tg
{"text": "Текст в HTML", "buttons": [[{"text": "Цены", "data": "цены"}, {"text": "Помощь", "data": "помощь"}]], "reaction": "👍"}
```

Бот вырезает блок из сообщения, проверяет JSON и рисует настоящую клавиатуру.

**Поля блока**

| Поле | Что делает | Лимиты |
|---|---|---|
| `text` | текст сообщения (HTML) | 4096 символов, длинное делится |
| `buttons` | инлайн-кнопки под сообщением | до 4 в ряд, до 8 рядов |
| `reply` | постоянная клавиатура внизу | до 4 в ряд, до 6 рядов |
| `remove_reply` | `true` — убрать reply-клавиатуру | — |
| `reaction` | эмодзи-реакция на сообщение пользователя | один эмодзи |

**Кнопка** — это `{"text": "..."}` и одно из:

* `data` — невидимый payload до 64 байт; при нажатии превращается в сообщение
  «Пользователь нажал кнопку: <data>», и диалог продолжается;
* `url` — ссылка `http(s)`.

**Пример: выбор варианта**

```tg
{"text": "<b>Куда дальше?</b>", "buttons": [[{"text": "Показать цены", "data": "цены"}, {"text": "Примеры", "data": "примеры"}]], "reaction": "🔥"}
```

**Пример: ссылка + постоянное меню**

```tg
{"text": "Ссылки и меню ниже.", "buttons": [[{"text": "Документация", "url": "https://api-docs.deepseek.com"}]], "reply": [[{"text": "Меню"}, {"text": "Помощь"}]]}
```

**Пример: убрать клавиатуру**

```tg
{"text": "Убрал клавиатуру.", "remove_reply": true}
```

Всё, что не прошло валидацию, молча отбрасывается — бот не падает из-за кривого JSON.
Payload с префиксом `sys:` зарезервирован под служебные действия (например, сброс памяти).

---

## 3. Память

* Каждый чат хранит свои сообщения в таблице `messages` (SQLite, WAL).
* В модель уходят только последние `HISTORY_MESSAGES` сообщений — это дешево и быстро.
* Когда несжатых сообщений становится ≥ `SUMMARY_TRIGGER`, фоновая задача просит модель
  сжать старую часть диалога в заметку на ~700 символов и сохраняет её в `summaries`.
  Заметка добавляется к каждому запросу как второй system-контекст.
* Итог: бот помнит суть беседы на любой длине, но не отправляет в API всю историю.
* `/memory` — показать, что бот помнит. `/reset` — очистить память чата.
* Сообщения старше 30 дней автоматически удаляются (их смысл уже в резюме).

Пути: `data/bot.sqlite3`, настройка каталога — `DATA_DIR`.

---

## 4. Эффективность и экономия токенов

* **Кэш промпта.** System-промпт статичен и стоит первым — DeepSeek кэширует общий префикс
  запросов, повторные вызовы заметно дешевле.
* **Окно + резюме** вместо полной истории: ~16 сообщений на запрос.
* **Без стриминга.** Ответ приходит целиком: так его можно безопасно распарсить (кнопки/HTML)
  и отправить одним-двумя сообщениями, не тратя лишние вызовы на редактирование.
* **Семафор** `MAX_CONCURRENCY` ограничивает одновременные запросы к API.
* **Лимит частоты** `RATE_LIMIT_PER_MIN` на пользователя — защита от спама и от лишних трат.
* **Пул соединений** httpx переиспользуется, ретраи только на 408/429/5xx.
* **SQLite WAL + индексы** — запись и чтение не блокируют друг друга.

---

## 5. Деплой на VPS (Docker, рекомендуется)

Подойдёт любой VPS с Ubuntu/Debian: 1 vCPU, 512 МБ–1 ГБ RAM, 5 ГБ диска.
Важно: нужен постоянно работающий процесс (бесплатные «засыпающие» хостинги не подойдут).

```bash
# 1. Зайти на сервер и поставить git
ssh user@your-server
sudo apt update && sudo apt install -y git

# 2. Забрать проект
git clone <URL_РЕПОЗИТОРИЯ> pops
cd pops

# 3. Запустить деплой (поставит Docker при необходимости)
BOT_TOKEN=123456789:AA... DEEPSEEK_API_KEY=sk-... bash deploy.sh --install-docker
```

Если не передавать переменные — скрипт спросит токен и ключ и запишет их в `.env`
(права `600`). Дальше он соберёт образ, поднимет контейнер и покажет статус.

### Полезные команды

```bash
docker compose logs -f --tail=100   # логи
docker compose ps                  # статус и healthcheck
docker compose restart bot         # перезапуск
docker compose down                # остановить
bash deploy.sh                     # обновить после git pull (пересоберёт образ)
```

### Обновление кода

```bash
git pull
bash deploy.sh
```

### Бэкап памяти

```bash
docker compose exec bot python -c "import sqlite3; s=sqlite3.connect('/app/data/bot.sqlite3'); d=sqlite3.connect('/app/data/backup.sqlite3'); s.backup(d); d.close()"
docker compose cp bot:/app/data/backup.sqlite3 ./backup-$(date +%F).sqlite3
```

Восстановление: `docker compose cp ./backup.sqlite3 bot:/app/data/bot.sqlite3` и
`docker compose restart bot`.

---

## 6. Деплой на RelaxDev (PaaS, без своего сервера)

RelaxDev — российская PaaS: подключаете Git-репозиторий, платформа сама собирает
проект и держит бота 24/7. Бот уже понимает её переменные: `LLM_API_KEY`,
`LLM_BASE_URL`, `LLM_MODEL`, `PORT`, `WEB_PORT`.

### Шаги

1. Запушьте проект в GitHub / GitLab / GitFlic / GitRelax и подключите репозиторий
   в RelaxDev (или загрузите ZIP).
2. Тип проекта — **Telegram Bot** (Python определится по `requirements.txt`).
   Если панель спросит команду запуска — `python -m bot.main`
   (подойдёт и `python main.py`: в корне лежит совместимый вход).
3. Во вкладке «Переменные» вставьте:

| Переменная | Значение |
|---|---|
| `BOT_TOKEN` | токен из @BotFather |
| `LLM_API_KEY` | ключ вашего AI-роутера |
| `LLM_BASE_URL` | `https://.../v1` — OpenAI-совместимый адрес |
| `LLM_MODEL` | точный id модели |
| `ALLOWED_USER_IDS` | ваш числовой Telegram ID (белый список) |
| `PORT` | 8080 (обычно платформа ставит сама) |
| `WEB_PORT` | 8080 — открывает HTTP-эндпоинты наружу |

4. Нажмите Deploy. В логах должны появиться строки
   `Подключён как @ваш_бот` и `HTTP health-сервер слушает 0.0.0.0:8080`.
5. Бот работает на long polling. Домен проекта можно проверить:
   `https://ваш-проект.relaxdev.ru/healthz` → `{"status":"ok"}`.

### Важные детали RelaxDev

* **Порт.** Платформа сама передаёт `PORT=8080`, бот читает его из окружения.
  `WEB_PORT=8080` публикует HTTP наружу, поэтому в контейнере поднимается
  маленький сервер `/healthz` — он же проходит проверку порта при сборке.
  Порт нигде не зашит константой.
* **Сеть до Telegram.** Проектам типа «Telegram Bot» доступ к `api.telegram.org`
  подключается автоматически. Если проект создан как обычный Python/веб/Docker —
  добавьте переменную `TG_OPTION=1` (сеть с IPv6) и перезапустите контейнер.
  Симптом, что сети нет: в логах `Request timeout error` и повтор подключения.
  Если соединения обрываются и с `TG_OPTION`, включите исходящий прокси
  (кнопка «Получить адрес прокси»): `RELAXDEV_PROXY_URL` подхватывается ботом
  автоматически — и для Telegram (aiohttp), и для API модели (httpx).
* **База URL модели.** Роутеру нужен OpenAI-совместимый адрес, обычно с `/v1`
  на конце. Если забыть `/v1`, клиент сам попробует оба варианта
  и подскажет в логах, если оба вернули 404.
* **Память.** SQLite лежит в контейнере: переживает рестарты, но при редеплое
  контейнер пересоздаётся и история обнуляется. Для постоянной памяти нужен
  внешний диск или managed-БД — скажите, если нужно, добавлю.
* **Обновления.** `git push` → платформа пересобирает и перезапускает бота.
* **Логи.** Вкладка проекта → «Логи». Ошибки ключа модели — `HTTP 401`,
  неверный модель-id — `HTTP 400/404`, лимиты — `HTTP 429` (бот повторит).

---

## 7. Деплой без Docker (systemd)

```bash
sudo useradd -r -m -d /opt/pops pops
sudo mkdir -p /opt/pops && sudo chown -R pops:pops /opt/pops
# скопируйте проект в /opt/pops (git clone или rsync)
cd /opt/pops
sudo -u pops python3 -m venv .venv
sudo -u pops .venv/bin/pip install -r requirements.txt
sudo -u pops mkdir -p /opt/pops/data
sudo -u pops cp .env.example .env && sudo -u pops nano .env   # заполнить токен и ключ

sudo cp deploy/pops-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pops-bot
sudo journalctl -u pops-bot -f
```

Юнит уже содержит базовое ужесточение прав (`NoNewPrivileges`, `ProtectSystem`,
`ReadWritePaths=/opt/pops/data`).

---

## 8. Режим webhook (для больших нагрузок)

По умолчанию используется long polling — он проще и не требует домена.
Webhook нужен, если хочется экономить ресурсы и получать апдейты мгновенно.

1. Нужен домен и HTTPS-сертификат (Telegram принимает только https).
2. В `.env`:

```dotenv
MODE=webhook
WEBHOOK_BASE_URL=https://bot.example.com
WEBHOOK_PATH=/webhook
WEBHOOK_SECRET=случайная_строка
PORT=8080
```

3. В `docker-compose.yml` раскомментируйте `ports: - "127.0.0.1:8080:8080"`.
4. Поставьте reverse-proxy. Пример для Caddy:

```
bot.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

5. `bash deploy.sh`. Бот сам вызовет `setWebhook` и будет принимать апдейты
   на `https://bot.example.com/webhook`; здоровье — `/healthz`.

При остановке бот удаляет webhook, чтобы не копить ошибки доставки.

---

## 9. Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `BOT_TOKEN` | — | токен Telegram-бота (обязательно) |
| `BOT_NAME` | Ассистент | имя в системном промпте |
| `DEEPSEEK_API_KEY` / `LLM_API_KEY` | — | ключ API модели (обязательно; DEEPSEEK_* в приоритете) |
| `DEEPSEEK_BASE_URL` / `LLM_BASE_URL` | https://api.deepseek.com/v1 | OpenAI-совместимый endpoint |
| `DEEPSEEK_MODEL` / `LLM_MODEL` | deepseek-chat | имя модели |
| `HISTORY_MESSAGES` | 16 | сколько сообщений отправлять модели |
| `SUMMARY_TRIGGER` | 20 | порог сжатия истории в резюме |
| `SUMMARY_KEEP` | 8 | сколько последних сообщений не сжимать |
| `MAX_OUTPUT_TOKENS` | 1200 | лимит ответа модели |
| `TEMPERATURE` | 0.7 | креативность |
| `AI_TIMEOUT` | 90 | таймаут запроса, сек |
| `AI_MAX_RETRIES` | 2 | повторы при 429/5xx |
| `MAX_CONCURRENCY` | 8 | одновременных запросов к модели |
| `RATE_LIMIT_PER_MIN` | 20 | лимит сообщений на пользователя в минуту |
| `ADMIN_IDS` | — | ID админов через запятую (для `/stats`) |
| `ALLOWED_USER_IDS` | — | белый список; пусто = бот открыт всем |
| `MODE` | polling | `polling` или `webhook` |
| `HOST` / `PORT` | 0.0.0.0 / 8080 | адрес для webhook/healthz; `PORT` ставит PaaS |
| `WEB_PORT` | — | порт HTTP-сервера здоровья и публикации (RelaxDev: 8080) |
| `WEB_SERVER` | auto | `auto` / `on` / `off` — поднимать ли `/healthz` в polling |
| `TELEGRAM_PROXY` | — | прокси для Telegram (http/https); иначе берётся `RELAXDEV_PROXY_URL` |
| `WEBHOOK_BASE_URL` | — | публичный https-адрес для webhook |
| `WEBHOOK_PATH` | /webhook | путь webhook |
| `WEBHOOK_SECRET` | — | секрет проверки апдейтов |
| `DATA_DIR` | data | каталог SQLite и heartbeat |
| `LOG_LEVEL` | INFO | уровень логов |

---

## 10. Команды бота

| Команда | Что делает |
|---|---|
| `/start` | приветствие и демонстрация кнопок |
| `/help` | возможности и подсказки |
| `/memory` | что бот помнит об этом чате |
| `/reset` | очистить память (с подтверждением) |
| `/ping` | проверка отклика |
| `/stats` | статистика (только для `ADMIN_IDS`) |

В группах бот отвечает только на упоминание `@username` или на reply к своему сообщению.

---

## 11. Структура проекта

```
.
├── main.py             вход для PaaS, которые запускают «python main.py»
├── bot/
│   ├── main.py         точка входа: polling/webhook, health, graceful shutdown
│   ├── handlers.py     команды, текст, кнопки, память, вызов модели
│   ├── prompts.py      системный промпт и промпт резюме
│   ├── deepseek.py     клиент API с ретраями и fallback на /v1
│   ├── memory.py       SQLite-память: сообщения, резюме, пользователи
│   ├── telegram_ui.py  парсер DSL, HTML-санитайзер, разбиение, клавиатуры
│   ├── webserver.py    HTTP /healthz для PaaS (WEB_PORT)
│   ├── ratelimit.py    лимит частоты
│   ├── health.py       healthcheck для Docker
│   └── config.py       настройки из .env, алиасы LLM_*
├── tests/              pytest: парсер, память, API, конфиг, health, сквозной сценарий
├── deploy.sh           деплой на VPS (Docker)
├── docker-compose.yml  контейнер + том данных
├── Dockerfile          образ (non-root, healthcheck)
├── deploy/pops-bot.service  systemd-юнит для деплоя без Docker
├── .env.example        шаблон настроек
└── README.md
```

---

## 12. Безопасность

* `.env` содержит секреты: он в `.gitignore`, в Docker-образ не копируется,
  в compose передаётся через `env_file`. Держите права `600`.
* `ALLOWED_USER_IDS` — если бот личный, обязательно ограничьте доступ.
* Бот не выполняет код и не имеет доступа к серверу: только текст ответа и кнопки.
* HTML ответа чистится: скрипты, `javascript:`-ссылки и неизвестные теги отбрасываются.
* Промпт просит модель не раскрывать системные инструкции и отказывать во вредных запросах,
  но 100% гарантии LLM не даёт — не давайте боту опасных инструментов.

---

## 13. Частые проблемы

| Симптом | Причина и решение |
|---|---|
| `Ошибка конфигурации: BOT_TOKEN не задан` | нет `.env` или пустой токен; проверьте `docker compose exec bot env \| grep BOT_TOKEN` |
| `HTTP 401` / `402` в логах | неверный ключ или закончился баланс у провайдера |
| `HTTP 429` | лимиты бесплатного ключа; бот повторит запрос, при частых 429 снизьте `RATE_LIMIT_PER_MIN` |
| Бот молчит в группе | напишите `@bot вопрос` или ответьте reply на его сообщение |
| `can't parse entities` | санитайзер уже должен это чинить; если повторяется — пришлите лог |
| `database is locked` | проверьте, что не запущено два экземпляра на один `data/` |
| Контейнер `unhealthy` | смотрите `docker compose logs`; heartbeat обновляется каждые 15 с |
| Похоже, бот не видит `.env` | `.env` читается от корня проекта; в Docker — через `env_file` |
| RelaxDev: домен отдаёт 502 | бот не слушает порт: проверьте `WEB_PORT=8080` и строку `HTTP health-сервер слушает` в логах |
| RelaxDev: `HTTP 400/404` от модели | неверный `LLM_MODEL` (нужен точный id из панели роутера) или `LLM_BASE_URL` без `/v1` |
| RelaxDev: `Request timeout error` до Telegram | нет маршрута до api.telegram.org: для проекта Python/Web/Docker добавьте `TG_OPTION=1` и перезапустите; если не помогло — включите исходящий прокси (`RELAXDEV_PROXY_URL`). У типа «Telegram Bot» сеть уже подключена |

---

## 14. Разработка

```bash
pip install -r requirements-dev.txt
python -m pytest        # тесты
python -m ruff check bot tests
```

Хотите изменить характер бота, правила кнопок или добавить фичи — правится
`bot/prompts.py` (промпт) и `bot/telegram_ui.py` (что разрешено рендерить).