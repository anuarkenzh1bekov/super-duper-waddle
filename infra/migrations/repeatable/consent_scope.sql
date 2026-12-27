-- What the recorded consents of a match allow now. A consent that was taken back does not count, and nothing is allowed with a
-- video that may not be filmed: processing and training count only together with filming.
create or replace function core.consent_scope(p_match_id uuid) returns text[]
language sql stable
security definer
set search_path = pg_catalog, pg_temp
as $$
  with given as (
    select distinct s.scope
      from core.consent_record c cross join lateral unnest(c.scope) as s (scope)
     where c.match_id = p_match_id
       and not exists (select 1 from core.consent_withdrawal w
                        where w.match_id = c.match_id and s.scope = any (w.scope) and w.last_consent_id >= c.id)
  )
  select coalesce(array_agg(g.scope order by g.scope), '{}'::text[]) from given g
   where exists (select 1 from given f where f.scope = 'filming')
$$;
