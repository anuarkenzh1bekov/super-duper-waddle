-- 0007_backfill_metrics: 0006 recalculates metrics when a correction changes, but corrections made before it left no
-- mark. Mark their runs, so that the scheduler recalculates them once.
insert into perception.metrics_refresh (run_id, match_id)
select distinct r.id, r.match_id
  from core.correction c join perception.run r on r.id = c.run_id
 where c.target_kind = 'event'
on conflict (run_id) do nothing;
