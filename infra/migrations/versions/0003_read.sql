-- 0003_read: контракт чтения. Все views фильтруют по read.allowed_matches() (настройка сессии
-- app.match_ids, задаётся локально для транзакции) и закрыты по умолчанию: пустая или
-- незаданная настройка = ни одного матча. Подстановочный знак '*' работает только для
-- доверенных ролей (read.is_wildcard()), агент его использовать не может.

create function read.allowed_matches() returns uuid[]
language sql stable
set search_path = pg_catalog, pg_temp
as $$
  select case
    when coalesce(current_setting('app.match_ids', true), '') in ('', '*') then '{}'::uuid[]
    else string_to_array(current_setting('app.match_ids', true), ',')::uuid[]
  end
$$;

create function read.is_wildcard() returns boolean
language sql stable
set search_path = pg_catalog, pg_temp
as $$
  select session_user in ('api_rw', 'eval_rw')
     and coalesce(current_setting('app.match_ids', true), '') = '*'
$$;

-- ---------- справочники (без привязки к матчу) ----------
create view read.sport_event_types as
  select sport, code, kind, participant_roles, attrs_schema from perception.sport_event_type;

create view read.metric_defs as
  select sport, name, unit, scopes, min_effect, description_code from perception.sport_metric_def;

create view read.sport_zones as
  select sport, code, polygon, relative_to_attack from perception.sport_zone;

-- ---------- контекст матча (без названий: свободные тексты в LLM не попадают) ----------
create view read.match_context with (security_barrier = true) as
select
  m.id as match_id,
  m.sport,
  m.played_at,
  m.pitch_length_cm,
  m.pitch_width_cm,
  (select jsonb_agg(jsonb_build_object('side', t.side, 'is_ours', t.is_ours,
                                       'kit_color', t.kit_color) order by t.side)
     from core.match_team t where t.match_id = m.id) as teams,
  ar.run_id as active_run_id
from core.match m
left join perception.active_run ar on ar.match_id = m.id
where read.is_wildcard() or m.id = any (read.allowed_matches());

-- статус матча вычисляется из видео и прогонов: пайплайн в core ничего не пишет
create view read.match_status with (security_barrier = true) as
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
    when lr.status in ('pending', 'running') then 'processing'
    when lr.status = 'waiting_for_input' then 'needs_input'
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

-- периоды: ручные важнее автоматических
create view read.periods_effective with (security_barrier = true) as
select
  m.id as match_id,
  p.period_no, p.kind, p.t_start_ms, p.t_end_ms, p.side_a_attacks, p.source
from core.match m
join lateral (
  select distinct on (u.period_no) u.period_no, u.kind, u.t_start_ms, u.t_end_ms,
         u.side_a_attacks, u.source
  from (
    select mp.period_no, mp.kind, mp.t_start_ms, mp.t_end_ms, mp.side_a_attacks,
           'manual'::text as source, 0 as pri
      from core.match_period mp where mp.match_id = m.id
    union all
    select rp.period_no, rp.kind, rp.t_start_ms, rp.t_end_ms, rp.side_a_attacks,
           'auto'::text, 1
      from perception.run_period rp
      join perception.active_run ar on ar.run_id = rp.run_id
     where ar.match_id = m.id
  ) u
  order by u.period_no, u.pri
) p on true
where read.is_wildcard() or m.id = any (read.allowed_matches());

