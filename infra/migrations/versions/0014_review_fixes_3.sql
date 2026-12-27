-- 0014_review_fixes_3

-- ---------- a video that is of no use ----------
-- A video that turns out to be of no use while it is processed is rejected as if the check after the upload had found it.
-- Before, it stayed "ready" for ever: every run failed, and the match took no other video.

-- Rejects the video of a run. A video that some run could be computed from is good: then the reason is elsewhere.
-- The caller holds the match (core.lock_match(id, true)).
create function core.reject_video(p_run_id uuid, p_reject_code text) returns int
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_rows int;
begin
  update core.video_asset v
     set status = 'rejected', reject_code = p_reject_code
    from perception.run r
   where r.id = p_run_id and v.match_id = r.match_id and v.id = any (r.video_asset_ids) and v.status = 'ready'
     and not exists (select 1 from perception.run g
                      where g.match_id = r.match_id and g.status = 'succeeded' and v.id = any (g.video_asset_ids));
  get diagnostics v_rows = row_count;
  return v_rows;
end
$$;
revoke all on function core.reject_video(uuid, text) from public;
grant execute on function core.reject_video(uuid, text) to pipeline_rw;

-- ---------- questions and answers ----------
-- How many different comparisons were answered about this match, without the one with these arguments. A question asked twice is
-- one comparison, and one with too few episodes was never made. The agent gets the number only: it does not read what was
-- asked and answered before (0006), and the scope of its transaction holds here too.
create function agent.earlier_comparisons(p_match_id uuid, p_args jsonb) returns int
language sql stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select count(distinct r.value -> 'args')::int
    from agent.hypothesis h
   cross join lateral jsonb_each(case when jsonb_typeof(h.results) = 'object' then h.results else '{}'::jsonb end) r
   where h.match_id = p_match_id and h.match_id = any (read.allowed_matches()) and h.status = 'done'
     and r.value ->> 'tool' = 'compare_cohorts'
     and r.value -> 'data' ->> 'reason' is distinct from 'few_episodes'
     and r.value -> 'args' is distinct from p_args
$$;
revoke all on function agent.earlier_comparisons(uuid, jsonb) from public;
grant execute on function agent.earlier_comparisons(uuid, jsonb) to agent_ro;
