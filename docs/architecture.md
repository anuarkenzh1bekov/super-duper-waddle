# ActionFlow: how the backend works

This describes the code as it is. What was planned and is not built is listed at the end; the plan itself is in
[plan.md](plan.md). Operations are in [runbook.md](runbook.md).

ActionFlow turns the video of a match from one camera into a report and answers questions of a coach with a verdict,
numbers and episodes. **There are no computer-vision models yet**: all stages of the pipeline except one are placeholders
that produce plausible data (`af_pipeline/stages/mock.py`). The exception is `proxy`, which runs ffmpeg. Everything around the
stages is real. A run in which a placeholder took part is `synthetic`: the flag is in the run, the match, the summary and the
timeline, and an answer of the agent has the warning `synthetic_data`.

## Services

| Service | What it does | Role in the database |
|---|---|---|
| `api` | FastAPI, the only entry point for the frontend: matches, consent, upload, runs, corrections, periods, links, report | `api_rw` |
| `scheduler` | One process: moves runs through the stage graph, watchdog, metrics after corrections, removal of files, cleanup | `pipeline_rw` |
| `worker-cpu`, `worker-gpu` | Celery workers that run stages and check uploaded videos. One GPU task at a time | `pipeline_rw` |
| `agent` | Answers questions. Internal HTTP, called only by the api. The only service that may reach the internet | `agent_ro` |
| `migrate` | Applies the SQL files and exits; the other services wait for it | superuser |
| `backup` | One dump of the database a day, checked by restoring it | superuser |
| `postgres`, `redis`, `minio`, `caddy` | State; messages; files; TLS, access check for files, the only open ports | |

Networks: `internal` has no way out. `queue` connects Redis with the api, the scheduler and the workers only: whoever can
write to the queue can start tasks, so neither the agent nor Caddy is there, and Redis asks for a password.

Shared packages: `common` (settings, database, S3, migrations, logs), `contracts` (stage graph, run events, error codes,
warnings of answers), `sports` (a plugin per sport: event types and their attributes, metrics, zones).

In the api, handlers (`af_api/routes`) decide who may do what and what belongs to one transaction; SQL is only in
`af_api/repo`, one module per subject. A test keeps it that way.

## Data

One Postgres, a schema per owner. The rule is one writer per table.

* `core`: what people entered. Matches, teams, consent records and withdrawals, videos, upload sessions, corrections, manual
  periods and calibration, share links, sessions, idempotency keys, audit log, queue of files to delete. Written by the api.
* `perception`: what the machine found. Runs, stages, events of a run, tracks, match events, metrics, clips, phases, team
  state, calibration, detected periods, reference tables of the sport plugins. Written by the pipeline.
* `agent`: questions and answers (`hypothesis`). Written by the agent.
* `read`: views that join the first two. **The report and the agent read only these.**

**Scope.** Every `read` view shows only the matches from the setting `app.match_ids`, which is set per transaction. Without
it a view is empty. `'*'` works only for trusted roles, so a mistake in the agent cannot open a foreign match. The views have
`security_barrier`; a test checks the final state of all of them. The same setting limits what the agent writes: it sees and
adds only questions of its match and answers each of them once (row rights on `agent.hypothesis`).

**Writes that cross schemas** go through functions with `security definer` and a fixed `search_path`: `create_run`,
`activate_run`, `cancel_run`, `provide_input`, `delete_match`, `withdraw_consent`, `finish_validation`, `reject_video`,
`cleanup_expired`. Rules such as "no run without consent" are inside them, so no service can go around them. Their errors
have the codes `AF001`..`AF006`, mapped in `af_common/runs.py`.

**Lock order** is always `core.match`, then `perception.run`, then `perception.stage_run`. The pipeline has no right to change a
match, so it takes that lock with `core.lock_match`. If Postgres still stops a transaction in favour of another one, the api
repeats the request and a worker repeats the saving of its result.

Units: time in milliseconds of the match video, coordinates in whole centimetres from a corner of the field. `x_att_cm` and
`y_att_cm` are turned so that the team of the event attacks to the right.

