-- Corrections move to the run that becomes active.
-- The pair of a corrected event is the nearest event of the same type and team within 1.5 s. One new event can pair
-- with one old event only; a tie or a lost claim is reported to the coach as "unmatched" instead of being guessed.
create or replace function perception.carry_corrections(p_match_id uuid, p_from uuid, p_to uuid) returns void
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

  -- 1. deletions and edits: they need their event in the new run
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
       and c.action <> 'add'
       and not exists (
         select 1 from core.correction t
          where t.match_id = p_match_id and t.run_id = p_to
            and coalesce(t.origin_correction_id, t.id) = coalesce(c.origin_correction_id, c.id))
  ),
  targets as (
    select distinct target_id, a_type, a_t, a_side from src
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
             when b.new_id is null then 'no_matching_event'
             when b.ties > 1 or b.claim > 1 then 'ambiguous'
           end as reason
      from src s left join best b on b.target_id = s.target_id
  )
  select p_match_id, p_to, 'event', case when d.reason is null then d.new_id else d.target_id end,
         d.action, d.payload, d.before,
         jsonb_build_object('type_code', d.a_type, 't_ms', d.a_t, 'team_side', d.a_side),
         d.root, case when d.reason is null then 'applied' else 'unmatched' end, d.reason, d.author
    from decided d
   order by d.id;

  -- 2. added events: one that the new run has found by itself is not added a second time. The new run is looked at as the
  -- coach sees it, with the corrections of step 1: an event that is deleted there does not replace the one that was added.
  insert into core.correction (match_id, run_id, target_kind, target_id, action, payload, before, anchor,
                               origin_correction_id, match_status, match_reason, author)
  with applied as (
    select c.id, c.target_id, c.action, case when jsonb_typeof(c.payload) = 'object' then c.payload else '{}'::jsonb end as payload
      from core.correction c
     where c.match_id = p_match_id and c.run_id = p_to and c.target_kind = 'event' and c.target_id is not null
       and c.reverted_at is null and c.match_status = 'applied'
  ),
  fields as (
    select a.target_id, jsonb_object_agg(f.key, f.value order by a.id) as payload
      from applied a cross join lateral jsonb_each(a.payload) f
     where a.action = 'edit' group by a.target_id
  ),
  found as (
    select coalesce(f.payload ->> 'type_code', n.type_code) as type_code,
           coalesce(f.payload ->> 'team_side', n.team_side) as team_side,
           coalesce(read.payload_int(f.payload, 't_ms'), n.t_ms) as t_ms
      from perception.event n
      left join fields f on f.target_id = n.id
     where n.run_id = p_to
       and not exists (select 1 from applied a where a.target_id = n.id and a.action = 'delete')
  ),
  src as (
    select c.id, c.payload, c.before, c.author, coalesce(c.origin_correction_id, c.id) as root,
           c.anchor ->> 'type_code' as a_type, read.payload_int(c.anchor, 't_ms') as a_t, c.anchor ->> 'team_side' as a_side
      from core.correction c
     where c.match_id = p_match_id and c.run_id = p_from and c.reverted_at is null and c.target_kind = 'event'
       and c.action = 'add'
       and not exists (
         select 1 from core.correction t
          where t.match_id = p_match_id and t.run_id = p_to
            and coalesce(t.origin_correction_id, t.id) = coalesce(c.origin_correction_id, c.id))
  ),
  decided as (
    select s.*, exists (select 1 from found n
                         where n.type_code = s.a_type and n.team_side is not distinct from s.a_side
                           and abs(n.t_ms - s.a_t) <= 1500) as known
      from src s
  )
  select p_match_id, p_to, 'event', null, 'add', d.payload, d.before,
         jsonb_build_object('type_code', d.a_type, 't_ms', d.a_t, 'team_side', d.a_side),
         d.root, case when d.known then 'unmatched' else 'applied' end, case when d.known then 'already_detected' end, d.author
    from decided d
   order by d.id;
end
$$;
