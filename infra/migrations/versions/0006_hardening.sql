-- 0006_hardening: corrections are merged, checked on reading and carried between runs; metrics follow them;
-- races on run creation are closed; retries and timeouts get their own columns; expired rows are cleaned.
--
-- Lock order for every transaction that touches a run: core.match, then perception.run, then perception.stage_run.
-- Every writer of perception.run_event holds the run row, so the event ids of one run are committed in order and
-- a reader that remembers the last id it saw cannot miss an event committed later.
--
-- New SQLSTATE: AF006 no recorded consent for processing.

alter table core.consent_record add column has_minors boolean not null default false;
alter table core.upload_session add column completing_at timestamptz;
alter table core.video_asset add column validation_attempts int not null default 0;
alter table core.correction add column match_reason text
  check (match_reason in ('no_matching_event', 'ambiguous', 'already_detected'));
alter table core.deletion_outbox add column recheck_at timestamptz;

alter table perception.stage_run
  add column retry_at timestamptz,             -- not scheduled before this moment (pause after a failure)
  add column attempt_started_at timestamptz,   -- start of the current attempt (started_at is the first one)
  add column requeues int not null default 0,  -- how many times the queue message was considered lost
  add column warnings jsonb not null default '[]';  -- replayed when the stage is reused from the cache

alter table agent.hypothesis add column warnings jsonb not null default '[]';

-- ---------- metrics follow corrections ----------
create table perception.metrics_refresh (
  run_id uuid primary key references perception.run (id) on delete cascade,
  match_id uuid not null references core.match (id) on delete cascade,
  version bigint not null default 1,       -- grows with every change of a correction
  done_version bigint not null default 0,  -- the version the stored metrics were computed for
  done_at timestamptz
);

create function core.correction_changed() returns trigger
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  insert into perception.metrics_refresh as m (run_id, match_id)
  select r.id, r.match_id from perception.run r where r.id = new.run_id
  on conflict (run_id) do update set version = m.version + 1;
  return null;
end
$$;
create trigger correction_changed after insert or update on core.correction
  for each row execute function core.correction_changed();

-- ---------- events with corrections applied ----------
-- A whole number from a payload; anything else (text, 1e30, a missing key) is null and the caller falls back.
create function read.payload_int(p jsonb, k text) returns bigint
language sql immutable
as $$
  select case when pg_catalog.jsonb_typeof(p -> k) = 'number' and pg_catalog.abs((p ->> k)::numeric) < 2147483647
              then pg_catalog.round((p ->> k)::numeric)::bigint end
$$;