**Migrations** are SQL files in one line of history (`infra/migrations/versions`), applied by `af_common.migrate`. The checksum
of every applied file is stored, and the runner refuses to start if one of them was edited later: a change is a new file.
Functions and views that change more than once are in `infra/migrations/repeatable`, one object per file, in their current
form. They are applied again after the versions whenever the file differs from what the database has.

**Limits.** Every connection has a limit for one statement and for waiting for a lock: 20 s and 5 s in the api, 300 s and
20 s in the pipeline. The wait for a lock must stay below the minute after which a stage without a heartbeat is taken away.
Deleting a match has a longer limit of its own.

## Pipeline

```
probe                                          -> proxy, calibrate, detect
probe + detect                                 -> track -> teams
probe + calibrate + track + teams              -> game_state
probe + teams + game_state                     -> events
teams + game_state + events                    -> metrics
probe + proxy + events + metrics               -> clips
probe + teams + game_state + events            -> viewer_chunks
proxy + events + metrics + clips + viewer_chunks -> finalize
```
The graph is defined in `af_contracts/stages.py`. It lists **everything** a stage reads, also what an earlier stage needs already:
the cache key is made of it, and a stage that reads the result of another one fails. Waiting for a manual calibration stops only
`game_state` and what follows it.

* **State is in Postgres.** Redis carries only "run stage N" messages; if one is lost, the watchdog sends it again with
  growing pauses, also while the queue is busy with other stages. A message that comes twice is harmless.
* **Attempts are fenced.** A worker claims a stage and gets an attempt number. It writes files under
  `runs/<run>/<stage>/a<N>/` and commits with a compare-and-set on that number. A worker that was considered dead and comes
  back cannot commit. When the commit is interrupted (a deadlock, a lost connection), only the commit is repeated and not the
  work; a result that was saved although the answer was lost is recognized. Files of a failed attempt are removed. A worker
  that was killed cannot do that; what it leaves goes with the files of the run.
* **Heartbeat.** A stage without a heartbeat for a minute goes back to work, if the watchdog has seen its silence for half of
  that time while the database answered. So nobody is taken for dead because of an outage. After 3 failures the stage and the
  run fail; an error that a retry cannot fix fails at once. Pauses between attempts grow. An error of memory is counted
  separately (`resource_failures`), so that a stage can take a smaller batch next time.
* **Time limits.** A stage has 2 hours or its own limit from `AF_STAGE_TIMEOUTS`. The limit is written to the attempt when it
  starts, and the heartbeat and the watchdog read it there. The stage is asked to stop first; then come the soft and the hard
  limit of Celery and the watchdog. A result that is late is still accepted while its attempt is the current one.
* **Outages** (`outage.py`). When the database or the storage does not answer, a stage waits and is tried again with growing
  pauses, up to 5 minutes each. These tries do not count as failures. After 30 minutes and at least 5 tries the stage fails
  with the reason. This holds for the lookup in the cache, for a stage at work, for the saving of its result and for ffmpeg,
  which reads the video by itself: after an error there the storage is asked whether it answers. A connection that stays open
  without an answer is given up: after 20 seconds by ffmpeg, which then connects again, after a minute by the database driver.
  A refused access or a missing file is not an outage.
* **The end of a run** has a transaction of its own: the last stage, the status of the run and the activation of the first run of
  a match are not mixed. If the scheduler dies in between, its next pass finishes the run.
* **Cache.** Key = stage, version of its code, version of the sport plugin (only for the stages that use it), hashes of the
  outputs of all its dependencies, the settings it reads, manual input, hash of the files of its model. A hit takes the files
  of the earlier run, which stay where they are, and writes the database rows again; it needs every file of the manifest. If
  the files cannot be read or their rows cannot be written, the stage is computed again. **The version of the code is a
  number that a person raises.** A change of a stage without it gives old results. A setting that the stage reads without
  declaring it is an error. `pipeline_version` of a run is for people only: a hash of the source files that computed it.
* **Child processes** of stages (ffmpeg) are started by `af_pipeline/process.py`: own process group, killed when the run is
  canceled or the time is over and also when the worker itself is killed, an environment without passwords, signed addresses
  removed from error messages. The folder of a killed worker is removed by the next stage on that worker.
* **The 720p copy** (`stages/proxy.py`): H.264, at most 30 frames a second at a constant rate, without sound and without the
  metadata of the camera, which may hold the place. It reads the original from the storage by a signed address, and fails when
  the result is clearly shorter than the picture of the original (the sound may be longer).
