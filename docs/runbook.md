# Runbook

Commands for the situations that need a fast, correct response. Run SQL as the database superuser
(`psql "$ADMIN_DSN"`), never through the application roles. Compose service names are from `docker-compose.yml`.

## Update to a new version

```bash
docker compose exec backup sh /backup.sh once   # migrations have no way back except this dump; without the service "backup":
                                                # docker compose exec -T postgres pg_dump -U postgres -Fc actionflow > before.dump
git pull
python scripts/make_env.py --add-missing     # adds new settings to .env, changes nothing that is there
docker compose up --build -d
```
A line like `run python scripts/make_env.py --add-missing` from `docker compose` means that the third step was left out: a new
version needs a setting that `.env` does not have yet.

Runs that are at work go on by themselves. Redis keeps nothing on disk, so a stage that was waiting in the queue may start only
after about three minutes, when the watchdog sends its message again. To go back, check out the older version and restore the dump
("Restore the database"); a database that is newer than the code is not supported.

`migrate` runs first; if it fails, the services do not start and the database stays at the last complete version.
"applied migrations were edited" means that a file in `infra/migrations/versions` differs from what this database got:
restore it with `git checkout` and put the change into a new file. Files in `infra/migrations/repeatable` may be edited: they
are applied again.

**The update to migration 0012 starts to remove files:** those of failed and canceled runs that ended more than 30 days ago
(`AF_FAILED_RUN_FILES_KEEP_DAYS`). To keep them, set it to 0 in `.env` before `docker compose up`. Files of successful runs stay.

**The update to migration 0013** needs new settings: `AF_S3_WORKER_ACCESS_KEY` and `AF_S3_WORKER_SECRET_KEY` (the workers get a
storage user of their own, which cannot delete a video) and `AF_SHARE_LINK_SECRET`. `--add-missing` writes them. Results of the
stages behind `track` are computed again in the next run of a match, because their cache keys hold more inputs now. A report that
is shown does not change by itself. If the players of a run looked wrong (events of players who are not in the line-up), start a new run.

**The version with migration 0014** changes which consents count: processing and training need a consent for filming that was
not taken back. A match without it starts no run, answers no question and opens no share link until a new consent is
recorded; the admin still sees its report. That happens when filming was taken back and only processing was agreed to again. This
shows all matches without a valid consent for filming:

```sql
select m.id, m.title from core.match m
where core.consent_scope(m.id) = '{}' and exists (select 1 from core.consent_record c where c.match_id = m.id);
```

After the update to 0012 look once for old consents of players under 18 without the consent of their guardians:
`select * from core.consent_record where has_minors and not guardian_consent;`. New ones are refused, old ones were left as they are.

## Revoke every share link

All viewers lose access immediately, because sessions are checked against the link on every request, also for the video. What a
browser has already loaded can still be watched to the end of its buffer.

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

## Rotate the password of Redis

Put a new value into `AF_REDIS_PASSWORD` in `.env` (letters and digits only, it is a part of an address), then
`docker compose up -d`. Messages in the queue are lost, which is harmless: the scheduler sends them again within minutes.

## Rotate a storage key

`docker compose run --rm --no-deps --entrypoint sh minio-init -c 'export MC_CONFIG_DIR=/tmp/mc; mc alias set l http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" && mc admin user remove l "$API_ACCESS_KEY"'`,
then put new values into `AF_S3_API_ACCESS_KEY` and `AF_S3_API_SECRET_KEY` and run `docker compose up -d`. For the scheduler
use `PIPELINE_ACCESS_KEY` and `AF_S3_PIPELINE_*`, for the workers `WORKER_ACCESS_KEY` and `AF_S3_WORKER_*`.

## Rotate the secret of the share links

Put a new value into `AF_SHARE_LINK_SECRET` in `.env`, then `docker compose up -d api`. Links that exist go on working, because the
database holds the hash of each token. If the old value has leaked, somebody who also knows the id of a link can compute its
token: revoke every share link (see above) and make new ones.

## Backups