create or replace view read.events_effective with (security_barrier = true) as
with ar as (
  select match_id, run_id from perception.active_run
  where read.is_wildcard() or match_id = any (read.allowed_matches())
),
pe as materialized (
  select match_id, period_no, t_start_ms, t_end_ms, side_a_attacks from read.periods_effective
),
corr as materialized (
  select c.id, c.match_id, c.run_id, c.target_id, c.action,
         case when jsonb_typeof(c.payload) = 'object' then c.payload else '{}'::jsonb end as payload
  from core.correction c
  join ar on ar.match_id = c.match_id and ar.run_id = c.run_id
  where c.target_kind = 'event' and c.reverted_at is null and c.match_status = 'applied'
),
marks as (
  select target_id, bool_or(action = 'delete') as deleted, bool_or(action = 'edit') as edited
  from corr where target_id is not null group by target_id
),
fields as (
  -- all edits of an event together: a later edit overrides only the fields it names
  select c.target_id, jsonb_object_agg(f.key, f.value order by c.id) as payload
  from corr c cross join lateral jsonb_each(c.payload) f
  where c.action = 'edit' and c.target_id is not null
  group by c.target_id
),
base as (
  select
    'e:' || e.id::text as event_ref,
    e.id as event_id,
    e.match_id,
    e.run_id,
    e.sport,
    coalesce(st.code, e.type_code) as type_code,
    e.period_no,
    e.sequence_no,
    coalesce(case when read.payload_int(f.payload, 't_ms') >= 0 then read.payload_int(f.payload, 't_ms') end,
             e.t_ms) as t_ms,
    e.t_end_ms,
    coalesce(case when f.payload ->> 'team_side' in ('A', 'B') then f.payload ->> 'team_side' end,
             e.team_side) as team_side,
    coalesce(read.payload_int(f.payload, 'x_cm')::int, e.x_cm) as x_cm,
    coalesce(read.payload_int(f.payload, 'y_cm')::int, e.y_cm) as y_cm,
    e.x2_cm,
    e.y2_cm,
    coalesce(case when f.payload ->> 'outcome' in ('success', 'fail') then f.payload ->> 'outcome' end,
             e.outcome) as outcome,
    case when coalesce(k.edited, false) then 1.0::real else e.confidence end as confidence,
    e.conf_components,
    case when coalesce(k.edited, false) then 'manual' else e.source end as source,
    e.attrs,
    coalesce(k.edited, false) as is_corrected,
    read.payload_int(f.payload, 't_ms') is not null as moved
  from perception.event e
  join ar on ar.run_id = e.run_id
  left join marks k on k.target_id = e.id
  left join fields f on f.target_id = e.id
  left join perception.sport_event_type st on st.sport = e.sport and st.code = f.payload ->> 'type_code'
  where not coalesce(k.deleted, false)
),
added as (
  -- events added by the coach by hand
  select
    'c:' || c.id::text as event_ref,
    null::bigint as event_id,
    c.match_id,
    c.run_id,
    m.sport,
    st.code as type_code,
    read.payload_int(c.payload, 'period_no')::int as period_no,
    null::int as sequence_no,
    read.payload_int(c.payload, 't_ms') as t_ms,
    read.payload_int(c.payload, 't_end_ms') as t_end_ms,
    case when c.payload ->> 'team_side' in ('A', 'B') then c.payload ->> 'team_side' end as team_side,
    read.payload_int(c.payload, 'x_cm')::int as x_cm,
    read.payload_int(c.payload, 'y_cm')::int as y_cm,
    read.payload_int(c.payload, 'x2_cm')::int as x2_cm,
    read.payload_int(c.payload, 'y2_cm')::int as y2_cm,
    case when c.payload ->> 'outcome' in ('success', 'fail') then c.payload ->> 'outcome' end as outcome,
    1.0::real as confidence,
    '{}'::jsonb as conf_components,
    'manual'::text as source,
    case when jsonb_typeof(c.payload -> 'attrs') = 'object' then c.payload -> 'attrs' else '{}'::jsonb end as attrs,
    true as is_corrected,
    false as moved
  from corr c
  join core.match m on m.id = c.match_id
  join perception.sport_event_type st on st.sport = m.sport and st.code = c.payload ->> 'type_code'
  where c.action = 'add' and read.payload_int(c.payload, 't_ms') >= 0
),
u as (
  select * from base
  union all
  select * from added
),
p as (
  -- an event moved in time or added without a period belongs to the period its time falls into
  select u.*, case when u.moved then coalesce(tp.period_no, u.period_no)
                   else coalesce(u.period_no, tp.period_no) end as period_eff
  from u
  left join lateral (
    select pe.period_no from pe
    where (u.moved or u.period_no is null)
      and pe.match_id = u.match_id and u.t_ms >= pe.t_start_ms and u.t_ms < pe.t_end_ms
    order by pe.period_no limit 1
  ) tp on true
)
select
  p.event_ref, p.event_id, p.match_id, p.run_id, p.sport, p.type_code, p.period_eff as period_no, p.sequence_no,
  p.t_ms, p.t_end_ms, p.team_side, p.x_cm, p.y_cm, p.x2_cm, p.y2_cm, p.outcome, p.confidence, p.conf_components,
  p.source, p.attrs, p.is_corrected,
  -- coordinates converted to the attack direction of the team (always normalized to attacking right)
  case
    when p.x_cm is null or p.team_side is null then p.x_cm
    when (p.team_side = 'A') = (coalesce(pe.side_a_attacks, '+x') = '+x') then p.x_cm
    else m.pitch_length_cm - p.x_cm
  end as x_att_cm,
  case
    when p.y_cm is null or p.team_side is null then p.y_cm
    when (p.team_side = 'A') = (coalesce(pe.side_a_attacks, '+x') = '+x') then p.y_cm
    else m.pitch_width_cm - p.y_cm
  end as y_att_cm
