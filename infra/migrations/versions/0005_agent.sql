-- 0005_agent: storage for questions and answers. Written only by the agent service (role agent_ro,
-- which is read-only everywhere except this schema). The api reads it to show answers.
-- The FK to core.match makes match deletion remove the questions and answers too.

create table agent.hypothesis (
  id uuid primary key,
  match_id uuid not null references core.match (id) on delete cascade,
  question text not null check (char_length(question) between 1 and 500),
  status text not null default 'running' check (status in ('running', 'done', 'failed')),
  kind text,
  verdict text check (verdict in ('confirmed', 'not_confirmed', 'insufficient')),
  reason text,
  answer_text text,
  text_source text check (text_source in ('llm', 'template')),
  answer_status text check (answer_status in ('answered', 'unsupported', 'error')),
  assumptions jsonb not null default '[]',
  results jsonb not null default '{}',
  error jsonb,
  llm_calls int not null default 0,
  run_id uuid,  -- active run when the question was asked; plain column, perception is not referenced from here
  created_at timestamptz not null default now(),
  finished_at timestamptz
);
create index hypothesis_match_idx on agent.hypothesis (match_id, created_at desc);

revoke all on schema agent from public;
grant usage on schema agent to api_rw, agent_ro;
grant select, insert, update on agent.hypothesis to agent_ro;
grant select on agent.hypothesis to api_rw;
