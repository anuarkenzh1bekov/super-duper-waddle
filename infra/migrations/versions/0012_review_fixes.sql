-- 0012_review_fixes: indexes for deletion, rules of consent in the database, what a run is made of, limits per stage,
-- removal of files of old runs.

-- ---------- foreign keys without an index ----------
-- Deleting a match follows every foreign key back. Without an index each deleted event reads the whole table of the other
-- side: with 100 matches one deletion took 14 s, with 600 more than a minute.
create index metric_evidence_event_idx on perception.metric_evidence (event_id);
create index clip_event_event_idx on perception.clip_event (event_id);
create index clip_source_event_idx on perception.clip (event_id) where event_id is not null;
create index clip_match_idx on perception.clip (match_id);
create index metric_match_idx on perception.metric (match_id);
create index metrics_refresh_match_idx on perception.metrics_refresh (match_id);
create index active_run_run_idx on perception.active_run (run_id);
create index run_parent_idx on perception.run (parent_run_id) where parent_run_id is not null;
create index stage_run_reused_idx on perception.stage_run (reused_from) where reused_from is not null;
create index correction_match_idx on core.correction (match_id);
create index session_match_idx on core.session (match_id) where match_id is not null;
create index session_link_idx on core.session (share_link_id) where share_link_id is not null;

-- ---------- consent ----------
-- The api checks this too. "not valid": it holds for new records, old ones are history and are not judged again.
alter table core.consent_record
  add constraint consent_guardian_check check (guardian_consent or not has_minors) not valid;
-- records are never edited; they go away only together with their match (core.delete_match)
revoke update, delete, truncate on core.consent_record from api_rw;

-- read.match_context tells the agent whether the match may be processed. The function is called inside the view, which needs
-- EXECUTE for the reader; without USAGE on the schema core these roles cannot call it on their own.
grant execute on function core.consent_scope(uuid) to agent_ro, eval_rw;

-- ---------- runs ----------
alter table perception.run
  -- true: at least one stage made its data up. True until the pipeline says otherwise; all older runs are synthetic,
  -- because no other stages existed when they were computed.
  add column synthetic boolean not null default true,
  -- the files of a run are removed in two steps: first no other run may take them from the cache any more, and only
  -- some time later, when nobody uses them, they are deleted
  add column files_expired_at timestamptz,
  add column files_removed_at timestamptz;

alter table perception.stage_run
  add column time_limit_s int,                       -- limit of the current attempt, set when a worker takes the stage
  add column resource_failures int not null default 0;  -- attempts that ran out of memory: the next one asks for less

-- created in 0002, never read or written; kept if somebody has put rows into it
do $$
begin
  if not exists (select 1 from perception.model_version) then
    drop table perception.model_version;
  end if;
end
$$;
