-- 0010_manual_periods: periods set by the coach replace the detected ones as a whole. Before, a manual row replaced only
-- the detected period with the same number, so the two lists could overlap, and events kept the period they were detected
-- in whatever the coach had set.

create or replace view read.periods_effective with (security_barrier = true) as
select
  m.id as match_id,
  p.period_no, p.kind, p.t_start_ms, p.t_end_ms, p.side_a_attacks, p.source
from core.match m
join lateral (
  select mp.period_no, mp.kind, mp.t_start_ms, mp.t_end_ms, mp.side_a_attacks, 'manual'::text as source
    from core.match_period mp where mp.match_id = m.id
  union all
  select rp.period_no, rp.kind, rp.t_start_ms, rp.t_end_ms, rp.side_a_attacks, 'auto'::text
    from perception.run_period rp
    join perception.active_run ar on ar.run_id = rp.run_id
   where ar.match_id = m.id
     and not exists (select 1 from core.match_period mp where mp.match_id = m.id)
) p on true
where read.is_wildcard() or m.id = any (read.allowed_matches());

-- the view of 0006 with one change, in the part "p"
create or replace view read.events_effective with (security_barrier = true) as
with ar as (
  select match_id, run_id from perception.active_run
  where read.is_wildcard() or match_id = any (read.allowed_matches())
),
pe as materialized (
  select match_id, period_no, t_start_ms, t_end_ms, side_a_attacks, source from read.periods_effective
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
  -- an event moved in time or added without a period belongs to the period its time falls into; when the coach has set
  -- the periods, that is true for every event, and an event outside of them has no period
  select u.*, case when h.by_hand then tp.period_no
                   when u.moved then coalesce(tp.period_no, u.period_no)
                   else coalesce(u.period_no, tp.period_no) end as period_eff
  from u
  left join (select distinct pe.match_id, true as by_hand from pe where pe.source = 'manual') h
    on h.match_id = u.match_id
  left join lateral (
    select pe.period_no from pe
    where (h.by_hand or u.moved or u.period_no is null)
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

-- who took a correction back (the audit log keeps this for 90 days only)
alter table core.correction add column reverted_by text;
