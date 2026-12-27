-- 0008_clips_follow_corrections: a clip is cut around an event, so it follows the corrections of that event.
--   * the event was deleted: the clip is gone too;
--   * the event was moved: the clip moves with it and stays inside the video;
--   * the type was changed: the reason of the clip names the new type;
--   * the event was checked by the coach: it is no longer a "low confidence" moment to look at.
-- Clips without an event stay as they are.
create or replace view read.clips with (security_barrier = true) as
select
  c.id as clip_id, c.match_id, c.run_id, c.kind, w.t_start_ms, w.t_end_ms,
  case when c.kind = 'event' and ee.type_code <> e.type_code then 'event_' || ee.type_code
       else c.reason_code end as reason_code,
  c.params, c.priority, c.event_id, c.file_key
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
