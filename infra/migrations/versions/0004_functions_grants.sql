-- 0004_functions_grants: gate functions (SECURITY DEFINER) and role privileges.
-- Function owner af_owner: NOLOGIN, not a superuser. Each function pins its search_path and
-- schema-qualifies all objects. EXECUTE is revoked from PUBLIC and granted explicitly.
--
-- SQLSTATE codes that the API maps to its own error codes:
--   AF001 not found, AF002 no ready video, AF003 too many active runs,
--   AF004 run cannot be activated, AF005 invalid argument.

-- ---------- core.delete_match ----------
create function core.delete_match(p_match_id uuid, p_actor text default null)
returns int
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_prefixes text[];
begin
  if not exists (select 1 from core.match where id = p_match_id) then
    raise exception 'match not found' using errcode = 'AF001';
  end if;

  select array['matches/' || p_match_id::text || '/']
         || coalesce(array_agg('runs/' || r.id::text || '/'), '{}'::text[])
    into v_prefixes
    from perception.run r
   where r.match_id = p_match_id;

  insert into core.deletion_outbox (match_id, s3_prefixes) values (p_match_id, v_prefixes);
  insert into core.audit_log (actor, action, match_id, details)
  values (coalesce(p_actor, 'unknown'), 'match.delete', p_match_id,
          jsonb_build_object('prefixes', v_prefixes));

  -- the cascade on match_id deletes everything in core and perception; agent.* tables will be added later
  delete from core.match where id = p_match_id;
  return cardinality(v_prefixes);
end
$$;

-- ---------- core.finish_validation (called by the video validation worker) ----------
create function core.finish_validation(
  p_asset_id uuid,
  p_ok boolean,
  p_probe jsonb,
  p_reject_code text,
  p_warnings jsonb
) returns uuid
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_match uuid;
begin
  update core.video_asset
     set status = case when p_ok then 'ready' else 'rejected' end,
         reject_code = case when p_ok then null else p_reject_code end,
         warnings = coalesce(p_warnings, '[]'::jsonb),
         duration_ms = coalesce((p_probe ->> 'duration_ms')::bigint, duration_ms),
         fps = coalesce((p_probe ->> 'fps')::real, fps),
         width = coalesce((p_probe ->> 'width')::int, width),
         height = coalesce((p_probe ->> 'height')::int, height),
         codec = coalesce(p_probe ->> 'codec', codec),
         is_vfr = coalesce((p_probe ->> 'is_vfr')::boolean, is_vfr),
         sha256 = coalesce(p_probe ->> 'sha256', sha256)
   where id = p_asset_id and status = 'validating'
  returning match_id into v_match;
  -- a repeated call (status is no longer validating) changes nothing and returns null
  return v_match;
end
$$;