* **The check of an upload** (`validate.py`) reads the header and then the last part of the file. The header alone is not
  enough: a copy that broke off still promises the whole match. If the picture ends more than 5 seconds and 2 % early, the
  video is rejected with `incomplete_file`; if it ends more than 5 seconds early but within the 2 %, the video is accepted
  with the warning `video_ends_early` and its real length. An early end counts only when it is seen twice in the same place,
  because ffprobe takes a lost connection for the end of a file. A file without an index may be too long to look through in a
  minute; then it is accepted, and the 720p copy, which reads all of it, decides. An error of the check itself is tried three
  times and then ends with `check_failed`, not with a verdict about the file.
* **A video that fails later.** When the last attempt of the 720p copy fails because of the file, and the attempt before it
  found the same (the same end, or a file that cannot be read), the video is rejected in the same transaction, unless some run
  could be computed from it. The match then takes another video, which starts by itself like the first. After a mix of
  failures only the run fails, and the video stays. The same holds when ffmpeg does not say that the input is bad: a fault of
  the worker looks the same for every video.
* **Large stages** save finished chunks and continue from them after a failure.
* **The first successful run** of a match becomes active by itself, later ones by hand. The report shows the active run.
* **Files of old runs.** Files of failed and canceled runs are removed after 30 days. Files of runs that are no longer shown stay
  unless `AF_OLD_RUN_FILES_KEEP_DAYS` is set. A run is marked first and its files are deleted an hour later, after a second
  check that no other run uses them through the cache. The rows stay, but such a run cannot become active any more.
* **Progress** is a log of events (`perception.run_event`). The api sends a snapshot and then the events after it as SSE;
  `Last-Event-ID` resumes without a gap. The text of an error stays in the database and the logs, clients get only its type.

**The scheduler** runs its jobs in one loop; a failing job is tried less and less often and does not stop the others. Files of
deleted matches are removed in a separate thread, because that can take minutes: an item is leased for 15 minutes and no
transaction is open meanwhile. Only the folders of a match and of runs that no longer exist are removed; an item that names
anything else fails. One run whose files or metrics cannot be processed does not keep the others waiting. `/healthz` on port 9101 fails when the loop has stood still for 5 minutes or this thread is
gone; `/metrics` is on the same port.

## What people change

* **Corrections** (delete, edit, add an event) never change the detected data. `read.events_effective` merges them, a later
  one wins per field, reverting removes only its own fields. Metrics computed from events are recalculated by the scheduler
  within seconds; `pending_recalculation` in the answer says that it has not happened yet. Clips follow the event: deleted
  with it, moved with it. When another run becomes active, a database function carries the corrections over by type, time and
  team; those without a match get the status `unmatched` and are listed for the coach. An event the coach added is left out
  if the new run has found it by itself; the new run is looked at after the other corrections, so a deleted event does not
  count as found. Only a correction of the active run can be reverted; for an older one the answer (409) names its copy in
  the active run. A correction is checked against the event, the periods and the length of the video.
* **Periods** (`PUT /matches/{id}/periods`) replace the detected list as a whole: times and the direction in which team A
  attacks. A period holds its start and not its end. Zones and questions about a half follow them. An event in no period has no
  attacking coordinates and is in no zone; the answer counts such events in `events_outside`.
* **Calibration**: at least four points, no three on one line, when a run waits for it.

**Repeated requests.** Requests that create something (match, consent, upload, run, correction, share link, question) and the
withdrawal of a consent take an `Idempotency-Key`: the same key with the same body gets the first answer and does nothing. The token of a share
link is not part of the stored answer; it is computed again from `AF_SHARE_LINK_SECRET` and the id of the link. A question gets
its id from the key, so it is asked once even when the answer of the agent was lost.

**Lists** that grow (matches, runs, corrections, events, clips, tracks, questions) take `limit` and `cursor` and answer with
`next_cursor`, which is null on the last page. The older `after_t_ms`, `after_ref` and `next` of the events still work.

Every change by the admin is written to `core.audit_log` with ids and codes, without names and texts, and kept for 90 days.

## Consent and deletion

