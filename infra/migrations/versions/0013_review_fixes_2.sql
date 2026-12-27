-- 0013_review_fixes_2: outages are counted apart from failures, one lock order everywhere, narrower rights of the roles,
-- columns that nothing ever wrote are gone.

-- ---------- outages ----------
alter table perception.stage_run
  add column outages int not null default 0,       -- attempts in a row that ended because the database or the storage was away
  add column first_outage_at timestamptz;          -- when the first of them ended

-- ---------- lock order: core.match, perception.run, perception.stage_run ----------
-- Rows of a result refer to the match, so writing them locks the match row. If the run is locked before that, a deletion, which
-- goes from the match to its runs, meets the writer half way. A role may lock only rows it can update, and the pipeline
-- can update nothing in core, hence the function.
create function core.lock_match(p_match_id uuid, p_change boolean default false) returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_change then  -- something of the match will change: which run is shown
    perform 1 from core.match where id = p_match_id for no key update;
  else              -- it only must not be deleted meanwhile; does not wait for anybody but a deletion
    perform 1 from core.match where id = p_match_id for key share;
  end if;
  return found;
end
$$;
revoke all on function core.lock_match(uuid, boolean) from public;
grant execute on function core.lock_match(uuid, boolean) to pipeline_rw;

-- ---------- queue of files to delete ----------
-- The pipeline works the queue off. Which files belong to a deleted match is said by core.delete_match alone: whoever could
-- change the prefixes could have any file removed.
revoke update on core.deletion_outbox from pipeline_rw;
grant update (status, attempts, last_error, done_at, recheck_at, lease_id, leased_until) on core.deletion_outbox to pipeline_rw;

-- ---------- questions and answers ----------
-- The agent writes only about the match in its scope (app.match_ids, the same setting that opens the read views), and an
-- answer that was given stays as it is. The api reads all of them; it checks the access itself.
alter table agent.hypothesis enable row level security;
create policy api_reads on agent.hypothesis for select to api_rw using (true);
create policy agent_sees_its_match on agent.hypothesis for select to agent_ro
  using (match_id = any (read.allowed_matches()));
create policy agent_asks_about_its_match on agent.hypothesis for insert to agent_ro
  with check (match_id = any (read.allowed_matches()) and status = 'running');
create policy agent_answers_once on agent.hypothesis for update to agent_ro
  using (match_id = any (read.allowed_matches()) and status = 'running')
  with check (match_id = any (read.allowed_matches()));
revoke insert, update on agent.hypothesis from agent_ro;
grant insert (id, match_id, question, run_id) on agent.hypothesis to agent_ro;
grant update (status, kind, verdict, reason, answer_text, text_source, answer_status, assumptions, warnings, results, error,
              llm_calls, finished_at) on agent.hypothesis to agent_ro;

-- Questions that nobody works on any more belong to all matches, so the scope does not fit here.
create function agent.close_stale(p_older_than_s double precision) returns int
language sql
security definer
set search_path = pg_catalog, pg_temp
as $$
  with closed as (
    update agent.hypothesis
       set status = 'failed', answer_status = 'error', finished_at = now(), error = '{"code": "agent_restarted"}'
     where status = 'running' and created_at <= now() - make_interval(secs => p_older_than_s)
    returning 1)
  select count(*)::int from closed
$$;
revoke all on function agent.close_stale(double precision) from public;
grant execute on function agent.close_stale(double precision) to agent_ro;

-- ---------- never written, never read ----------
-- core.match.owner_id and perception.track.player_id stay: they are for accounts and players, which are planned.
drop view read.event_participants_effective;
alter table perception.run drop column gpu_seconds, drop column cpu_seconds;

drop view read.metrics_effective;
alter table perception.metric drop column artifact_key, drop column evidence_windows;
create view read.metrics_effective with (security_barrier = true) as
select
  m.id as metric_id, m.match_id, m.run_id, m.name, m.scope, m.team_side, m.track_id,
  m.period_no, m.t_start_ms, m.t_end_ms, m.value, m.unit, m.n_samples, m.ci_low, m.ci_high, m.computed_at
from perception.metric m
join perception.active_run ar on ar.run_id = m.run_id
where not m.stale
  and (read.is_wildcard() or m.match_id = any (read.allowed_matches()));

drop view read.clips;
alter table perception.clip drop column file_key, drop column rendered_at;
create view read.clips with (security_barrier = true) as  -- the view of 0008 without file_key
select
  c.id as clip_id, c.match_id, c.run_id, c.kind, w.t_start_ms, w.t_end_ms,
  case when c.kind = 'event' and ee.type_code <> e.type_code then 'event_' || ee.type_code
       else c.reason_code end as reason_code,
  c.params, c.priority, c.event_id
from perception.clip c
join perception.active_run ar on ar.run_id = c.run_id
left join perception.event e on e.id = c.event_id
left join read.events_effective ee on ee.match_id = c.match_id and ee.event_id = c.event_id
left join lateral (
  select max(v.offset_ms + v.duration_ms) as duration_ms
    from core.video_asset v where v.match_id = c.match_id and v.status = 'ready'
) d on true
cross join lateral (
  select greatest(0, c.t_start_ms + coalesce(ee.t_ms - e.t_ms, 0)) as t_start_ms,
         -- least() ignores a null, so nothing is cut when the length of the video is not known
         least(c.t_end_ms + coalesce(ee.t_ms - e.t_ms, 0),
               case when d.duration_ms is not null then greatest(d.duration_ms, c.t_end_ms) end) as t_end_ms
) w
where (read.is_wildcard() or c.match_id = any (read.allowed_matches()))
  and (c.event_id is null or ee.event_id is not null)
  and not (c.reason_code = 'low_confidence_event' and coalesce(ee.is_corrected, false))
  and w.t_end_ms > w.t_start_ms;
grant select on read.metrics_effective, read.clips to api_rw, agent_ro, eval_rw;