-- ---------- perception.create_run ----------
create function perception.create_run(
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
  if not exists (select 1 from core.match where id = p_match_id) then
    raise exception 'match not found' using errcode = 'AF001';
  end if;
  if cardinality(p_stages) is distinct from cardinality(p_queues) or cardinality(p_stages) = 0 then
    raise exception 'stages and queues must be non-empty arrays of equal length'
      using errcode = 'AF005';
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

-- ---------- perception.activate_run ----------
create function perception.activate_run(p_match_id uuid, p_run_id uuid, p_mode text default 'manual')
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
begin
  if p_mode not in ('auto', 'manual') then
    raise exception 'bad mode' using errcode = 'AF005';
  end if;
  if not exists (select 1 from perception.run
                  where id = p_run_id and match_id = p_match_id and status = 'succeeded') then
    raise exception 'run cannot be activated' using errcode = 'AF004';
  end if;
  -- automatic activation only for the first successful run of a match
  if p_mode = 'auto' and exists (select 1 from perception.active_run where match_id = p_match_id) then
    return false;
  end if;

  insert into perception.active_run (match_id, run_id, mode, activated_at)
  values (p_match_id, p_run_id, p_mode, now())
  on conflict (match_id) do update
    set run_id = excluded.run_id, mode = excluded.mode, activated_at = excluded.activated_at;

  insert into perception.run_event (run_id, kind, payload)
  values (p_run_id, 'run.activated', jsonb_build_object('mode', p_mode));
  return true;
end
$$;

-- ---------- perception.provide_input ----------
-- The user supplied the missing data (manual calibration): the stage becomes pending again.
create function perception.provide_input(p_run_id uuid, p_stage text)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_rows int;
begin
  update perception.stage_run
     set status = 'pending', gate = 'ok', needs_input = null
   where run_id = p_run_id and stage = p_stage and status = 'waiting_for_input';
  get diagnostics v_rows = row_count;
  if v_rows = 0 then
    return false;
  end if;
  update perception.run set status = 'running'
   where id = p_run_id and status = 'waiting_for_input';
  insert into perception.run_event (run_id, kind, stage, payload)
  values (p_run_id, 'run.input_received', p_stage, '{}'::jsonb);
  return true;
end
$$;

-- ---------- perception.cancel_run ----------
create function perception.cancel_run(p_run_id uuid)
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_rows int;
begin
  update perception.run
     set status = 'canceled', finished_at = now()
   where id = p_run_id and status in ('pending', 'running', 'waiting_for_input');
  get diagnostics v_rows = row_count;
  if v_rows = 0 then
    return false;
  end if;
  -- running stages stop on their own: their commit fails because the status is no longer running
  update perception.stage_run set status = 'canceled'
   where run_id = p_run_id and status in ('pending', 'queued', 'running', 'waiting_for_input');
  insert into perception.run_event (run_id, kind, payload)
  values (p_run_id, 'run.canceled', '{}'::jsonb);
  return true;
end
$$;

-- ---------- function privileges ----------
revoke all on function core.delete_match(uuid, text) from public;
revoke all on function core.finish_validation(uuid, boolean, jsonb, text, jsonb) from public;
revoke all on function perception.create_run(uuid, uuid, text, text, jsonb, text, text[], text[],
                                            uuid, text, text, int) from public;
revoke all on function perception.activate_run(uuid, uuid, text) from public;
revoke all on function perception.provide_input(uuid, text) from public;
revoke all on function perception.cancel_run(uuid) from public;
revoke all on function read.allowed_matches() from public;
revoke all on function read.is_wildcard() from public;
-- Functions called inside views are checked against the privileges of the reading user.
-- So every role that reads read.* needs EXECUTE. metrics_ro does not read read.*.
grant usage on schema read to api_rw, agent_ro, eval_rw;
grant execute on function read.allowed_matches(), read.is_wildcard() to api_rw, agent_ro, eval_rw;

-- ---------- schema and table privileges ----------
revoke all on schema core, perception, agent, eval, read from public;

-- api_rw: writes core; reads read.*, run progress and agent history
grant usage on schema core, perception, read, agent to api_rw;
grant select, insert, update, delete on all tables in schema core to api_rw;
revoke delete on core.match from api_rw;           -- match is deleted only through core.delete_match
revoke all on core.deletion_outbox from api_rw;     -- the outbox is handled by the pipeline
revoke all on core.audit_log from api_rw;
grant select, insert on core.audit_log to api_rw;
grant usage, select on all sequences in schema core to api_rw;
grant select on all tables in schema read to api_rw;
grant select on perception.run, perception.stage_run, perception.stage_chunk,
  perception.run_event, perception.active_run to api_rw;
grant execute on function
  core.delete_match(uuid, text),
  perception.create_run(uuid, uuid, text, text, jsonb, text, text[], text[], uuid, text, text, int),
  perception.activate_run(uuid, uuid, text),
  perception.provide_input(uuid, text),
  perception.cancel_run(uuid)
to api_rw;

-- pipeline_rw: writes perception; reads what it needs from core; cleans the outbox
grant usage on schema core, perception to pipeline_rw;
grant select, insert, update, delete on all tables in schema perception to pipeline_rw;
revoke insert, update, delete on perception.active_run from pipeline_rw;  -- only through the activate_run function
grant usage, select on all sequences in schema perception to pipeline_rw;
grant select on core.sport, core.match, core.match_team, core.video_asset,
  core.manual_calibration, core.match_period, core.correction to pipeline_rw;
grant select, update on core.deletion_outbox to pipeline_rw;
grant execute on function
  core.finish_validation(uuid, boolean, jsonb, text, jsonb),
  perception.create_run(uuid, uuid, text, text, jsonb, text, text[], text[], uuid, text, text, int),
  perception.activate_run(uuid, uuid, text),
  perception.cancel_run(uuid)
to pipeline_rw;

-- agent_ro: only the read schema views; writes only to agent.* (tables will be added later)
grant usage on schema read, agent to agent_ro;
grant select on all tables in schema read to agent_ro;

-- eval_rw: reads results, writes to eval
grant usage on schema perception, read, eval to eval_rw;
grant select on all tables in schema perception to eval_rw;
grant select on all tables in schema read to eval_rw;
grant all on all tables in schema eval to eval_rw;

-- metrics_ro: summaries for Grafana
grant usage on schema perception to metrics_ro;
grant select on perception.run, perception.stage_run to metrics_ro;
