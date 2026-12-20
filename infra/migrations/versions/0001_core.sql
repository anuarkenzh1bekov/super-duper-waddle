-- 0001_core: схемы и таблицы схемы core (человеческий ввод; пишет api).
-- Выполняется от роли af_owner (NOLOGIN, не суперпользователь). Принципы:
--   * один писатель на таблицу; чужие записи только через функции SECURITY DEFINER;
--   * внешние ключи идут только perception -> core (обратные ссылки без FK);
--   * в БД нет локализованных текстов: коды причин и параметры.

create schema core;
create schema perception;
create schema agent;
create schema eval;
create schema read;

-- будущие функции af_owner не исполняются всеми подряд
alter default privileges revoke execute on functions from public;

create table core.sport (
  code text primary key
);
insert into core.sport (code) values ('football'), ('volleyball');

create table core.match (
  id uuid primary key,
  sport text not null references core.sport (code),
  title text not null,
  played_at date,
  pitch_length_cm int not null default 10500 check (pitch_length_cm > 0),
  pitch_width_cm int not null default 6800 check (pitch_width_cm > 0),
  owner_id uuid,
  created_at timestamptz not null default now()
);
create index match_created_idx on core.match (created_at desc);

-- согласие: версия условий, кто, когда, область, законные представители
create table core.consent_record (
  id bigint generated always as identity primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  terms_version text not null,
  scope text[] not null
    check (cardinality(scope) > 0 and scope <@ array['filming', 'processing', 'training']),
  accepted_by text not null,
  guardian_consent boolean not null default false,
  note text,
  accepted_at timestamptz not null default now()
);
create index consent_match_idx on core.consent_record (match_id);

create table core.match_team (
  match_id uuid not null references core.match (id) on delete cascade,
  side text not null check (side in ('A', 'B')),
  name text not null,
  is_ours boolean not null default false,
  kit_color text,
  gk_kit_color text,
  primary key (match_id, side)
);
-- не более одной «нашей» команды в матче
create unique index match_team_ours_uniq on core.match_team (match_id) where is_ours;

create table core.video_asset (
  id uuid primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  seq_no int not null default 1 check (seq_no > 0),
  offset_ms bigint not null default 0 check (offset_ms >= 0),
  s3_key text not null,
  size_bytes bigint not null check (size_bytes > 0),
  etag text,
  sha256 text,
  duration_ms bigint,
  fps real,
  width int,
  height int,
  codec text,
  is_vfr boolean,
  status text not null default 'validating'
    check (status in ('uploaded', 'validating', 'ready', 'rejected')),
  reject_code text,
  warnings jsonb not null default '[]',
  uploaded_at timestamptz not null default now(),
  unique (match_id, seq_no)
);

create table core.upload_session (
  id uuid primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  s3_key text not null,
  s3_upload_id text not null,
  filename text not null,
  content_type text not null default 'application/octet-stream',
  size_bytes bigint not null check (size_bytes > 0),
  part_size_bytes int not null check (part_size_bytes > 0),
  status text not null default 'open' check (status in ('open', 'completed', 'aborted')),
  asset_id uuid,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null
);
create index upload_session_match_idx on core.upload_session (match_id);

-- ручная калибровка: то, что тренер кликнул на кадре
create table core.manual_calibration (
  id bigint generated always as identity primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  t_ms bigint not null check (t_ms >= 0),
  points jsonb not null,
  author text,
  created_at timestamptz not null default now()
);
create index manual_calibration_match_idx on core.manual_calibration (match_id, id desc);

-- периоды, заданные вручную (тайм, партия), и направление атаки команды A
create table core.match_period (
  match_id uuid not null references core.match (id) on delete cascade,
  period_no int not null check (period_no > 0),
  kind text not null check (kind in ('half', 'set', 'extra')),
  t_start_ms bigint not null,
  t_end_ms bigint not null check (t_end_ms > t_start_ms),
  side_a_attacks text not null check (side_a_attacks in ('+x', '-x')),
  source text not null default 'manual',
  primary key (match_id, period_no)
);

-- правки пользователя. Откат = reverted_at (ничего не удаляем: история и датасет дообучения).
-- run_id/target_id без FK: ссылаются на perception, а FK допустим только в сторону core.
create table core.correction (
  id bigint generated always as identity primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  run_id uuid not null,
  target_kind text not null check (target_kind in ('event', 'track', 'period')),
  target_id bigint,
  action text not null
    check (action in ('delete', 'edit', 'add', 'merge_tracks', 'split_track', 'relabel_team')),
  payload jsonb not null default '{}',
  before jsonb,
  anchor jsonb,
  origin_correction_id bigint,
  match_status text not null default 'applied' check (match_status in ('applied', 'unmatched')),
  author text,
  created_at timestamptz not null default now(),
  reverted_at timestamptz,
  check (action = 'add' or target_id is not null)
);
create index correction_active_idx on core.correction (match_id, run_id) where reverted_at is null;

create table core.share_link (
  id uuid primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  token_hash text not null unique,
  scope text not null default 'report' check (scope in ('report')),
  created_by text,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  revoked_at timestamptz
);
create index share_link_match_idx on core.share_link (match_id);

-- серверные сессии: в cookie лежит случайный идентификатор, в БД только его хеш
create table core.session (
  id_hash text primary key,
  kind text not null check (kind in ('admin', 'share')),
  match_id uuid references core.match (id) on delete cascade,
  share_link_id uuid references core.share_link (id) on delete cascade,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  check ((kind = 'admin' and match_id is null and share_link_id is null)
      or (kind = 'share' and match_id is not null and share_link_id is not null))
);
create index session_expires_idx on core.session (expires_at);

create table core.idempotency_key (
  principal text not null,
  key text not null,
  endpoint text not null,
  request_hash text not null,
  status_code int not null,
  response jsonb not null,
  created_at timestamptz not null default now(),
  primary key (principal, key, endpoint)
);

-- удаление файлов из S3 с повторами (матч в БД удаляется сразу, файлы чистит фоновая задача)
create table core.deletion_outbox (
  id bigint generated always as identity primary key,
  match_id uuid not null,
  s3_prefixes text[] not null,
  status text not null default 'pending' check (status in ('pending', 'done', 'failed')),
  attempts int not null default 0,
  last_error text,
  created_at timestamptz not null default now(),
  done_at timestamptz
);
create index deletion_outbox_pending_idx on core.deletion_outbox (status) where status = 'pending';

create table core.audit_log (
  id bigint generated always as identity primary key,
  at timestamptz not null default now(),
  actor text not null,
  action text not null,
  match_id uuid,
  details jsonb not null default '{}'
);
create index audit_log_at_idx on core.audit_log (at desc);
