-- 0002_perception: машинные результаты (пишет cv-pipeline). FK только perception -> core.

-- ---------- справочники (заполняются из спорт-плагинов при старте) ----------
create table perception.model_version (
  id bigint generated always as identity primary key,
  kind text not null,
  name text not null,
  version text not null,
  weights_sha256 text,
  s3_key text,
  params jsonb not null default '{}',
  trained_on text,
  created_at timestamptz not null default now(),
  unique (kind, name, version)
);

create table perception.sport_event_type (
  sport text not null references core.sport (code),
  code text not null,
  kind text not null default 'point' check (kind in ('point', 'interval')),
  participant_roles jsonb not null default '[]',
  attrs_schema jsonb not null default '{}',
  primary key (sport, code)
);

create table perception.sport_metric_def (
  sport text not null references core.sport (code),
  name text not null,
  unit text not null default '',
  scopes text[] not null default '{match}',
  min_effect double precision,
  description_code text,
  primary key (sport, name)
);

create table perception.sport_zone (
  sport text not null references core.sport (code),
  code text not null,
  polygon jsonb not null,
  relative_to_attack boolean not null default true,
  primary key (sport, code)
);

-- ---------- прогоны ----------
create table perception.run (
  id uuid primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  video_asset_ids uuid[] not null default '{}',
  status text not null default 'pending'
    check (status in ('pending', 'running', 'waiting_for_input', 'succeeded', 'failed', 'canceled')),
  purpose text not null default 'production' check (purpose in ('production', 'ablation', 'eval')),
  label text,
  config jsonb not null default '{}',
  config_hash text not null,
  plugin_version text,
  pipeline_version text,
  parent_run_id uuid references perception.run (id) on delete set null,
  warnings jsonb not null default '[]',
  quality jsonb not null default '{}',
  artifacts jsonb not null default '{}',
  gpu_seconds double precision not null default 0,
  cpu_seconds double precision not null default 0,
  created_at timestamptz not null default now(),
  started_at timestamptz,
  finished_at timestamptz
);
create index run_match_idx on perception.run (match_id, created_at desc);
create index run_active_status_idx on perception.run (status)
  where status in ('pending', 'running', 'waiting_for_input');

create table perception.stage_run (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references perception.run (id) on delete cascade,
  stage text not null check (stage in (
    'probe', 'proxy', 'calibrate', 'detect', 'track', 'teams',
    'game_state', 'events', 'metrics', 'clips', 'viewer_chunks', 'finalize')),
  status text not null default 'pending'
    check (status in ('pending', 'queued', 'running', 'succeeded', 'failed',
                      'waiting_for_input', 'canceled')),
  gate text not null default 'ok' check (gate in ('ok', 'warning', 'waiting_for_input', 'failed')),
  queue text not null check (queue in ('cpu', 'gpu')),
  -- attempt растёт при каждом взятии в работу и служит токеном ограждения (fencing):
  -- поздний коммит устаревшего воркера не проходит
  attempt int not null default 0,
  -- failures считает только настоящие сбои (ожидание ввода и перезапуск сторожем не считаются)
  failures int not null default 0,
  cache_key text,
  input_hashes jsonb not null default '{}',
  output_hash text,
  artifact_prefix text,
  reused_from uuid references perception.stage_run (id) on delete set null,
  progress real not null default 0 check (progress >= 0 and progress <= 1),
  worker_id text,
  queued_at timestamptz,
  heartbeat_at timestamptz,
  started_at timestamptz,
  finished_at timestamptz,
  error jsonb,
  quality jsonb not null default '{}',
  needs_input jsonb,
  unique (run_id, stage)
);
create index stage_run_watch_idx on perception.stage_run (status, heartbeat_at);
create index stage_run_cache_idx on perception.stage_run (stage, cache_key) where status = 'succeeded';

-- чекпоинты длинных стадий (detect): один кусок видео = одна запись
create table perception.stage_chunk (
  stage_run_id uuid not null references perception.stage_run (id) on delete cascade,
  chunk_no int not null,
  t_start_ms bigint not null,
  t_end_ms bigint not null,
  status text not null default 'done' check (status in ('done', 'failed')),
  cache_key text not null,
  artifact_key text not null,
  finished_at timestamptz not null default now(),
  primary key (stage_run_id, chunk_no)
);

-- лог событий прогона: источник SSE (снимок + события с id больше последнего увиденного)
create table perception.run_event (
  id bigint generated always as identity primary key,
  run_id uuid not null references perception.run (id) on delete cascade,
  at timestamptz not null default now(),
  kind text not null,
  stage text,
  payload jsonb not null default '{}'
);
create index run_event_run_idx on perception.run_event (run_id, id);

-- активный прогон матча; пишется только функцией perception.activate_run
create table perception.active_run (
  match_id uuid primary key references core.match (id) on delete cascade,
  run_id uuid not null references perception.run (id) on delete cascade,
  mode text not null check (mode in ('auto', 'manual')),
  activated_at timestamptz not null default now()
);

-- ---------- результаты прогона ----------
create table perception.calibration_segment (
  run_id uuid not null references perception.run (id) on delete cascade,
  seg_no int not null,
  t_start_ms bigint not null,
  t_end_ms bigint not null,
  h_matrix double precision[] not null check (cardinality(h_matrix) = 9),
  reproj_error_cm real,
  source text not null check (source in ('auto', 'manual')),
  quality jsonb not null default '{}',
  primary key (run_id, seg_no)
);