from p
join core.match m on m.id = p.match_id
left join pe on pe.match_id = p.match_id and pe.period_no = p.period_eff;

-- A run whose stage waits for the coach shows it at once, even while other branches are still working.
create or replace view read.match_status with (security_barrier = true) as
select
  m.id as match_id,
  ar.run_id as active_run_id,
  lr.id as latest_run_id,
  lr.status as latest_run_status,
  case
    when not exists (select 1 from core.video_asset v where v.match_id = m.id) then 'draft'
    when exists (select 1 from core.video_asset v
                 where v.match_id = m.id and v.status in ('uploaded', 'validating'))
      then 'validating'
    when not exists (select 1 from core.video_asset v
                     where v.match_id = m.id and v.status = 'ready') then 'rejected'
    when ar.run_id is not null then 'ready'
    when lr.status = 'waiting_for_input'
      or (lr.status = 'running' and exists (select 1 from perception.stage_run s
                                            where s.run_id = lr.id and s.status = 'waiting_for_input'))
      then 'needs_input'
    when lr.status in ('pending', 'running') then 'processing'
    when lr.status = 'failed' then 'failed'
    else 'ready_to_process'
  end as status
from core.match m
left join perception.active_run ar on ar.match_id = m.id
left join lateral (
  select r.id, r.status from perception.run r
  where r.match_id = m.id order by r.created_at desc limit 1
) lr on true
where read.is_wildcard() or m.id = any (read.allowed_matches());

-- ---------- perception.create_run: serialized per match, needs consent ----------
create or replace function perception.create_run(
  p_run_id uuid,
  p_match_id uuid,
  p_purpose text,
  p_label text,
  p_config jsonb,
  p_config_hash text,
  p_stages text[],
  p_queues text[],
  p_parent uuid default null,
  p_plugin_version text default null,
  p_pipeline_version text default null,
  p_max_active int default 3
) returns uuid
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_assets uuid[];
  v_active int;
begin
  -- the row lock makes "count the active runs, then insert" safe for parallel requests
  perform 1 from core.match where id = p_match_id for no key update;
  if not found then
    raise exception 'match not found' using errcode = 'AF001';
  end if;
  if cardinality(p_stages) is distinct from cardinality(p_queues) or cardinality(p_stages) = 0 then
    raise exception 'stages and queues must be non-empty arrays of equal length'
      using errcode = 'AF005';
  end if;
  if not exists (select 1 from core.consent_record where match_id = p_match_id and 'processing' = any (scope)) then
    raise exception 'no recorded consent for processing' using errcode = 'AF006';
  end if;

  select coalesce(array_agg(id order by seq_no), '{}'::uuid[]) into v_assets
    from core.video_asset where match_id = p_match_id and status = 'ready';
  if cardinality(v_assets) = 0 then
    raise exception 'match has no ready video' using errcode = 'AF002';
  end if;

  select count(*) into v_active from perception.run
   where match_id = p_match_id and status in ('pending', 'running', 'waiting_for_input');
  if v_active >= p_max_active then
    raise exception 'too many active runs' using errcode = 'AF003';
  end if;

  insert into perception.run (id, match_id, video_asset_ids, purpose, label, config,
                              config_hash, parent_run_id, plugin_version, pipeline_version)
  values (p_run_id, p_match_id, v_assets, p_purpose, p_label, p_config,
          p_config_hash, p_parent, p_plugin_version, p_pipeline_version);

  insert into perception.stage_run (run_id, stage, queue)
  select p_run_id, s, q from unnest(p_stages, p_queues) as t (s, q);

  insert into perception.run_event (run_id, kind, payload)
  values (p_run_id, 'run.created', jsonb_build_object('purpose', p_purpose));

  return p_run_id;
end
$$;

