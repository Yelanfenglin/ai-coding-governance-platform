-- A1a 0003：RAG API key 与团队作用域绑定（只存 sha256）。
create table if not exists rag_api_keys (
  key_hash text primary key,
  team_id text not null,
  label text,
  status text not null default 'active'
    check (status in ('active', 'revoked')),
  created_at timestamptz not null default now()
);

create index if not exists ix_rag_api_keys_team
  on rag_api_keys (team_id, status);
