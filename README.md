# ActionFlow — бэкенд

Платформа разбора матчей по видео с одной камеры (футбол, волейбол). Сейчас реализован **шаг 1 «Каркас»**:
БД со схемами и ролями, загрузка видео в S3, движок пайплайна с mock-стадиями, SSE-прогресс, API, тесты.
ML-моделей и агента ещё нет. Архитектура и решения: [docs/architecture.md](docs/architecture.md).

## Состав
| Путь | Что |
|---|---|
| `services/api` | FastAPI: матчи, загрузка (presigned multipart), прогоны, SSE, калибровка, правки, ссылки, отчёт |
| `services/cv-pipeline` | движок: диспетчер, раннер с ограждением попыток, сторож, кэш, mock-стадии, Celery-адаптер |
| `packages/common` | настройки, БД, S3, миграции, токены, логи |
| `packages/contracts` | граф стадий, коды ошибок, события прогона, имена задач |
| `packages/sports` | спорт-плагины (минимальный реестр: события, метрики, зоны) |
| `infra/migrations/versions` | миграции на чистом SQL (схемы `core`, `perception`, `read`, роли и права) |
| `docker-compose.yml`, `infra/` | postgres, redis, minio, migrate, api, scheduler, воркеры cpu/gpu, caddy |

## Тесты
```bash
python -m venv .venv && . .venv/bin/activate && pip install -e ".[all]"
pytest tests/unit                       # без БД
AF_TEST_PG_DSN="host=127.0.0.1 port=5432 user=postgres dbname=postgres" pytest tests   # + тесты с реальной БД
```
`AF_TEST_PG_DSN` — суперпользователь тестового кластера Postgres 15+. Тест создаёт свежую базу, применяет
миграции и подключается под каждой ролью (`api_rw`, `pipeline_rw`, `agent_ro`, …). API-тесты используют moto для S3.

## Запуск
```bash
cp .env.example .env     # заполнить пароли и AF_ADMIN_TOKEN_HASH
docker compose up --build
```

## Известные отличия от плана
* Миграции — собственный раннер на SQL-файлах (`af_common.migrate`), а не Alembic: миграции чисто SQL.
* Артефакты mock-стадий — JSON; настоящие стадии будут писать Parquet (контракт «имя файла → содержимое» тот же).
* Лимиты запросов (rate limit) не реализованы в приложении: предполагаются на уровне Caddy/рубежа.
