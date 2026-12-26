# Установка и устройство Reflic Bot

[Команды](../README.md) · [Сервер](../deploy/TIMEWEB_SETUP.md) · [Публикация](../deploy/GITHUB_SETUP.md)

## Локальная среда

Используйте отдельного бота из [BotFather](https://t.me/BotFather), тестовые ID и пустую базу. Два процесса long polling с одним токеном мешают друг другу. Секреты, реальные записи и выгрузки в Git не добавляйте. Команды выполняются из корня репозитория.

1. Если файла ещё нет, выполните `umask 077 && cp -n .env.example .env`.
2. Заполните `TELEGRAM_BOT_TOKEN` и `ALLOWED_TELEGRAM_IDS`. Не используйте адреса с токеном в истории браузера. Для тестов pytest токен не требуется.
3. Выберите один способ запуска. В личном чате отправьте `/start`, проверьте меню и `/settings`.

### Python

В CI и образе используется Python 3.12. Зависимости проекта описаны в [pyproject.toml](../pyproject.toml), версии для воспроизводимой установки — в [constraints.txt](../constraints.txt).

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --constraint constraints.txt --upgrade pip
.venv/bin/python -m pip install --constraint constraints.txt -e '.[dev]'
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m app.main
```

Доступны также `make venv`, `make migrate`, `make run` и `make test`. Цель `make install` устанавливает зависимости без ограничений из constraints.txt.

### Docker Compose

```bash
docker compose up -d --build
docker compose ps
docker compose logs --tail=50 bot
docker compose down
```

Последняя команда останавливает проект. [Локальный Compose](../docker-compose.yml) собирает образ из исходников и задаёт путь к SQLite внутри контейнера. Каталог `./data` должен быть доступен на запись UID 10001. [Dockerfile](../Dockerfile) запускает миграции перед каждым стартом. Не используйте этот Compose на сервере с действующим одноимённым контейнером.

## Настройки

Сверяйте [Settings](../app/config.py), [локальный пример](../.env.example) и [пример для сервера](../deploy/.env.production.example). Переменные процесса имеют приоритет над файлом. После изменения окружения пересоздайте контейнер. Времена по умолчанию применяются при создании пользователя. У существующего пользователя меняйте расписание через бота.

| Переменная | Значение и назначение |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Токен конкретного бота |
| `ALLOWED_TELEGRAM_IDS` | Числовые ID через запятую. Фиксированного ограничения в два пользователя нет |
| `DEFAULT_TIMEZONE` | `Europe/Moscow`, имя зоны IANA |
| `DEFAULT_MORNING_TIME` | `08:30`, утренний фокус |
| `DEFAULT_CHECKIN_TIME` | `21:30`, итог дня |
| `DEFAULT_REMINDER_TIME` | `23:00`, повторный вопрос |
| `DATABASE_URL` | `sqlite:///data/reflection.db` локально, `sqlite:////app/data/reflection.db` в контейнере |
| `LOG_LEVEL` | `INFO` |
| `LLM_API_KEY` | Необязательный ключ Groq. Без него кнопка скрыта |
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1`, адрес проверяется приложением |
| `LLM_MODEL` | `qwen/qwen3.8-27b` по умолчанию |
| `LLM_TIMEOUT` | Общий срок анализа в секундах, по умолчанию 90, допустимо 1–120 |

Параметры питания, веса и витаминов задаются в [модели пользователя](../app/database/models.py). Для этих времён нет отдельных переменных окружения.

## Где искать логику

- [Запуск](../app/main.py) регистрирует команды aiogram, маршрутизаторы и планировщик. Незавершённые формы живут в MemoryStorage. Для известных дат кнопки могут нести дату прямо в callback.
- [Фильтры](../app/bot/deps.py) ограничивают чат и отправителя. [Авторизация](../app/services/auth_service.py) проверяет доступ при обращении к данным. Для callback важен отправитель нажатия.
- [Планировщик](../app/scheduler/scheduler.py) восстанавливает задания из БД при старте. [Сервис времени](../app/services/time_service.py) вычисляет дату дневника. Время запуска заданий задаётся по местным часам.
- [Обработчики](../app/bot/handlers) связывают интерфейс с [сервисами](../app/services). [Репозитории](../app/database/repositories) обращаются к SQLite через SQLAlchemy. [Граница транзакции](../app/database/session.py) фиксирует результат или откатывает изменения при исключении.

## Данные и миграции

| Таблицы | Назначение |
|---|---|
| `users` | Telegram ID, профиль, активность, расписание, правила питания и список витаминов |
| `morning_intents`, `daily_entries` | Утренние планы и их исходы, дневные оценки и комментарий |
| `weekly_reflections`, `weekly_analyses` | Ответы пользователя и отдельный кэш проверенного ИИ-обзора за неделю |
| `food_days`, `food_rule_results` | Фокус, черновик, подтверждение, причины и результаты по правилам |
| `weight_logs` | Одна запись на неделю с датой фактического ввода |
| `vitamin_logs`, `vitamin_intakes` | Старое общее подтверждение и отдельные отметки по дню и коду позиции |

[Миграция 0009](../migrations/versions/0009_vitamin_catalog.py) добавляет `users.vitamin_catalog`. SQL NULL означает начальный список. При первой правке сохраняется личный словарь. Убранные позиции получают префикс `-`, замена получает новый код. Старая общая отметка не раскладывается по отдельным витаминам. Перед откатом 0009 сохраните БД целиком, иначе потеряются персональные названия.

[CSV](../app/services/export_service.py) формируется в памяти в UTF-8 с BOM. Даты берутся из объединения дней с утренними планами, итогами, питанием или весом. День только с витаминами в CSV не попадёт. Исходы записываются кодами `done`, `partial`, `not_done`. Коды правил и причин разделены точкой с запятой. При работе с таблицами импортируйте свободный текст как текстовые поля.

## Проверка изменений

```bash
.venv/bin/python -m pytest
tmpdir=$(mktemp -d)
DATABASE_URL="sqlite:///$tmpdir/test.db" .venv/bin/python -m alembic upgrade head
DATABASE_URL="sqlite:///$tmpdir/test.db" .venv/bin/python -m alembic current
```

[Тесты](../tests) используют временные базы и подменяют внешние вызовы. Перед выпуском проверьте затронутые команды и кнопки на отдельном тестовом боте. При изменении модели добавьте миграцию в [versions](../migrations/versions) и проверьте переход с предыдущей схемы с данными. При изменении команд или настроек обновите README, справку и оба примера окружения.
