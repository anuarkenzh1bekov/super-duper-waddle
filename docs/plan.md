# ActionFlow: the original plan of the backend

> This is the plan written before the code. It is kept for the ideas that are not built yet. **It does not describe the
> system**: some parts were built differently and some do not exist. What exists is in [architecture.md](architecture.md),
> which also lists the differences.

## Context
ActionFlow turns single-camera match video into a game review and answers coach questions with a verdict, numbers and clips. The repository currently contains only a README and a PDF with the product plan. A fast and reliable backend is needed; deadlines are not a criterion. ML models are not designed here: the backend sees them as stages with contracts, and during development the stages are replaced with stubs (mock).

## Decisions made (from discussion)
| Topic | Decision |
|---|---|
| Style | **3 services**: `api`, `cv-pipeline`, `agent`; modules with ports inside |
| DB | **One Postgres, schemas per owner** (`core`, `perception`, `agent`, `read`); foreign data is read only through views; roles `api_rw`, `pipeline_rw`, `agent_ro` |
| User corrections | Separate table `correction`, applied through the view `events_effective` |
| Metrics | Standard metrics are stored ready-made; non-standard metrics are computed on the fly by the agent from `events_effective` |
| Players | Unnamed for now; `track.player_id` is nullable, table `player` is reserved for the future |
| Orchestration | **Celery + Redis** (transport only); state in Postgres (`run`, `stage_run`); dispatcher, watchdog with heartbeat, `waiting_for_input` pause |
| Video chunks, parallel GPUs, bad-video policy | Settings; decided after measuring real models |
| Agent | LLM plans and formulates; **code** computes, substitutes numbers and issues the verdict; questions are fully free-form; cloud LLM sits behind a provider interface |
| Video | MP4 + Range, 720p proxy |
| 2D diagram | Precomputed chunks (~30 s, 10 Hz) in S3; frontend fetches them via presigned links |
| Access in MVP | Admin token + public read-only links by token; owner field in schema |
| Repository | Monorepo: 3 services + shared packages |
| Original videos | Kept, deleted on request (cascade) |
| Languages | Whole backend in Python (api on FastAPI). Go for api was considered and rejected: the bottlenecks are not in api, and the cost is two languages and neutral contracts. Rust only point-wise, after profiling hot CV loops (PyO3); not part of the plan |
| Sport plugins | Shared package `sports` (library), used by `cv-pipeline` and `agent` *(assumption, not confirmed)* |

## Services
- **api** (FastAPI): the only entry point for the frontend; video upload goes directly to S3 via presigned multipart; matches, reports, events, metrics, clips, PDF/CSV export (asynchronous); manual calibration (4 points) and corrections; SSE progress; proxy to agent; owns schema `core`.
- **cv-pipeline**: stages `probe, proxy, calibrate, detect, track, teams, game_state, events, metrics, clips, viewer_chunks, finalize` (dependency graph in section "Pipeline"); GPU workers (detect, teams, calibrate) and CPU workers (everything else); sport plugins; writes Parquet to S3 and data to `perception`. Video is cut into chunks at detect; track runs over the whole detection stream.
- **agent**: internal HTTP for `api`; reads only `read.*` via role `agent_ro`; writes only to `agent.*`.
- Auxiliary: `scheduler` (dispatcher + watchdog), `postgres`, `redis`, `minio`, `proxy` (Caddy/nginx, TLS), `prometheus`, `grafana`.
- Links: api to pipeline through the queue; pipeline to api progress through Redis pub/sub, then SSE; api to agent synchronous HTTP with a timeout; agent to data by reading views; large files only through S3.

## Data model
- `core`: match (sport, `active_run_id`, owner, consent flags), video_asset (+ quality_report), calibration, team, player (for the future), correction, share_link.
- `perception`: run (config/model/plugin versions, GPU-seconds), stage_run (cache key, artifact, heartbeat), track, event (+confidence, source rule/model/manual), event_participant, metric, metric_evidence, clip, model_version.
- `agent`: hypothesis, hypothesis_step, hypothesis_claim (each number maps to a step).
- `read`: events_effective, metrics_effective, tracks_effective, clips, confidence_summary.
- Key idea: a match has many runs; the user and the agent see `active_run_id`; ablations and model comparisons run in parallel without breaking the report.
- Per-frame tracks live only in Parquet; indexes `(run_id,type,time)`, `(run_id,team)`.