-- ---------- corrections move to the run that becomes active ----------
-- The pair of a corrected event is the nearest event of the same type and team within 1.5 s. One new event can pair
-- with one old event only; a tie or a lost claim is reported to the coach as "unmatched" instead of being guessed.
create function perception.carry_corrections(p_match_id uuid, p_from uuid, p_to uuid) returns void
language plpgsql
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_from is null or p_from = p_to then
    return;
  end if;

  update core.correction t set reverted_at = now()
    from core.correction s
   where t.match_id = p_match_id and t.run_id = p_to and t.reverted_at is null
     and s.match_id = p_match_id and s.run_id = p_from and s.reverted_at is not null
     and coalesce(t.origin_correction_id, t.id) = coalesce(s.origin_correction_id, s.id);

  insert into core.correction (match_id, run_id, target_kind, target_id, action, payload, before, anchor,
                               origin_correction_id, match_status, match_reason, author)
  with src as (
    select c.id, c.target_id, c.action, c.payload, c.before, c.author,
           coalesce(c.origin_correction_id, c.id) as root,
           coalesce(e.type_code, c.anchor ->> 'type_code') as a_type,
           coalesce(e.t_ms, read.payload_int(c.anchor, 't_ms')) as a_t,
           case when e.id is not null then e.team_side else c.anchor ->> 'team_side' end as a_side
      from core.correction c
      left join perception.event e on e.id = c.target_id
     where c.match_id = p_match_id and c.run_id = p_from and c.reverted_at is null and c.target_kind = 'event'
       and not exists (
         select 1 from core.correction t
          where t.match_id = p_match_id and t.run_id = p_to
            and coalesce(t.origin_correction_id, t.id) = coalesce(c.origin_correction_id, c.id))
  ),
  targets as (
    select distinct target_id, a_type, a_t, a_side from src where action <> 'add'
  ),
  cand as (
    select t.target_id, n.id as new_id, abs(n.t_ms - t.a_t) as dt,
           row_number() over (partition by t.target_id order by abs(n.t_ms - t.a_t), n.id) as rn,
           count(*) over (partition by t.target_id, abs(n.t_ms - t.a_t)) as ties
      from targets t
      join perception.event n on n.run_id = p_to and n.type_code = t.a_type
                             and n.team_side is not distinct from t.a_side and abs(n.t_ms - t.a_t) <= 1500
  ),
  best as (
    select target_id, new_id, ties, row_number() over (partition by new_id order by dt, target_id) as claim
      from cand where rn = 1
  ),
  decided as (
    select s.*, b.new_id,
           case
             when s.action = 'add' and exists (
               select 1 from perception.event n
                where n.run_id = p_to and n.type_code = s.a_type and n.team_side is not distinct from s.a_side
                  and abs(n.t_ms - s.a_t) <= 1500) then 'already_detected'
             when s.action = 'add' then null
             when b.new_id is null then 'no_matching_event'
             when b.ties > 1 or b.claim > 1 then 'ambiguous'
           end as reason
      from src s left join best b on b.target_id = s.target_id
  )
  select p_match_id, p_to, 'event',
         case when d.action = 'add' then null when d.reason is null then d.new_id else d.target_id end,
         d.action, d.payload, d.before,
         jsonb_build_object('type_code', d.a_type, 't_ms', d.a_t, 'team_side', d.a_side),
         d.root, case when d.reason is null then 'applied' else 'unmatched' end, d.reason, d.author
    from decided d
   order by d.id;
end
$$;

create or replace function perception.activate_run(p_match_id uuid, p_run_id uuid, p_mode text default 'manual')
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_old uuid;
begin
  if p_mode not in ('auto', 'manual') then
    raise exception 'bad mode' using errcode = 'AF005';
  end if;
  perform 1 from core.match where id = p_match_id for no key update;
  perform 1 from perception.run
    where id = p_run_id and match_id = p_match_id and status = 'succeeded' for no key update;
  if not found then
    raise exception 'run cannot be activated' using errcode = 'AF004';
  end if;
  select run_id into v_old from perception.active_run where match_id = p_match_id;
  -- automatic activation only for the first successful run of a match
  if p_mode = 'auto' and v_old is not null then
    return false;
  end if;

  perform perception.carry_corrections(p_match_id, v_old, p_run_id);

  insert into perception.active_run (match_id, run_id, mode, activated_at)
  values (p_match_id, p_run_id, p_mode, now())
  on conflict (match_id) do update
    set run_id = excluded.run_id, mode = excluded.mode, activated_at = excluded.activated_at;

  insert into perception.run_event (run_id, kind, payload)
  values (p_run_id, 'run.activated', jsonb_build_object('mode', p_mode));
  return true;
end
$$;