A match needs a consent for filming to be created and to receive a video, and a consent for processing to be processed, asked
about or shown through a link. A consent for players under 18 needs the consent of their guardians: the api and a constraint
of the table check it. What one record says about players under 18 holds for the match: a later record needs the consent of
their guardians too. Processing and training count only together with filming, also when they were agreed to later. Records
are never edited, the role of the api has no right to. The admin reads them with `GET /matches/{id}/consent`.

* **Withdrawal** (`POST /matches/{id}/consent/withdraw`) is a record of its own. Taking back processing or filming cancels
  active runs, refuses new ones and questions, closes all share links and ends the sessions opened by them. An upload that is
  being completed at that moment leaves no file. The match and its video stay for the admin: withdrawal stops new use, it does
  not erase.
* **Erasing** is `DELETE /matches/{id}`: rows are gone at once, files are removed in the background and looked for once more an
  hour after the longest limit of a stage (three hours by default), in case a worker was still writing.
* Dumps of the database still contain a deleted match until they expire (30 days by default).

## Agent

A question is free text. The model is used twice: to write a plan and to put the result into words. **Code does the rest.**

1. The model gets the question and a description of the data (codes and counts, no names of teams or people) and returns a plan
   as JSON. A plan that does not fit is returned to it once with the reason.
2. Code runs the plan with typed tools: `describe_data`, `aggregate`, `list_events`, `rate`, `compare_cohorts`,
   `get_metric`, `state_at_events`, `to_clips`. At most 12 calls and 200 rows per answer of a tool. If more was found than listed, the answer
   carries the warning `more_found_than_listed`.
3. The verdict is a rule (`verdict.py`), policy `v1`:
   * Events of one team that follow each other closely share their windows, so they are not independent. They are counted as one
     episode. The share stays the ratio of all counts, and the interval is computed on a smaller, effective number of cases.
   * Fewer than 5 episodes in a group, or a 95 % interval wider than 50 points, is `insufficient`. With few episodes the interval
     is wider (quantile of Student instead of the normal one).
   * A difference of at least 10 points (5 for the accuracy of passes, `af_sports/football.py`) with the whole interval above zero
     is `confirmed`. If the interval starts below the threshold, the answer says that the effect may be smaller
     (`effect_may_be_smaller`).
   * The whole interval below the threshold is `not_confirmed`, anything else `insufficient`.
   * The comparison is repeated without low-confidence events, and if the verdict changes, it is `insufficient`.
4. Code writes the line with the verdict and the numbers in the language of the question (`texts.py`: English, Russian, Kazakh)
   and also words the comparison. The model may add a text about the extra steps, with placeholders instead of numbers. Code
   fills them in and refuses a text with a number, also in words, a verdict, a comparison or a team that does not come from the
   results. This check is a list of words in three languages, so it is a filter and not a proof; the line of the code comes first
   in every answer. A ready metric and a step about the event types of the two groups are not shown to the model; code lists their
   values. Known limit: a step about another type can have the same numbers by chance or by definition (all shots, when every shot
   follows a loss), and the model sees it.

The thresholds are rules chosen in advance, not values fitted to matches. In a simulation without any effect the rule said
`confirmed` in 1 to 3 % of the cases; the price is that it misses real effects more often than a rule that counts every event
(an effect of 25 points with 60 losses is found in about 46 % of the cases). Episodes are assumed to be independent of each other;
one match says nothing about another one.

**Many questions about one match.** The rule is for one question. Whoever asks many finds a difference that is only chance:
in a simulation of 36 comparisons without any effect, 56 % of the matches had at least one `confirmed`. The verdict of a
question does not change with the number of other questions, or the same question would get different answers. Instead every
`confirmed` result holds `confirmed_up_to`: with how many comparisons its interval would still be above zero (Bonferroni).
When the match has had more different ones, the answer says so and has the warning `many_comparisons`; in the simulation 7 %
of the matches were left with a false `confirmed` without that warning. The agent gets only the number of the earlier
comparisons, not the questions. Questions that are answered at the same moment do not count each other.

An answer has warnings with a code: `synthetic_data`, `metrics_pending` (stored metrics do not include the last corrections yet),
`step_failed`, `many_comparisons`. A question after a withdrawal is refused with `consent_required`, also when it was already
waiting: the consent is read again before every request to the model and before the answer is stored.

