# ActionFlow backend

ActionFlow is the code name of the project.

Platform for analyzing matches from single-camera video (football, volleyball).

What works: accounts of one admin and share links, video upload, the processing engine with progress events, the report,
corrections by the coach, and an agent that answers questions about a match with numbers computed by code.
Real is also the first processing stage that touches the video: ffmpeg makes the 720p copy that the report plays.
What does not exist yet: **the computer-vision models** and a user interface. The other stages of the pipeline are
placeholders that generate plausible data, so the numbers in a report are not about the uploaded video. Such a run is
marked with `synthetic: true` in every answer of the api, and an answer of the agent carries the warning `synthetic_data`.

How it works: [docs/architecture.md](docs/architecture.md). Operations: [docs/runbook.md](docs/runbook.md). The original plan,
with ideas that are not built: [docs/plan.md](docs/plan.md).

## Run
```bash
python scripts/make_env.py       # writes .env with random secrets, prints the admin token once
docker compose up --build -d
```
After an update of the project run `python scripts/make_env.py --add-missing` first: it adds new settings to `.env`.

The api is at `http://localhost/v1` (documentation: `http://localhost/v1/docs`, switched off with `AF_API_DOCS=false`). Only Caddy is reachable from outside,
and by default only from this computer; the addresses for a server are explained in `.env.example`.

Check the whole path (upload, processing, report, media, link, correction, question, consent, deletion) on the running stack:
```bash
docker compose run --rm --no-deps --user 0 -v "$PWD:/out" api ffmpeg -loglevel error -y -f lavfi -i testsrc2=size=1280x720:rate=25 -t 65 -c:v libx264 -preset ultrafast -pix_fmt yuv420p /out/match.mp4
AF_ADMIN_TOKEN=<token> python scripts/smoke.py --video match.mp4      # needs httpx
```
A second stack next to the first one needs its own folder with its own `.env`, and in it `COMPOSE_PROJECT_NAME`, `AF_IMAGE`,
`AF_HTTP_PORT`, `AF_HTTPS_PORT` and `AF_S3_PRESIGN_ENDPOINT_URL` with the new port.

### Language model
Without a model everything works except questions: they are refused with `agent_unavailable`. The vendor is a setting:

| `AF_LLM_PROVIDER` | Also needed | For |
|---|---|---|
| `anthropic` | `AF_LLM_API_KEY`; `AF_LLM_MODEL` is optional | Claude |
| `openai_compatible` | `AF_LLM_BASE_URL`, `AF_LLM_MODEL`; `AF_LLM_API_KEY` if the server wants one | OpenAI, Ollama, vLLM, LM Studio, OpenRouter |

A new vendor is one class with `complete(system, user, timeout_s) -> str` and a branch in `services/agent/af_agent/llm.py`. To compare
models, run the question set on a processed match:
`docker compose exec agent python -m af_agent.evaluate --match <id>` (`--tag ru`, `kk` or `en` for one language).

## Layout
| Path | What |
|---|---|
| `services/api` | FastAPI: matches, consent, upload (presigned multipart), runs, SSE, calibration, corrections, periods, links, report. SQL is only in `af_api/repo` |
| `services/cv-pipeline` | engine: dispatcher, runner with attempt fencing, watchdog, cache, removal of old files, the ffmpeg stage, placeholder stages, Celery adapter |
| `services/agent` | questions: the model plans and words, code computes, decides the verdict and checks the text |
| `packages/common` | settings, DB, S3, migrations, tokens, logs |
| `packages/contracts` | stage graph, error codes, run events, task names, run overrides |
| `packages/sports` | sport plugins (events, metrics, zones) |
| `infra/migrations` | `versions`: plain-SQL migrations (schemas `core`, `perception`, `read`, `agent`, roles and grants); `repeatable`: functions and views in their current form |
| `evaluation` | questions for the agent and what must be computed for each, in English, partly in Russian and Kazakh |
| `docker-compose.yml`, `infra/` | postgres, backup, redis, minio, migrate, api, scheduler, cpu/gpu workers, agent, caddy |

## Tests
```bash
python -m venv .venv && . .venv/bin/activate && pip install --require-hashes -r requirements/dev.txt && pip install --no-deps --no-build-isolation -e .
pytest tests/unit                       # no DB needed
AF_TEST_PG_DSN="host=127.0.0.1 port=5432 user=postgres dbname=postgres" pytest tests   # + tests against a real DB
```
`AF_TEST_PG_DSN` is a superuser of a test Postgres 15+ cluster. The tests create fresh databases, apply the
migrations, and connect as each role (`api_rw`, `pipeline_rw`, `agent_ro`, …). API tests use moto for S3.
`ruff check .` and `mypy` check the code; both are in the development packages. CI also asks for a test coverage of 90 % (`pytest --cov`).
CI (`.github/workflows/ci.yml`) runs all of this and also builds the image, starts the stack and runs `scripts/smoke.py`.

## Logs
Every failure is written with what happened, where in our code, the causes, a hint and a short trace. `AF_LOG_FORMAT=text`
is for people, `json` for log collectors; `AF_LOG_LEVEL=DEBUG` adds full tracebacks. The request id is in the
`x-request-id` header of every answer and in all lines of that request, including those of the agent.
```
ERROR   af.api  GET /v1/auth/me failed: the database is not available  [request_id=af1ab5f9]
    what:  AdminShutdown: terminating connection due to administrator command
    where: af_api/security.py:76 in resolve_principal
    hint:  Postgres is unreachable or refused the login; check the postgres service and AF_DATABASE_URL
```

## Known deviations from the plan
* Migrations use our own runner over SQL files (`af_common.migrate`), not Alembic. The migrations are plain SQL; an applied file must not be edited, its checksum is compared.
* Artifacts of the placeholder stages are JSON. Real stages may write any format (the contract is "file name to content"); the libraries for Parquet are added together with the first stage that needs them.
* Rate limits are in memory, per api process (`af_api/ratelimit.py`). That is correct for the single api instance of the MVP; with several instances move the counters to Redis.
* The bucket is private. Media is served by Caddy after `forward_auth` to `/internal/media-auth`; the api signs that one request and the signature never reaches the browser.
* MinIO stopped publishing images on Docker Hub, so the stack uses the build of Chainguard, pinned by digest.
* The line with the verdict and the numbers is written by code in the language of the question: English, Russian or Kazakh. The Kazakh phrases have not been read by a native speaker yet.
* The database is dumped once a day by the service `backup`, and a dump counts only after it was restored in a scratch database. The dumps stay on the same machine until you copy them, and video files have no backup.
* Prometheus and Grafana are not in `docker-compose.yml`. The services export metrics; a scrape config and the rules for alerts are in `infra/observability`. Without a Prometheus nobody is told about a failure.
* The agent is the only service with access to the internet, and that access is not limited to the address of the model.
* Dependency versions are pinned with their hashes in `requirements/` (`image.txt` for the image, `dev.txt` with the tools of development). The command that writes them is at the top of each file.