create or replace function perception.provide_input(p_run_id uuid, p_stage text)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_rows int;
begin
  perform 1 from perception.run where id = p_run_id for no key update;
  update perception.stage_run
     set status = 'pending', gate = 'ok', needs_input = null
   where run_id = p_run_id and stage = p_stage and status = 'waiting_for_input';
  get diagnostics v_rows = row_count;
  if v_rows = 0 then
    return false;
  end if;
  update perception.run set status = 'running'
   where id = p_run_id and status = 'waiting_for_input';
  insert into perception.run_event (run_id, kind, stage, payload)
  values (p_run_id, 'run.input_received', p_stage, '{}'::jsonb);
  return true;
end
$$;

-- Deletion takes the match row BEFORE it lists the runs: a run created at the same moment is either in the list
-- or is refused because the match is gone.
create or replace function core.delete_match(p_match_id uuid, p_actor text default null)
returns int
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_prefixes text[];
begin
  perform 1 from core.match where id = p_match_id for update;
  if not found then
    raise exception 'match not found' using errcode = 'AF001';
  end if;

  select array['matches/' || p_match_id::text || '/']
         || coalesce(array_agg('runs/' || r.id::text || '/'), '{}'::text[])
    into v_prefixes
    from perception.run r
   where r.match_id = p_match_id;

  insert into core.deletion_outbox (match_id, s3_prefixes) values (p_match_id, v_prefixes);
  insert into core.audit_log (actor, action, match_id, details)
  values (coalesce(p_actor, 'unknown'), 'match.delete', p_match_id,
          jsonb_build_object('prefixes', v_prefixes));

  delete from core.match where id = p_match_id;
  return cardinality(v_prefixes);
end
$$;

-- ---------- housekeeping ----------
create function core.note_validation_attempt(p_asset_id uuid) returns int
language sql
security definer
set search_path = pg_catalog, pg_temp
as $$
  update core.video_asset set validation_attempts = validation_attempts + 1
   where id = p_asset_id and status = 'validating' returning validation_attempts
$$;

create function core.cleanup_expired() returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_sessions int; v_keys int; v_uploads int; v_audit int; v_events int;
begin
  delete from core.session where expires_at < now() - interval '1 day';
  get diagnostics v_sessions = row_count;
  delete from core.idempotency_key where created_at < now() - interval '7 days';
  get diagnostics v_keys = row_count;
  -- the parts themselves are removed by the lifecycle rule of the bucket
  update core.upload_session set status = 'aborted'
   where status = 'open' and expires_at < now()
     and (completing_at is null or completing_at < now() - interval '15 minutes');
  get diagnostics v_uploads = row_count;
  delete from core.audit_log where at < now() - interval '90 days';
  get diagnostics v_audit = row_count;
  -- the history of a run keeps its run.* events; per-stage events are needed only while people watch it
  delete from perception.run_event e using perception.run r
   where r.id = e.run_id and r.finished_at < now() - interval '30 days' and e.kind like 'stage.%';
  get diagnostics v_events = row_count;
  return jsonb_build_object('sessions', v_sessions, 'idempotency_keys', v_keys, 'upload_sessions', v_uploads,
                            'audit_log', v_audit, 'run_events', v_events);
end
$$;

-- ---------- privileges ----------
revoke all on function core.correction_changed(), core.note_validation_attempt(uuid), core.cleanup_expired(),
  perception.carry_corrections(uuid, uuid, uuid), read.payload_int(jsonb, text) from public;
grant execute on function read.payload_int(jsonb, text) to api_rw, agent_ro, eval_rw, pipeline_rw;
grant execute on function core.note_validation_attempt(uuid), core.cleanup_expired() to pipeline_rw;

-- the pipeline recomputes metrics from corrected events; its scope is set per match, the wildcard is not for it
grant usage on schema read to pipeline_rw;
grant execute on function read.allowed_matches(), read.is_wildcard() to pipeline_rw;
grant select on read.events_effective, read.periods_effective to pipeline_rw;
grant select, insert, update, delete on perception.metrics_refresh to pipeline_rw;
grant select on perception.metrics_refresh to api_rw, eval_rw;

-- the agent stores questions and answers but has no reason to read them back
revoke select on agent.hypothesis from agent_ro;
grant select (id, match_id, status, created_at) on agent.hypothesis to agent_ro;