create table perception.run_period (
  run_id uuid not null references perception.run (id) on delete cascade,
  period_no int not null check (period_no > 0),
  kind text not null check (kind in ('half', 'set', 'extra')),
  t_start_ms bigint not null,
  t_end_ms bigint not null,
  side_a_attacks text not null check (side_a_attacks in ('+x', '-x')),
  primary key (run_id, period_no)
);

create table perception.track (
  run_id uuid not null references perception.run (id) on delete cascade,
  track_id int not null,
  role text not null check (role in ('player', 'goalkeeper', 'referee', 'other')),
  team_side text check (team_side in ('A', 'B')),
  position_role text,
  position_role_conf real check (position_role_conf between 0 and 1),
  t_first_ms bigint not null,
  t_last_ms bigint not null,
  n_frames int not null default 0,
  mean_conf real check (mean_conf between 0 and 1),
  flags jsonb not null default '{}',
  player_id uuid,
  primary key (run_id, track_id)
);

create table perception.phase (
  id bigint generated always as identity primary key,
  run_id uuid not null references perception.run (id) on delete cascade,
  t_start_ms bigint not null,
  t_end_ms bigint not null,
  kind text not null check (kind in (
    'our_possession', 'their_possession', 'transition_attack', 'transition_defense',
    'set_piece', 'dead_ball')),
  team_side text check (team_side in ('A', 'B'))
);
create index phase_run_idx on perception.phase (run_id, t_start_ms);

create table perception.event (
  id bigint generated always as identity primary key,
  run_id uuid not null references perception.run (id) on delete cascade,
  match_id uuid not null references core.match (id) on delete cascade,
  sport text not null,
  type_code text not null,
  period_no int,
  sequence_no int,
  t_ms bigint not null check (t_ms >= 0),
  t_end_ms bigint,
  frame_idx int,
  team_side text check (team_side in ('A', 'B')),
  x_cm int,
  y_cm int,
  x2_cm int,
  y2_cm int,
  outcome text check (outcome in ('success', 'fail')),
  confidence real not null check (confidence >= 0 and confidence <= 1),
  conf_components jsonb not null default '{}',
  source text not null default 'rule' check (source in ('rule', 'model')),
  attrs jsonb not null default '{}',
  foreign key (sport, type_code) references perception.sport_event_type (sport, code)
);
create index event_run_type_time_idx on perception.event (run_id, type_code, t_ms);
create index event_run_team_type_idx on perception.event (run_id, team_side, type_code);
create index event_match_idx on perception.event (match_id);

create table perception.event_participant (
  event_id bigint not null references perception.event (id) on delete cascade,
  role text not null,
  run_id uuid not null,
  track_id int not null,
  primary key (event_id, role),
  foreign key (run_id, track_id) references perception.track (run_id, track_id) on delete cascade
);
create index event_participant_track_idx on perception.event_participant (run_id, track_id);

create table perception.metric (
  id bigint generated always as identity primary key,
  run_id uuid not null references perception.run (id) on delete cascade,
  match_id uuid not null references core.match (id) on delete cascade,
  name text not null,
  scope text not null check (scope in ('match', 'team', 'player_track', 'period', 'zone')),
  team_side text check (team_side in ('A', 'B')),
  track_id int,
  period_no int,
  t_start_ms bigint,
  t_end_ms bigint,
  value double precision not null,
  unit text not null default '',
  n_samples int,
  ci_low double precision,
  ci_high double precision,
  artifact_key text,
  evidence_windows jsonb,
  stale boolean not null default false,
  computed_at timestamptz not null default now()
);
create unique index metric_key_uniq on perception.metric (
  run_id, name, scope,
  coalesce(team_side, ''), coalesce(track_id, -1), coalesce(period_no, -1),
  coalesce(t_start_ms, -1), coalesce(t_end_ms, -1));
create index metric_run_name_idx on perception.metric (run_id, name);

create table perception.metric_evidence (
  metric_id bigint not null references perception.metric (id) on delete cascade,
  event_id bigint not null references perception.event (id) on delete cascade,
  primary key (metric_id, event_id)
);

create table perception.clip (
  id bigint generated always as identity primary key,
  run_id uuid not null references perception.run (id) on delete cascade,
  match_id uuid not null references core.match (id) on delete cascade,
  kind text not null check (kind in ('event', 'review_moment')),
  t_start_ms bigint not null,
  t_end_ms bigint not null check (t_end_ms > t_start_ms),
  reason_code text not null,
  params jsonb not null default '{}',
  priority real not null default 0,
  event_id bigint references perception.event (id) on delete set null,
  file_key text,
  rendered_at timestamptz
);
create index clip_run_idx on perception.clip (run_id, kind, priority desc);

create table perception.clip_event (
  clip_id bigint not null references perception.clip (id) on delete cascade,
  event_id bigint not null references perception.event (id) on delete cascade,
  primary key (clip_id, event_id)
);

-- состояние команды с шагом 1 с: для вопросов агента про компактность, линию обороны и т. п.
create table perception.team_state (
  run_id uuid not null references perception.run (id) on delete cascade,
  team_side text not null check (team_side in ('A', 'B')),
  t_ms bigint not null,
  centroid_x_cm int,
  centroid_y_cm int,
  def_line_cm int,
  width_cm int,
  depth_cm int,
  hull_area_cm2 bigint,
  n_tracked smallint,
  possession_side text check (possession_side in ('A', 'B')),
  primary key (run_id, team_side, t_ms)
);
