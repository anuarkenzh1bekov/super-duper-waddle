# Runbook

Commands for the situations that need a fast, correct response. Run SQL as the database superuser
(`psql "$ADMIN_DSN"`), never through the application roles. Compose service names are from `docker-compose.yml`.

## Revoke every share link

All viewers lose access immediately, because sessions are checked against the link on every request.

```sql
update core.share_link set revoked_at = now() where revoked_at is null;
delete from core.session where kind = 'share';
insert into core.audit_log (actor, action) values ('operator', 'share.revoke_all');
```

Revoke the links of one match: add `and match_id = '<match uuid>'` and `delete ... where match_id = '<uuid>'`.

## Rotate the admin token

1. Generate a token and its hash:
   `python -c "import secrets,hashlib;t=secrets.token_urlsafe(32);print(t);print(hashlib.sha256(t.encode()).hexdigest())"`
2. Put the hash into `AF_ADMIN_TOKEN_HASH` in `.env` and keep the token in your password manager.
3. `docker compose up -d api`
4. End existing admin sessions: `delete from core.session where kind = 'admin';`

## Rotate the LLM key

1. Create a new key in the provider console and revoke the old one there.
2. Set `AF_LLM_API_KEY` in `.env`, then `docker compose up -d agent`.
3. The key exists only in the agent container. It is never logged, so there is nothing else to clean.

## Rotate the api-to-agent service token

Generate a token and hash as for the admin token. Put the token into `AF_AGENT_SERVICE_TOKEN` and the hash into
`AF_AGENT_SERVICE_TOKEN_HASH`, then `docker compose up -d api agent`.

## Rotate a database role password

```sql
alter role api_rw password '<new>';   -- likewise pipeline_rw, agent_ro, eval_rw, metrics_ro
```
Update the matching `AF_DB_PASSWORD_*` in `.env`, then `docker compose up -d api scheduler worker-cpu worker-gpu agent`.
Re-running `migrate` also resets passwords from the environment.

## Rotate a storage key

`docker compose run --rm --no-deps --entrypoint sh minio-init -c 'export MC_CONFIG_DIR=/tmp/mc; mc alias set l http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" && mc admin user remove l "$API_ACCESS_KEY"'`,
then put new values into `AF_S3_API_ACCESS_KEY` and `AF_S3_API_SECRET_KEY` and run `docker compose up -d`. For the pipeline
use `PIPELINE_ACCESS_KEY` and `AF_S3_PIPELINE_*`.

## Restore the database from a backup

1. Stop writers: `docker compose stop api scheduler worker-cpu worker-gpu agent`.
2. Restore into a fresh database: `createdb actionflow_restore && pg_restore -d actionflow_restore backup.dump`.
3. Check it: `select count(*) from core.match;` and the latest `created_at`.
4. Swap names (`alter database ... rename to ...`) or point `AF_DATABASE_URL` at the restored database.
5. Run `docker compose run --rm migrate` so roles and any newer migrations are applied.
6. Start the services again. Files in object storage are not part of the dump: restore the bucket from its own versioning.

A match deleted after the backup was taken comes back with the restore. If the deletion was a privacy request, repeat it
(`select core.delete_match('<uuid>', 'operator');`) before opening access again.

## A run is stuck

```sql
select r.id, r.status, s.stage, s.status, s.attempt, s.failures, s.heartbeat_at, s.error
from perception.run r join perception.stage_run s on s.run_id = r.id
where r.status in ('pending','running','waiting_for_input')
order by r.created_at desc, s.stage;
```
* `running` with an old `heartbeat_at`: the watchdog requeues it within a minute. If it does not, check that `scheduler` is up.
* `queued` for minutes: either the worker of this queue is busy with other stages, or the broker lost the message. The watchdog tells the two apart and sends a lost message again after `AF_QUEUED_TIMEOUT_SECONDS`.
* `waiting_for_input`: the coach has to submit calibration (`POST /v1/matches/{id}/calibration`).
* `pending` with a time in `retry_at`: the last attempt failed and the next one starts then.
* `failed` after three attempts: read `error`, fix the cause, then start a new run. Finished stages are reused from the cache.
* Cancel a run: `select perception.cancel_run('<run uuid>');`

## Deletion did not clean the files

`core.delete_match` removes database rows at once and queues file removal in `core.deletion_outbox`.

```sql
select id, match_id, status, attempts, last_error from core.deletion_outbox where status <> 'done';
```
Rows stay `pending` while the scheduler retries (up to 10 attempts), then become `failed`. Fix the storage problem and run
`update core.deletion_outbox set status = 'pending', attempts = 0 where status = 'failed';`.

## Unusual traffic or login attempts

* Throttled logins and requests show up as `429` in `af_api_requests_total{status="429"}`.
* Audit trail of admin actions: `select * from core.audit_log order by at desc limit 100;`
## Questions are not answered

`docker compose exec agent python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8100/healthz').read())"`
tells whether a model is configured. A failed question keeps its reason in `error` (`select error from agent.hypothesis where id = '<uuid>'`):
`bad_key`, `unknown_model`, `rate_limited`, `timeout`, `unreachable`, `cut_off` (raise `AF_LLM_MAX_TOKENS`), `refused`,
`deadline`. The log of the agent has the explanation of the provider; find it by `hypothesis_id`.

The answer `agent_busy` (503) means that `AF_AGENT_MAX_QUESTIONS` questions (4 by default) are being answered already.

## Lock the login

* To lock the admin login completely, set `AF_ADMIN_TOKEN_HASH` to an empty value and restart `api`.
* Rate limits are per api process. They are settings `AF_RATE_LIMIT_*`; add them to `environment` of `api` in `docker-compose.yml`.

## Metrics

`api:8000/metrics` and `scheduler:9101/metrics` are internal only (Caddy does not route them). A starting scrape config is in
`infra/observability/prometheus.yml`. Useful series: `af_api_request_seconds`, `af_stage_runs{status="failed"}`,
`af_runs{status}`, `af_watchdog_total` (a growing `requeued_running` means workers are dying).
