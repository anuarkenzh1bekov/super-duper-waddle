# ActionFlow backend

Platform for analyzing matches from single-camera video (football, volleyball). Currently implemented is **step 1, "Scaffold"**:
DB with schemas and roles, video upload to S3, pipeline engine with mock stages, SSE progress, API, tests.
There are no ML models or agent yet. Architecture and decisions: [docs/architecture.md](docs/architecture.md).

## Layout
| Path | What |
|---|---|
| `services/api` | FastAPI: matches, upload (presigned multipart), runs, SSE, calibration, edits, links, report |
| `services/cv-pipeline` | engine: dispatcher, runner with attempt fencing, watchdog, cache, mock stages, Celery adapter |
| `packages/common` | settings, DB, S3, migrations, tokens, logs |
| `packages/contracts` | stage graph, error codes, run events, task names |
| `packages/sports` | sport plugins (minimal registry: events, metrics, zones) |
| `infra/migrations/versions` | plain-SQL migrations (schemas `core`, `perception`, `read`, roles and grants) |
| `docker-compose.yml`, `infra/` | postgres, redis, minio, migrate, api, scheduler, cpu/gpu workers, caddy |

## Tests
```bash
python -m venv .venv && . .venv/bin/activate && pip install -c constraints.txt -e ".[all]"
pytest tests/unit                       # no DB needed
AF_TEST_PG_DSN="host=127.0.0.1 port=5432 user=postgres dbname=postgres" pytest tests   # + tests against a real DB
```
`AF_TEST_PG_DSN` is a superuser of a test Postgres 15+ cluster. The test creates a fresh database, applies the
migrations, and connects as each role (`api_rw`, `pipeline_rw`, `agent_ro`, …). API tests use moto for S3.
CI (`.github/workflows/ci.yml`) runs the whole suite against a Postgres service container on every push; failed tests show up as annotations.

## Run
```bash
cp .env.example .env     # set passwords and AF_ADMIN_TOKEN_HASH
docker compose up --build
```

## Known deviations from the plan
* Migrations use our own runner over SQL files (`af_common.migrate`), not Alembic. The migrations are plain SQL.
* Mock-stage artifacts are JSON. Real stages will write Parquet (the "file name to content" contract is the same).
* Rate limits are in the app but in memory, per api process (`af_api/ratelimit.py`). That is correct for the single api instance of the MVP; with several instances move the counters to Redis.
* The MinIO bucket is private. Media is served by Caddy after `forward_auth` to `/internal/media-auth`, which returns a 60-second signed query for exactly that object. The Caddy part was written without a Docker daemon and is not verified by a real run.
* Dependency versions are pinned in `constraints.txt` (regenerate it with `pip freeze --exclude-editable` after an upgrade); the `minio` images are still `latest` (see the TODO in `docker-compose.yml`). CI runs `ruff` and an advisory `pip-audit`.