## Pipeline
- A stage is a function from input artifacts plus config to an output artifact, with cache key `hash(inputs, config, model version)`.
- Atomic artifact write (tmp, then rename), then status `succeeded`; checkpoints per chunk at detect.
- Worker heartbeat; the watchdog returns stalled stages to the queue; stages are idempotent.
- Statuses: pending, running, succeeded, failed, `waiting_for_input` (calibration failed, waiting for 4 points).
- Mock stages for developing the whole backend without models.
- **Stage graph:** `probe → {proxy, calibrate (early, parallel), detect}`; `detect → track → teams`; `{calibrate, track, teams} → game_state → events → metrics → {clips, viewer_chunks} → finalize`. Manual calibration blocks only the dependent stages (`game_state` and later), while the GPU keeps running `detect`.
- **Single time scale:** `proxy` creates `timebase.json` (CFR at the analysis rate of 10-25 frames/s); all stages use only this timebase.
- **Artifacts:** `runs/{run_id}/{stage}/...` in S3, `manifest.json` (input hashes, config, versions, counters, timings, quality metrics), marker `_SUCCESS` written last. Cache key = hash(input artifacts + config + model/plugin version).
- **Checkpoint `detect`** = a video chunk (2 min by default, configurable); detections go to `chunk_NNNN.parquet`; `track` runs over all detections at once (without reading video).
- **Quality gates** at each stage: `ok` / `warning` (recorded in `run.warnings`, visible in the report) / `waiting_for_input` / `failed`; thresholds live in config.
- **The sport plugin defines:** the pitch model and calibration key points; the way teams are split (football: kit color + goalkeeper; volleyball: side of the net, with side changes between sets); pitch boundaries and ball interpolation rules; event detectors; tactical metrics.
- **Impact of corrections:** manual calibration triggers `game_state`; merging or splitting tracks triggers `teams`/`game_state`; editing an event triggers only `metrics`, `clips`, `finalize`; changing the detector triggers `detect`; changing event rules triggers `events`.
- **Clips:** stored as time ranges (the player plays the interval from the proxy); files are rendered only for "moments for review", hypothesis evidence, and export/sharing.
- **Run activation:** the first successful run of a match becomes active automatically; later runs are activated manually (`active_run_id`).
- **GPU:** one GPU task at a time; small chunking (the detect chunk) allows short stages of other matches to be inserted by priority.

## Agent
- LLM: classify the question type → structured plan (validated by schema) → tool calls → template-based formulation.
- Tools (read-only, typed, no SQL): `describe_data`, `aggregate`, `list_events`, `rate`, `compare_cohorts`, `get_metric`, `state_at_events`, `to_clips` (details in section "Agent tools").
- Numbers in the answer are filled in by code from tool results (`result_id`); the LLM does not write numbers.
- The verdict follows rules: few episodes give "insufficient data"; a difference from the baseline plus a confidence interval gives "confirmed" or "not confirmed"; many low-confidence events add a caveat. Thresholds are configurable.
- Named zones and the glossary come from the sport plugin; questions about a player go through the track selected in the UI; conditional role from average position.
- An unsupported concept leads to a refusal with a hint, or to one clarifying question.
- Limits on steps, time and cost; cache; step streaming over SSE; user questions are treated as untrusted text.
- Question templates are plan recipes and do not restrict what can be asked.

## API and delivery
`/v1`, OpenAPI as the contract for React, unified error format, pagination, idempotency keys for upload and run start, IP limits. SSE: run progress and the agent answer stream. Presigned links with a short TTL.

## Cross-cutting requirements
- Observability: JSON logs with `run_id/stage/match_id`; metrics for stage duration, GPU-seconds per match, queue length, agent latency and tokens; alerts to Telegram.
- Security: DB roles with minimal privileges, ffprobe validation of uploads, limits, secrets from env, CORS.
- Privacy: consent flags for filming and for training (default: no), cascading delete (S3, DB, cache, agent logs), revocation of public links.
- Backups: nightly Postgres dump, S3 versioning, restore verification.
- Tests: end-to-end on mock stages, contract tests between services, golden tests for metrics, tests for agent tools and the verifier (invented numbers must be rejected).
- Evaluation: offline tasks (not a service), schema `eval`, reproducibility through run versions; a set of ~100 questions includes ambiguous and unanswerable ones.

## PDF rule
The product plan (PDF) is not committed to the repository: it is not added to commits, and `*.pdf` is added to `.gitignore`. The needed conclusions from it live in `docs/` as text (ADRs, contracts).

