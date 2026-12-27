-- Makes a finished run the one that is shown, and moves the corrections of the coach to it.
create or replace function perception.activate_run(p_match_id uuid, p_run_id uuid, p_mode text default 'manual')
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
  v_old uuid;
begin
  if p_mode not in ('auto', 'manual') then
    raise exception 'bad mode' using errcode = 'AF005';
  end if;
  perform 1 from core.match where id = p_match_id for no key update;
  perform 1 from perception.run
    where id = p_run_id and match_id = p_match_id and status = 'succeeded'
      and files_expired_at is null  -- without its files a run cannot be shown
    for no key update;
  if not found then
    raise exception 'run cannot be activated' using errcode = 'AF004';
  end if;
  select run_id into v_old from perception.active_run where match_id = p_match_id;
  -- automatic activation only for the first successful run of a match
  if p_mode = 'auto' and v_old is not null then
    return false;
  end if;

  perform perception.carry_corrections(p_match_id, v_old, p_run_id);

  insert into perception.active_run (match_id, run_id, mode, activated_at)
  values (p_match_id, p_run_id, p_mode, now())
  on conflict (match_id) do update
    set run_id = excluded.run_id, mode = excluded.mode, activated_at = excluded.activated_at;

  insert into perception.run_event (run_id, kind, payload)
  values (p_run_id, 'run.activated', jsonb_build_object('mode', p_mode));
  return true;
end
$$;
