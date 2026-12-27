-- 0009_consent_withdrawal: a consent can be taken back. Consent records are never changed: a withdrawal is a record of
-- its own that cancels the consents given before it, and a new consent given later counts again.
--
-- Withdrawing stops what is still going on: active runs are canceled, new ones are refused (AF006) and share links are
-- closed. It does not erase the match: that is core.delete_match, a separate decision of the operator.

create table core.consent_withdrawal (
  id bigint generated always as identity primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  scope text[] not null
    check (cardinality(scope) > 0 and scope <@ array['filming', 'processing', 'training']),
  last_consent_id bigint not null,  -- cancels the consent records up to this one
  requested_by text not null,       -- who took the consent back
  note text,
  author text not null,             -- who recorded it
  withdrawn_at timestamptz not null default now()
);
create index consent_withdrawal_match_idx on core.consent_withdrawal (match_id);

-- What the recorded consents allow now.
create function core.consent_scope(p_match_id uuid) returns text[]
language sql stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  select coalesce(array_agg(distinct s.scope order by s.scope), '{}'::text[])
    from core.consent_record c cross join lateral unnest(c.scope) as s (scope)
   where c.match_id = p_match_id
     and not exists (select 1 from core.consent_withdrawal w
                      where w.match_id = c.match_id and s.scope = any (w.scope) and w.last_consent_id >= c.id)
$$;

create function core.withdraw_consent(p_match_id uuid, p_scope text[], p_requested_by text, p_note text, p_actor text)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  -- a video that may not be filmed may not be processed either
  v_scope text[] := case when 'filming' = any (p_scope) and not 'processing' = any (p_scope)
                         then p_scope || 'processing'::text else p_scope end;
  v_run uuid;
  v_runs int := 0;
  v_links int := 0;
begin
  -- the same lock as in create_run: a run is either created before this and canceled here, or refused after it
  perform 1 from core.match where id = p_match_id for no key update;
  if not found then
    raise exception 'match not found' using errcode = 'AF001';
  end if;

  insert into core.consent_withdrawal (match_id, scope, last_consent_id, requested_by, note, author)
  select p_match_id, v_scope, coalesce(max(id), 0), p_requested_by, p_note, p_actor
    from core.consent_record where match_id = p_match_id;

  if 'processing' = any (v_scope) then
    for v_run in select id from perception.run
                  where match_id = p_match_id and status in ('pending', 'running', 'waiting_for_input') order by id loop
      if perception.cancel_run(v_run) then
        v_runs := v_runs + 1;
      end if;
    end loop;
    delete from core.session s using core.share_link l
     where l.id = s.share_link_id and l.match_id = p_match_id;
    update core.share_link set revoked_at = now() where match_id = p_match_id and revoked_at is null;
    get diagnostics v_links = row_count;
  end if;

  insert into core.audit_log (actor, action, match_id, details)
  values (p_actor, 'consent.withdraw', p_match_id,
          jsonb_build_object('scope', v_scope, 'canceled_runs', v_runs, 'revoked_links', v_links));
  return jsonb_build_object('canceled_runs', v_runs, 'revoked_links', v_links);
end
$$;

-- the body of 0006 with one change: a consent that was taken back does not count
create or replace function perception.create_run(
  p_run_id uuid,
  p_match_id uuid,
  p_purpose text,
  p_label text,
  p_config jsonb,
  p_config_hash text,
  p_stages text[],
  p_queues text[],
  p_parent uuid default null,
  p_plugin_version text default null,
  p_pipeline_version text default null,
  p_max_active int default 3
) returns uuid
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_assets uuid[];
  v_active int;
begin
  -- the row lock makes "count the active runs, then insert" safe for parallel requests
  perform 1 from core.match where id = p_match_id for no key update;
  if not found then
    raise exception 'match not found' using errcode = 'AF001';
  end if;
  if cardinality(p_stages) is distinct from cardinality(p_queues) or cardinality(p_stages) = 0 then
    raise exception 'stages and queues must be non-empty arrays of equal length'
      using errcode = 'AF005';
  end if;
  if not 'processing' = any (core.consent_scope(p_match_id)) then
    raise exception 'no recorded consent for processing' using errcode = 'AF006';
  end if;

  select coalesce(array_agg(id order by seq_no), '{}'::uuid[]) into v_assets
    from core.video_asset where match_id = p_match_id and status = 'ready';
  if cardinality(v_assets) = 0 then
    raise exception 'match has no ready video' using errcode = 'AF002';
  end if;

  select count(*) into v_active from perception.run
   where match_id = p_match_id and status in ('pending', 'running', 'waiting_for_input');
  if v_active >= p_max_active then
    raise exception 'too many active runs' using errcode = 'AF003';
  end if;

  insert into perception.run (id, match_id, video_asset_ids, purpose, label, config,
                              config_hash, parent_run_id, plugin_version, pipeline_version)
  values (p_run_id, p_match_id, v_assets, p_purpose, p_label, p_config,
          p_config_hash, p_parent, p_plugin_version, p_pipeline_version);

  insert into perception.stage_run (run_id, stage, queue)
  select p_run_id, s, q from unnest(p_stages, p_queues) as t (s, q);

  insert into perception.run_event (run_id, kind, payload)
  values (p_run_id, 'run.created', jsonb_build_object('purpose', p_purpose));

  return p_run_id;
end
$$;

revoke all on function core.consent_scope(uuid), core.withdraw_consent(uuid, text[], text, text, text) from public;
grant execute on function core.consent_scope(uuid), core.withdraw_consent(uuid, text[], text, text, text) to api_rw;
grant select on core.consent_withdrawal to api_rw;  -- written only by core.withdraw_consent