## Repository structure
`services/api`, `services/cv-pipeline`, `services/agent`, `packages/contracts` (schemas: events, plans, responses), `packages/sports` (football/volleyball plugins, glossary, zones), `packages/common` (DB, S3, logs), `infra/` (compose, migrations per schema), `docs/` (ADRs, stage contracts).

## Repository tree
```
actionflow/
├── services/
│   ├── api/            app/{routes,domain,adapters,main.py}, tests/
│   ├── cv-pipeline/    pipeline/{engine,stages(+mock),ports,adapters,artifacts}, worker_gpu.py, worker_cpu.py, scheduler.py, tests/
│   └── agent/          agent/{planner,tools,verdict,verifier,llm,server.py}, tests/
├── packages/
│   ├── contracts/      schemas: events, plans, responses, SSE messages
│   ├── sports/         football/, volleyball/ (events, zones, tactics, glossary, recipes)
│   └── common/         DB, S3, logs, settings
├── evaluation/         sets, metrics, reports (schema eval.*)
├── infra/              docker-compose.yml, migrations/(core,perception,agent,read,eval), db-roles.sql, observability/
├── docs/               adr/, stage-contracts.md
├── .gitignore          (including *.pdf)
└── README.md
```
Interaction diagram: browser → proxy → api; api → Redis (queue) → scheduler/workers; api → agent (HTTP); agent → Postgres `read.*` (read-only); all services → MinIO (S3) for large files; the external LLM is reached only from agent.

## DB schema (details, agreed)
**Rules:** one writer per table; human input in `core`, machine output in `perception`, merge in `read`; FKs only from `perception` to `core` (CASCADE by match), back-references without FKs; uuid v7 (generated by the application) for match/run/hypothesis, bigint identity for events/metrics/clips; time `t_ms` from `timebase` + `frame_idx`; coordinates in whole centimeters (`x_cm`, `y_cm`, origin at a corner of the pitch); the DB stores reason codes and parameters, not localized text; lookup tables for event/metric types instead of enums (filled from the plugin); hard cascading delete + `deletion_outbox` for S3.

**core:** `sport`, `match` (+ pitch dimensions, consent_filming, consent_training=false), `match_team` (side A/B, is_ours, kit colors), `video_asset` (seq_no, offset_ms, sha256, fps, is_vfr; one file in MVP), `upload_session`, `manual_calibration`, `match_period` (manual periods, attack direction), `correction` (target_kind/target_id, action delete/edit/add/merge_tracks/split_track/relabel_team, payload, before, reverted_at; reverted by marking; for carrying over between runs: `anchor` jsonb (type, t_ms, team), `origin_correction_id`, `match_status` applied/unmatched), `share_link` (stores a hash of the token), `hypothesis_feedback`, `export_job`, `idempotency_key`, `deletion_outbox`.

**perception:** `model_version`, `sport_event_type`, `sport_metric_def`, `run` (purpose, config, config_hash, plugin/pipeline version, parent_run_id, warnings, quality, artifacts, gpu/cpu seconds), `stage_run` (gate, cache_key, input_hashes, reused_from, heartbeat), `stage_chunk`, `active_run` (written only by function `perception.activate_run`; a run is created by function `perception.create_run`), `calibration_segment`, `run_period`, `track`, `phase`, `event` (match_id denormalized, sequence_no, outcome, confidence + conf_components, x2/y2, attrs jsonb), `event_participant`, `metric` (scope, window, ci, n_samples, stale, artifact_key, evidence_windows), `metric_evidence`, `clip`/`clip_event` (reason_code + params, file_key rendered lazily).

**agent:** `hypothesis` (match_ids, run_ids, correction_watermark for the "outdated" flag, plan, verdict, answer, prompt/tools versions, tokens, cost), `hypothesis_step` (tool/args/result_id/result/hash), `hypothesis_claim` (step_id is required), `hypothesis_evidence` (time ranges), `answer_cache`.

**eval:** `eval_set`, `eval_item`, `eval_result`, `hypothesis_gold` (tags ambiguous/unanswerable), `hypothesis_eval`.