The service `backup` writes a dump at the start and then once a day, and removes dumps older than `AF_BACKUP_KEEP_DAYS`
(30), but never the newest one. A dump counts only after it was restored into the scratch database `actionflow_backup_check` and
compared with the live one. The service becomes unhealthy (`docker compose ps`) when the last attempt failed or the last good dump
is older than 26 hours; the reason is in `docker compose logs backup`. The check needs free space of one and a half databases on
the disk of the live one, and without it no dump is made: a full disk would stop the database itself.

* **The dumps are on the same machine until you copy them.** Set `AF_BACKUP_DIR` to a folder on another disk or copy them
  away regularly.
* They contain personal data. Set `AF_BACKUP_PASSPHRASE` (at least 16 characters, best only letters and digits) to encrypt them
  (AES-256) and **keep the passphrase outside the server: without it an encrypted dump cannot be read.** `docker compose` replaces
  a `$` and what follows it, so such a value needs single quotes in `.env`. Try one restore after setting it. Plain dumps made
  before that stay until they expire.
* Files in the object storage (videos, results of stages) are not in the dump and have no backup.
* One dump now: `docker compose exec backup sh /backup.sh once`. The list: `docker compose exec backup ls -l /backups`.

## Restore the database from a backup

1. Stop everything that uses the database: `docker compose stop api scheduler worker-cpu worker-gpu agent`.
   On a new server start `postgres`, `minio` and `redis` first and run `docker compose run --rm migrate`: it creates the roles,
   and the restore needs them.
2. Restore into a new database next to the old one. A name that exists is refused. For an encrypted dump (`.dump.enc`) the
   passphrase must be in `.env`:
   ```bash
   docker compose run --rm backup restore /backups/<file>.dump actionflow_restore
   ```
3. Check it: `docker compose exec backup psql -d actionflow_restore -c 'select count(*), max(created_at) from core.match'`.
4. Swap the names; the old database stays as `actionflow_old` until you drop it:
   ```bash
   docker compose exec backup psql -d postgres -c 'alter database actionflow rename to actionflow_old' -c 'alter database actionflow_restore rename to actionflow'
   ```
5. `docker compose run --rm migrate`: rights of the roles on the new database and newer migrations.
6. `docker compose up -d`.

A match deleted after the backup was taken comes back with the restore, and so does a consent that was withdrawn later. If it
was a privacy request, repeat it (`select core.delete_match('<uuid>', 'operator');`) before opening access again.

## A person takes the consent back

`POST /v1/matches/{id}/consent/withdraw` with `{"scope": ["processing"], "requested_by": "..."}`. It cancels active runs, refuses
new ones and questions, closes the share links of the match and is recorded with the name of the person who asked. It does
**not** erase anything: if the person wants the video gone, delete the match. Copies in the dumps disappear when the dumps
expire. `GET /v1/matches/{id}/consent` shows what was agreed and taken back.

## A run is stuck

```sql
select r.id, r.status, s.stage, s.status, s.attempt, s.failures, s.outages, s.first_outage_at, s.retry_at, s.heartbeat_at, s.error
from perception.run r join perception.stage_run s on s.run_id = r.id
where r.status in ('pending','running','waiting_for_input')
order by r.created_at desc, s.stage;
```
* `running` with an old `heartbeat_at`: the watchdog requeues it within a minute. If it does not, look at `scheduler` in `docker compose ps`: unhealthy means that its loop stands still (`docker compose restart scheduler`).
* `queued` for minutes: either the worker of this queue is busy with other stages, or the broker lost the message. The watchdog sends the message again after three minutes, then after longer and longer pauses; an extra message does no harm.
* `waiting_for_input`: the coach has to submit calibration (`POST /v1/matches/{id}/calibration`).
* `pending` with a time in `retry_at`: the last attempt failed and the next one starts then. `first_outage_at` (or `outage_since` in `error`, before a stage has started) means that the database or the storage has not answered since then. Such attempts are counted in `outages` and not in `failures`; after 30 minutes of that the run fails.
* Failed because of the time: the limit is 2 hours for a stage. Give a longer one to a single stage with `AF_STAGE_TIMEOUTS={"detect": 21600}` in `.env` and run `docker compose up -d scheduler worker-cpu worker-gpu`.
* `failed` after three attempts: read `error`, fix the cause, then start a new run. Finished stages are reused from the cache.
* `rejected` instead of a run that failed: the file itself was the reason (`reject_code` of the video: `incomplete_file`,
  `unreadable_media`). Upload another one, it starts by itself. `check_failed` is different: the check broke three times and
  the file may be good; the reason is in the log of `worker-cpu`. Fix it and upload the video again.
