-- Match context for the report and the agent (no names: free-text fields never reach the LLM).
create or replace view read.match_context with (security_barrier = true) as
select
  m.id as match_id,
  m.sport,
  m.played_at,
  m.pitch_length_cm,
  m.pitch_width_cm,
  (select jsonb_agg(jsonb_build_object('side', t.side, 'is_ours', t.is_ours,
                                       'kit_color', t.kit_color) order by t.side)
     from core.match_team t where t.match_id = m.id) as teams,
  ar.run_id as active_run_id,
  -- the shown data was made up by placeholder stages, not recognized in the video; null: no run is shown
  r.synthetic,
  -- metrics are not yet recalculated after the last correction
  coalesce(f.done_version < f.version, false) as pending_recalculation,
  'processing' = any (core.consent_scope(m.id)) as processing_allowed
from core.match m
left join perception.active_run ar on ar.match_id = m.id
left join perception.run r on r.id = ar.run_id
left join perception.metrics_refresh f on f.run_id = ar.run_id
where read.is_wildcard() or m.id = any (read.allowed_matches());