**read (contract):** all views filter by `read.allowed_matches()` (reads the session's `app.match_ids`; empty by default); `match_context`, `events_effective` (event_ref `e:N`/`c:N`, corrections applied), `event_participants_effective`, `phases`, `tracks_effective`, `metrics_effective` (stale=false), `clips`, `confidence_summary`, `sport_event_types`, `metric_defs`, `match_status` (match status is computed from runs; the pipeline does not write it to `core`).

**Corrections across runs:** when `finalize` of a new run completes, a task in api copies open corrections to the new run by anchor (type, time ±1-2 s, team); corrections without a matching pair get `match_status=unmatched` and are shown to the coach as a list.

**Rights:** `migrator` (owner of objects), `api_rw` (writes `core`; reads `read`, `perception.run`/`stage_run`, `agent`; EXECUTE create_run/activate_run), `pipeline_rw` (writes `perception`; reads the needed `core` tables), `agent_ro` (`read.*` only; writes `agent.*`), `eval_rw`, `metrics_ro`.
**Migrations:** one shared history (Alembic) in `infra/migrations`; a `migrate` container runs before the services start.
**Indexes:** event(run_id,type_code,t_ms), event(run_id,team_side,type_code), event(match_id), event_participant(run_id,track_id), metric(run_id,name), partial correction(match_id,run_id) WHERE reverted_at IS NULL, stage_run(status,heartbeat_at).

## Agent tools (details, agreed)
**Control:** the LLM drafts a structured plan once; code validates it and deterministically runs the main comparison and the mandatory checks; then a limited number of extra calls is allowed (≤12 in total, 5 s request timeout, 30 s per question, ≤200 rows per tool response). Tool results are deterministic: `result_id = hash(tool, normalized args, scope, correction version)`.

**Building blocks:** `EventFilter` (types, team, period, time, zone + zone_of, outcome, participant, attrs, phase, min_confidence; everything is validated against the plugin's lookup tables, errors are returned in structured form with hints, ≤2 correction attempts) and an outcome `Predicate` (event type, who relative to the source, window, happened/did not happen).

**Tools:** `describe_data` (always first), `aggregate` (count/share/mean/median/sum + group_by), `list_events` (≤50), `followed_by` (the main primitive for hypotheses: window only within the same period, censoring in `n_censored`, first matching event, `dedupe_ms`), `compare_cohorts` (proportions: Wilson CI, Newcombe CI for the difference, Fisher; continuous: bootstrap with fixed seed), `get_metric`, `state_at_events` (team state at the event moment, with an offset), `to_clips` (supporting and refuting examples). Quality (share of low-confidence events, mean confidence) is built into every tool result.

**Result envelope:** `result_id`, `tool`, `scope`, `data` (numbers by paths such as `$.rate`), `n`, `quality`, `event_refs`, `truncated`, `warnings`, `elapsed_ms`; a claim references `(result_id, path)`.

**Verdict (three labels + reason code):** n < n_min (5) → insufficient/few_episodes; width of the difference CI > max_width (50 percentage points) → insufficient/wide_ci; lower CI bound > 0 and difference ≥ min_effect → confirmed; whole CI below min_effect or reverse effect → not_confirmed; otherwise insufficient/inconclusive. Automatic sensitivity check (recalculation without low-confidence events; a verdict change → insufficient/depends_on_recognition_quality); caveat when the share of low-confidence events > 1/3; verdict only from the plan's main comparison, everything else is labeled "observations"; thresholds live in a versioned `verdict_policy` (stores `policy_version`) and are tuned on real matches; for metrics, `min_effect` comes from `sport_metric_def`.

**Response types:** hypothesis (with verdict), descriptive, episodes, comparison. **Comparison baseline:** explicit → the complement of the group within the same match → the same group in another period/match; must not overlap the group (checked). **Assumptions** (definitions of "long", "in the center", etc.) default to the plugin glossary, are shown in the answer, and can be changed with one click; a clarifying question is asked only when it is required.

**Text without invented numbers:** the LLM writes text with placeholders `{{result_id:path}}`; any digit outside placeholders causes rejection; one correction attempt, then a deterministic template answer with no LLM prose.

**Schema changes caused by the agent:**
- `perception.team_state` at a 1 s step: run_id, team_side, t_ms, centroid_x/y_cm, def_line_cm, width_cm, depth_cm, hull_area_cm2, n_tracked, possession_side; view `read.team_state`. Per-player series (`track_state`) are deferred; individual indicators are stored as ready-made metrics per track.
- `track.position_role` (LB/CB/RB/CM...) plus confidence, derived from average position.
- `sport_zone` (zone lookup from the plugin), and columns `x_att_cm`, `y_att_cm` in `read.events_effective` (coordinates normalized to the team's attack direction via `match_period`).
- Event attribute dictionary in the plugin: `pass_length_cm`, `restart_kind` (goal_kick/free_kick/throw_in/open_play), receiver, etc.

## API (details, agreed)
**Rules:** `/v1`, JSON, uuid, `Accept-Language` ru/kk/en; errors as `problem+json` with `code` and `params` (no ready-made text); cursor pagination `{items,next_cursor}`; `Idempotency-Key` on create requests; **`principal`** (admin, or "link to match X, read-only"), through which all access checks go (accounts will add a new kind of principal later); responses for run data are cached (`ETag` = run_id + correction version).

**Upload and parsing:** `POST /matches` (without filming consent: 422) → `POST /matches/{id}/uploads` → `POST /uploads/{id}/parts` (presigned, per part) / `GET /uploads/{id}` (resume) → `POST /uploads/{id}/complete` (status `validating`) → worker checks the file with ffprobe in isolation (`rejected` with a reason, or `ready` with warnings) → **the first run starts automatically**, later `POST /matches/{id}/runs` calls are manual → SSE `GET /runs/{id}/events` (on connect, first `run.snapshot` from Postgres, then live deltas: `stage.started/progress/finished`, `run.warning`, `run.needs_input` {calibration, frame_url, pitch points}, `run.finished/failed`) → `POST /matches/{id}/calibration` → reading the report: `GET /matches/{id}`, `/summary`, `/events` (filters), `/timeline`, `/metrics`, `/tracks`, `/clips`, `/video`, `/viewer`.

**Question and answer:** `GET /matches/{id}/suggested-questions`; `POST /matches/{id}/questions` {text, language, context (selected track, moment)} → 202 + `hypothesis_id`; SSE `GET /hypotheses/{id}/stream` (`plan`, `step`, `verdict`, `answer`, `done`/`error`); `GET /hypotheses/{id}` (verdict + reason code, text, numbers with intervals, assumptions with replacement options, caveat codes, steps, "supporting/refuting" clips, `stale` flag); `POST /hypotheses/{id}/rerun` {assumptions} (new hypothesis with the original as parent); `POST /hypotheses/{id}/feedback`; history `GET /matches/{id}/hypotheses`. The question runs to completion and is saved even if the page is closed. **Public links can only read the report; questions through them are forbidden.**

**Other:** corrections (`POST /matches/{id}/corrections`, `DELETE /corrections/{id}`, `GET …?status=unmatched`), runs (`GET/POST runs`, `activate`, `cancel`), links (`POST /matches/{id}/share-links`, token shown once, `DELETE /share-links/{id}`, reading `/shared/{token}/...` with the same handlers), export (`POST /matches/{id}/exports`, `GET /exports/{id}`), `DELETE /matches/{id}` (asynchronous, cascade), `/healthz`, `/readyz`. Internal contract: api to agent is a streaming `POST /internal/v1/ask`; api to pipeline goes through DB functions and Celery tasks (no HTTP).

**Serving heavy files (refines the earlier presigned decision):** video, 2D chunks and clips are served through the proxy with an access check (auth_request; the proxy streams bytes from MinIO); video upload stays presigned multipart. Api does not issue links for these files. It checks that the resource belongs to the match and to the token.

## Security and privacy (details, agreed)
**Threat model:** assets (videos of people and children, match data, tokens, LLM key, GPU time); adversaries (internet, link holder, malicious file, malicious question, compromised container, our own mistakes).

**Perimeter:** only 80/443 exposed; Postgres, Redis, MinIO, agent, Grafana, Prometheus only on the internal network (consoles via SSH tunnel/VPN); TLS, HSTS, strict CORS, CSP, `X-Content-Type-Options`, frame denial, `Referrer-Policy: no-referrer`; limits per IP and per subject (stricter on `/questions`, `/uploads`, failed logins), body size limits.

**Access:** admin token ≥256 bits, hash in secrets, constant-time comparison, one-command rotation. Report link: 256-bit token, hash stored in DB, shown once, bound to a match, read-only, default lifetime 30 days, revocable, no LLM. The token is exchanged for an HttpOnly/Secure/SameSite cookie with a redirect to a clean address; the proxy strips the token from logs. The admin also gets a session cookie (needed for `<video>` and auth_request). CSRF: `SameSite=Strict` + JSON only + a custom header. IDOR: all requests are filtered by the subject's matches; test matrix subject × endpoint × foreign match.

**Uploads:** limits on size, duration and concurrent uploads; abort of unfinished multipart uploads after 2 days; type detected from content; validation and decoding in an isolated worker (no network, not root, CPU/memory/time limits, ffmpeg with a protocol allowlist, up-to-date versions); private bucket with least-privilege access (api signs only `uploads/`, pipeline writes `runs/` and reads originals, agent has no S3 access); host disk encryption.

**DB:** roles with minimal privileges, `agent_ro` + `allowed_matches()`, SECURITY DEFINER with a pinned `search_path`, `statement_timeout` for the agent, access only from the internal network, encrypted backups with an off-server copy and restore verification.

**Agent/LLM:** the question is untrusted; tools only read and are limited to the match; free-text user input (match/team names) never goes into the prompt (the LLM sees codes, and code substitutes names after generation); the agent container's egress goes only to the LLM host; no code execution or browsing; LLM output is displayed as plain text. Limits: question length (~500 characters), questions per minute/day per subject, daily token budget, automatic shutdown on a cost spike; only question text, codes and aggregates go to the provider; the LLM key is only in the agent container and is never logged.

**Secrets and build:** `.env` outside git, separate docker secrets per service, gitleaks in pre-commit and CI; images pinned by digest, trivy, pip-audit, lock files; model weights verified by `weights_sha256`, formats safetensors/weights_only, and no unsafe pickle; containers not root, no privileged mode, `cap_drop: ALL`, no docker socket; host: firewall, SSH keys only, fail2ban, automatic updates.

**Logs and audit:** logs contain no tokens or personal data (redaction in proxy and app); audit table for admin actions (creating/revoking links, deleting a match, activating a run, corrections), retained 90 days; alerts: spike in 401/403, unusual link access, rising LLM cost, stalled stages. Resource protection: ≤3 concurrent runs per subject, video length/size limits, stage timeouts, free-tier limit enforced on the server.

**Privacy:** faces are not recognized (no biometric identification; recorded in the policy); `core.consent_record` replaces the consent flags in `match`: version of the terms, who accepted, when, scope (filming / processing / training), and separately the consent of legal guardians of minors; training on video only with separate explicit consent (default: none), and the dataset takes only such matches; match deletion: DB cascade (including `agent`), files via outbox with retries, cache and export reset, link revocation, "deleted" confirmation; backups are kept 30 days, and the residual presence of deleted data in backups is stated in the policy; a public link is a data disclosure (warning in the UI, expiry, revocation).

**Security tests (in the evaluation set):** IDOR matrix; agent cannot see a foreign match (`allowed_matches()`); a set of prompt-injection questions must be refused; upload fuzzing; secret and dependency scanning in CI; baseline ZAP scan against the test stand. **Incident response:** `docs/runbook.md` with commands: revoke all links, rotate the admin token, rotate the LLM key, restore the DB from backup.

**Hosting:** decision deferred; everything runs in containers and S3-compatible storage so it can be moved. Before the pilot, check legal requirements (to my knowledge, Kazakhstan's law "On Personal Data and Its Protection" requires databases with personal data of Kazakhstan citizens to be stored on servers in Kazakhstan; to be verified with a lawyer or the university).

## Open questions (to be resolved as we go)
- Where to host video and the database (legal side, before the pilot).
- Video chunk size, number of GPUs, bad-video policy (after measuring models).
- To confirm: sport plugins as a shared package.
- Whether accounts are needed for the pilot with coaches.
- GPU model and VRAM.

## Implementation order (when we start coding)
1. Skeleton: compose, schemas and migrations, DB roles, upload to S3, pipeline engine with mock stages and SSE.
2. Agent on mock data: tools, verifier, question set.
3. Real CV stages behind ports, Parquet, 2D chunks.
4. Sport plugins, metrics, clips, report, export.
5. Evaluation module, user corrections, privacy and deletion.

## Verification
- `docker compose up` brings up everything; a test video goes through the mock stages to `succeeded` with progress shown in SSE.
- Kill a worker in the middle of a stage: the watchdog restarts it, and finished stages are not recomputed.
- A repeated run takes stages from cache; a model version change recomputes the dependent stages.
- Agent: numbers in the answer are a subset of the tool results; missing data gives "insufficient data"; role `agent_ro` cannot write to `core`/`perception`.
- Calibration fails → `waiting_for_input` → input of 4 points → processing continues.
- Deleting a match erases the data in S3 and DB.
