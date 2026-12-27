-- The state of a match for the list and the page of the match.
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
    -- the failure of a run of an earlier video, which was rejected, says nothing about the video of now
    when lr.status = 'failed' and lr.of_this_video then 'failed'
    else 'ready_to_process'
  end as status
from core.match m
left join perception.active_run ar on ar.match_id = m.id
left join lateral (
  select r.id, r.status,
         exists (select 1 from core.video_asset v
                  where v.match_id = m.id and v.status = 'ready' and v.id = any (r.video_asset_ids)) as of_this_video
    from perception.run r
   where r.match_id = m.id order by r.created_at desc limit 1
) lr on true
where read.is_wildcard() or m.id = any (read.allowed_matches());