-- ---------- события активного прогона с наложенными правками ----------
create view read.events_effective with (security_barrier = true) as
with ar as (
  select match_id, run_id from perception.active_run
),
last_corr as (
  -- последняя непогашенная правка на каждое событие
  select distinct on (c.target_id) c.target_id, c.action, c.payload
  from core.correction c
  join ar on ar.match_id = c.match_id and ar.run_id = c.run_id
  where c.target_kind = 'event' and c.target_id is not null
    and c.reverted_at is null and c.match_status = 'applied'
  order by c.target_id, c.id desc
),
base as (
  select
    'e:' || e.id::text as event_ref,
    e.id as event_id,
    e.match_id,
    e.run_id,
    e.sport,
    coalesce(lc.payload ->> 'type_code', e.type_code) as type_code,
    e.period_no,
    e.sequence_no,
    coalesce((lc.payload ->> 't_ms')::bigint, e.t_ms) as t_ms,
    e.t_end_ms,
    coalesce(lc.payload ->> 'team_side', e.team_side) as team_side,
    coalesce((lc.payload ->> 'x_cm')::int, e.x_cm) as x_cm,
    coalesce((lc.payload ->> 'y_cm')::int, e.y_cm) as y_cm,
    e.x2_cm,
    e.y2_cm,
    coalesce(lc.payload ->> 'outcome', e.outcome) as outcome,
    case when lc.action = 'edit' then 1.0::real else e.confidence end as confidence,
    e.conf_components,
    case when lc.action = 'edit' then 'manual' else e.source end as source,
    e.attrs,
    coalesce(lc.action = 'edit', false) as is_corrected
  from perception.event e
  join ar on ar.run_id = e.run_id
  left join last_corr lc on lc.target_id = e.id
  where lc.action is distinct from 'delete'
),
added as (
  -- события, добавленные тренером вручную
  select
    'c:' || c.id::text as event_ref,
    null::bigint as event_id,
    c.match_id,
    c.run_id,
    m.sport,
    c.payload ->> 'type_code' as type_code,
    (c.payload ->> 'period_no')::int as period_no,
    null::int as sequence_no,
    (c.payload ->> 't_ms')::bigint as t_ms,
    (c.payload ->> 't_end_ms')::bigint as t_end_ms,
    c.payload ->> 'team_side' as team_side,
    (c.payload ->> 'x_cm')::int as x_cm,
    (c.payload ->> 'y_cm')::int as y_cm,
    (c.payload ->> 'x2_cm')::int as x2_cm,
    (c.payload ->> 'y2_cm')::int as y2_cm,
    c.payload ->> 'outcome' as outcome,
    1.0::real as confidence,
    '{}'::jsonb as conf_components,
    'manual'::text as source,
    coalesce(c.payload -> 'attrs', '{}'::jsonb) as attrs,
    true as is_corrected
  from core.correction c
  join ar on ar.match_id = c.match_id and ar.run_id = c.run_id
  join core.match m on m.id = c.match_id
  where c.target_kind = 'event' and c.action = 'add'
    and c.reverted_at is null and c.match_status = 'applied'
),
u as (
  select * from base
  union all
  select * from added
)
select
  u.*,
  -- координаты, приведённые к направлению атаки команды (всегда «атакует вправо»)
  case
    when u.x_cm is null or u.team_side is null then u.x_cm
    when (u.team_side = 'A') = (coalesce(pe.side_a_attacks, '+x') = '+x') then u.x_cm
    else m.pitch_length_cm - u.x_cm
  end as x_att_cm,
  case
    when u.y_cm is null or u.team_side is null then u.y_cm
    when (u.team_side = 'A') = (coalesce(pe.side_a_attacks, '+x') = '+x') then u.y_cm
    else m.pitch_width_cm - u.y_cm
  end as y_att_cm
from u
join core.match m on m.id = u.match_id
left join read.periods_effective pe on pe.match_id = u.match_id and pe.period_no = u.period_no
where read.is_wildcard() or u.match_id = any (read.allowed_matches());

create view read.event_participants_effective with (security_barrier = true) as
select ee.event_ref, ee.event_id, ee.match_id, ee.run_id, ep.role, ep.track_id
from perception.event_participant ep
join read.events_effective ee on ee.event_id = ep.event_id;

create view read.tracks_effective with (security_barrier = true) as
select
  ar.match_id, t.run_id, t.track_id, t.role, t.team_side, t.position_role,
  t.position_role_conf, t.t_first_ms, t.t_last_ms, t.n_frames, t.mean_conf, t.flags
from perception.track t
join perception.active_run ar on ar.run_id = t.run_id
where read.is_wildcard() or ar.match_id = any (read.allowed_matches());

create view read.phases with (security_barrier = true) as
select ar.match_id, p.run_id, p.t_start_ms, p.t_end_ms, p.kind, p.team_side
from perception.phase p
join perception.active_run ar on ar.run_id = p.run_id
where read.is_wildcard() or ar.match_id = any (read.allowed_matches());

create view read.metrics_effective with (security_barrier = true) as
select
  m.id as metric_id, m.match_id, m.run_id, m.name, m.scope, m.team_side, m.track_id,
  m.period_no, m.t_start_ms, m.t_end_ms, m.value, m.unit, m.n_samples, m.ci_low, m.ci_high,
  m.evidence_windows, m.computed_at
from perception.metric m
join perception.active_run ar on ar.run_id = m.run_id
where not m.stale
  and (read.is_wildcard() or m.match_id = any (read.allowed_matches()));

create view read.clips with (security_barrier = true) as
select
  c.id as clip_id, c.match_id, c.run_id, c.kind, c.t_start_ms, c.t_end_ms, c.reason_code,
  c.params, c.priority, c.event_id, c.file_key
from perception.clip c
join perception.active_run ar on ar.run_id = c.run_id
where read.is_wildcard() or c.match_id = any (read.allowed_matches());

create view read.team_state with (security_barrier = true) as
select
  ar.match_id, ts.run_id, ts.team_side, ts.t_ms, ts.centroid_x_cm, ts.centroid_y_cm,
  ts.def_line_cm, ts.width_cm, ts.depth_cm, ts.hull_area_cm2, ts.n_tracked, ts.possession_side
from perception.team_state ts
join perception.active_run ar on ar.run_id = ts.run_id
where read.is_wildcard() or ar.match_id = any (read.allowed_matches());

-- качество распознавания по типам событий: для оговорок о точности в ответах агента
create view read.confidence_summary with (security_barrier = true) as
select
  match_id,
  type_code,
  count(*)::int as n,
  (count(*) filter (where confidence < 0.5))::int as n_low_conf,
  (avg(confidence))::real as mean_conf
from read.events_effective
group by match_id, type_code;
