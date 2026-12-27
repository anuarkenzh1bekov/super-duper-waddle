-- The only way to create a run: serialized per match, needs a consent for processing and a ready video.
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
