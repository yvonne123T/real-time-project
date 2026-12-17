-- Run this once in Supabase: SQL Editor -> New query -> paste -> Run

create table if not exists messages (
  id bigint generated always as identity primary key,
  room text not null,
  username text not null,
  content text not null,
  created_at timestamptz not null default now()
);

alter table messages enable row level security;

-- Simple starter policies (anyone using the app can read and send messages).
-- We will make these stricter when we add login.
create policy "anyone can read messages" on messages
  for select to anon using (true);

create policy "anyone can send messages" on messages
  for insert to anon with check (true);

-- Needed for realtime features later
alter publication supabase_realtime add table messages;
