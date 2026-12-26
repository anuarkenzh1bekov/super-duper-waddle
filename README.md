# ActionFlow backend

Platform for analyzing matches from single-camera video (football, volleyball).

What works: accounts of one admin and share links, video upload, the processing engine with progress events, the report,
corrections by the coach, and an agent that answers questions about a match with numbers computed by code.
What does not exist yet: **the computer-vision models**. The stages of the pipeline are placeholders that generate
plausible data, so the numbers in a report are not about the uploaded video.

Architecture and decisions: [docs/architecture.md](docs/architecture.md). Operations: [docs/runbook.md](docs/runbook.md).

## Run
```bash
python scripts/make_env.py       # writes .env with random secrets, prints the admin token once
docker compose up --build -d
```
The api is at `http://localhost/v1` (documentation: `http://localhost/v1/docs`). Only Caddy is reachable from outside,
and by default only from this computer; the addresses for a server are explained in `.env.example`.

Check the whole path (upload, processing, report, media, link, correction, question, deletion) on the running stack:
```bash
docker compose run --rm --no-deps --user 0 -v "$PWD:/out" api ffmpeg -loglevel error -y -f lavfi -i testsrc2=size=1280x720:rate=25 -t 65 -c:v libx264 -preset ultrafast -pix_fmt yuv420p /out/match.mp4
AF_ADMIN_TOKEN=<token> python scripts/smoke.py --video match.mp4      # needs httpx
```

### Language model
Without a model everything works except questions: they are refused with `agent_unavailable`. The vendor is a setting:

| `AF_LLM_PROVIDER` | Also needed | For |
|---|---|---|
| `anthropic` | `AF_LLM_API_KEY`; `AF_LLM_MODEL` is optional | Claude |
| `openai_compatible` | `AF_LLM_BASE_URL`, `AF_LLM_MODEL`; `AF_LLM_API_KEY` if the server wants one | OpenAI, Ollama, vLLM, LM Studio, OpenRouter |

A new vendor is one class with `complete(system, user) -> str` and a branch in `services/agent/af_agent/llm.py`. To compare
models, run the question set on a processed match:
`docker compose exec agent python -m af_agent.evaluate --match <id>`.

## Layout
| Path | What |
|---|---|
| `services/api` | FastAPI: matches, consent, upload (presigned multipart), runs, SSE, calibration, corrections, links, report |
| `services/cv-pipeline` | engine: dispatcher, runner with attempt fencing, watchdog, cache, placeholder stages, Celery adapter |
| `services/agent` | questions: the model plans and words, code computes, decides the verdict and checks the text |
| `packages/common` | settings, DB, S3, migrations, tokens, logs |
| `packages/contracts` | stage graph, error codes, run events, task names, run overrides |
| `packages/sports` | sport plugins (events, metrics, zones) |
| `infra/migrations/versions` | plain-SQL migrations (schemas `core`, `perception`, `read`, `agent`, roles and grants) |
| `docker-compose.yml`, `infra/` | postgres, redis, minio, migrate, api, scheduler, cpu/gpu workers, agent, caddy |

## Tests
```bash
python -m venv .venv && . .venv/bin/activate && pip install -c constraints.txt -e ".[all]"
pytest tests/unit                       # no DB needed
AF_TEST_PG_DSN="host=127.0.0.1 port=5432 user=postgres dbname=postgres" pytest tests   # + tests against a real DB
```
`AF_TEST_PG_DSN` is a superuser of a test Postgres 15+ cluster. The tests create fresh databases, apply the
migrations, and connect as each role (`api_rw`, `pipeline_rw`, `agent_ro`, …). API tests use moto for S3.
CI (`.github/workflows/ci.yml`) runs the suite and also builds the image, starts the stack and runs `scripts/smoke.py`.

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
* Migrations use our own runner over SQL files (`af_common.migrate`), not Alembic. The migrations are plain SQL.
* Artifacts of the placeholder stages are JSON. Real stages will write Parquet (the "file name to content" contract is the same).
* Rate limits are in memory, per api process (`af_api/ratelimit.py`). That is correct for the single api instance of the MVP; with several instances move the counters to Redis.
* The bucket is private. Media is served by Caddy after `forward_auth` to `/internal/media-auth`; the api signs that one request and the signature never reaches the browser.
* MinIO stopped publishing images on Docker Hub, so the stack uses the build of Chainguard, pinned by digest.
* The line with the verdict and the numbers is written by code in English; the text of the model follows the language of the question.
* Prometheus and Grafana are not in `docker-compose.yml`. The services export metrics and a scrape config is in `infra/observability/prometheus.yml`.
* The agent is the only service with access to the internet, and that access is not limited to the address of the model.
* Dependency versions are pinned in `constraints.txt` (regenerate it with `pip freeze --exclude-editable` after an upgrade).