* Cancel a run: `select perception.cancel_run('<run uuid>');`

## The disk is getting full

Videos take the most space, then the results of runs. `docker system df -v` shows the volumes.

* Files of failed and canceled runs go after `AF_FAILED_RUN_FILES_KEEP_DAYS` (30). Files of successful runs that are no longer shown
  stay for ever unless `AF_OLD_RUN_FILES_KEEP_DAYS` is set. A run without files cannot be activated again
  (`files_removed_at` in `perception.run`).
* A deleted match gives its space back within minutes, see the next section.
* Every container keeps at most 50 MB of logs.

## Deletion did not clean the files

`core.delete_match` removes database rows at once and queues file removal in `core.deletion_outbox`.

```sql
select id, match_id, status, attempts, last_error from core.deletion_outbox where status <> 'done';
```
Rows stay `pending` while the scheduler retries (30 attempts with pauses of up to an hour, about 21 hours in all), then become
`failed`. `ForeignPrefix` in `last_error` means that the row names files that do not belong to a deleted match. Nothing was removed;
find out who wrote the row before you try again. A row with `leased_until` in the future is being worked on right now. A finished row is checked once more an hour after
the longest limit of a stage (three hours by default). Fix the storage problem and run
`update core.deletion_outbox set status = 'pending', attempts = 0 where status = 'failed';`.

## Unusual traffic or login attempts

* Throttled logins and requests show up as `429` in `af_api_requests_total{status="429"}`.
* Audit trail of admin actions: `select * from core.audit_log order by at desc limit 100;`
* The logs keep only the network of a visitor (`/24`, for IPv6 `/48`). To block one address, look at the connections of the
  machine itself.

## Questions are not answered

`docker compose exec agent python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8100/healthz').read())"`
tells whether a model is configured. A failed question keeps its reason in `error` (`select error from agent.hypothesis where id = '<uuid>'`):
`bad_key`, `unknown_model`, `rate_limited`, `timeout`, `unreachable`, `cut_off` (raise `AF_LLM_MAX_TOKENS`), `refused`,
`deadline`. The log of the agent has the explanation of the provider; find it by `hypothesis_id`.

An answer with the warning `synthetic_data` is about data of the placeholder stages; `metrics_pending` means that the last
corrections are not in the stored metrics yet: ask again in a minute; `many_comparisons` means that so many
comparisons were asked for in this match that the confirmed difference may be chance.

The answer `agent_busy` (503) means that `AF_AGENT_MAX_QUESTIONS` questions (4 by default) are being answered already.

## Lock the login

* To lock the admin login completely, set `AF_ADMIN_TOKEN_HASH` to an empty value and restart `api`.
* Rate limits are per api process. They are settings `AF_RATE_LIMIT_*`; add them to `environment` of `api` in `docker-compose.yml`.

## Metrics and alerts

`api:8000/metrics` and `scheduler:9101/metrics` are internal only (Caddy does not route them). A starting scrape config is in
`infra/observability/prometheus.yml`, the rules for alerts are in `alerts.yml` next to it. **There is no Prometheus in the stack,
so until you run one nobody is told about a failure**: look at `docker compose ps` from time to time. The health of the scheduler is
`scheduler:9101/healthz` with the names of the jobs that fail at the moment. Useful series: `af_api_request_seconds`, `af_stage_runs{status="failed"}`,
`af_runs{status}`, `af_oldest_active_run_seconds`, `af_scheduler_job_failures{task}`, `af_outbox_items{status="failed"}` (files of deleted matches that stayed), `af_watchdog_total` (a growing
`requeued_running` means workers are dying).