A request that fails for a moment (limit of the vendor, error 5xx, timeout) is repeated once after a second, if at least 5 seconds
of the question are left. No request starts later than 120 seconds after the question.

The vendor of the model is a setting (`llm.py`). A question is stored and answered in the background; at most
`AF_AGENT_MAX_QUESTIONS` at the same time. Guests of a link cannot ask.

`evaluation/questions.json` holds questions with what must be computed for each, part of them in English, Russian and
Kazakh. `af_agent.evaluate` asks a real model and gives separate scores for the questions that must be answered, those that must
be refused and those where both are right: a model that refuses everything fails. In CI the same set runs with prepared plans:
that checks the tools, the verdict and that wrong plans fail, **not** how well a model understands a question. **No real model
has been run on it yet.**

## Files and access

The bucket is private. Video is uploaded in parts straight to the storage by addresses the api signs. Downloads go through
Caddy, which asks the api first (`/internal/media-auth`); the api signs that one request and the signature never reaches the
browser. The admin may read everything of a match. A guest reads the report and, of the files, only the video and the 2D viewer;
about a run a guest sees the status, the progress and `synthetic`. The browser asks again at every use of a file
(`private, no-cache`), so a revoked link gets nothing with its next request.

An uploaded file is not trusted. The type a client names is stored only if it is a known video type. ffprobe runs in a cpu
worker without a shell, with a time limit and with lists of allowed protocols and containers: a playlist disguised as a
video would otherwise make it request internal addresses. **Any later stage that opens the original with ffmpeg must use the
same `SAFE_INPUT`.**

Each service has a storage user with only the rights it needs. The workers, which open the uploaded files, can read a video and
cannot change or delete it. The files of matches are removed by the scheduler, and by the api when it refuses an upload.

Access: one admin token, of which only the hash is configured, and share links (a token that cannot be guessed, hash stored, 30 days,
read only, can be revoked). Both are exchanged for a cookie; each has its own, so an admin who opens a link stays the admin. A foreign
match looks the same as a missing one. Unsafe requests need the header `x-af-csrf` and `SameSite=Strict` cookies. Limits per
address and for logins, questions, uploads and open event streams are counted in memory. The address in `X-Forwarded-For` is believed
only when Caddy sends it (`AF_TRUSTED_PROXY`). The logs of the api and of Caddy keep only the network of a
visitor (`/24`, for IPv6 `/48`).

## Checks

`tests/unit` needs nothing, `tests/db` needs a Postgres: it applies the real migrations and connects as the real roles. CI also
runs the linter, the type checker, an audit of dependencies (it blocks only the weekly run), asks for a coverage of 90 %, builds the image, starts the whole
stack and walks through the product with `scripts/smoke.py`.

## Planned and not built

| Plan | Now |
|---|---|
| Computer-vision models, Parquet artifacts, one time base for all stages | Only the 720p copy is real; placeholder stages, JSON; every stage depends only on the graph above |
| Alembic | Own runner for SQL files with checksums |
| User interface | Only the api; its documentation is at `/v1/docs` (open to everybody, `AF_API_DOCS=false` switches it off) |
| Roles of an own migration user | `migrate` connects as the superuser and creates objects as `af_owner` |
| Export to PDF and CSV, rendered clip files | Clips are time ranges of the video |
| Corrections of tracks and teams | Only events, periods and calibration |
| Accounts | One admin and share links |
| Streaming of the answer, suggested questions, feedback, re-run with other assumptions, cache of answers | A stored answer that the client asks for |
| Schema `eval`, markup by hand of real matches | A question set in a file |
| Prometheus and Grafana in the stack, messages about failures | Metrics are exported; a scrape config and rules for alerts are in `infra/observability` |
| Decoding in a worker without a network, limited exit of the agent | Workers have no internet but reach the internal network; the agent may reach any address |
| gitleaks, trivy, ZAP | `pip-audit` |
| A copy of the dumps on another server | Dumps in a volume or a folder of your choice, encrypted if `AF_BACKUP_PASSPHRASE` is set; the copy is up to you |
| Versioning of the bucket | Video files have no backup |
