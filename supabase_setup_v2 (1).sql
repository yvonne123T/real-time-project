-- =====================================================
-- Real-Time Chat Rooms (Project 87) - Database setup v2
-- Run once: Supabase -> SQL Editor -> New query -> paste -> Run
-- WARNING: this deletes the old test "messages" table.
-- =====================================================

drop table if exists public.messages cascade;

-- 1. TABLES ------------------------------------------------

create table public.profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  full_name text not null default '',
  avatar_url text,
  created_at timestamptz not null default now()
);

create table public.rooms (
  id uuid primary key default gen_random_uuid(),
  name text not null check (char_length(name) between 1 and 60),
  description text not null default '',
  type text not null default 'public' check (type in ('public', 'private')),
  created_by uuid not null default auth.uid() references public.profiles(id) on delete cascade,
  created_at timestamptz not null default now()
);

create table public.room_members (
  room_id uuid not null references public.rooms(id) on delete cascade,
  user_id uuid not null references public.profiles(id) on delete cascade,
  joined_at timestamptz not null default now(),
  primary key (room_id, user_id)
);

create table public.messages (
  id bigint generated always as identity primary key,
  room_id uuid not null references public.rooms(id) on delete cascade,
  user_id uuid not null default auth.uid() references public.profiles(id) on delete cascade,
  content text not null check (char_length(content) between 1 and 2000),
  created_at timestamptz not null default now()
);

create index messages_room_time_idx on public.messages (room_id, created_at);

-- 2. HELPER FUNCTION ---------------------------------------
-- Is the logged-in user a member of this room?

create function public.is_member(r uuid)
returns boolean
language sql
security definer
stable
set search_path = ''
as $$
  select exists (
    select 1 from public.room_members
    where room_id = r and user_id = auth.uid()
  );
$$;

-- 3. AUTOMATIC ACTIONS (triggers) --------------------------

-- When someone registers, create their profile with their full name
create function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  insert into public.profiles (id, full_name)
  values (new.id, coalesce(new.raw_user_meta_data ->> 'full_name', ''));
  return new;
end;
$$;

create trigger on_auth_user_created
  after insert on auth.users
  for each row execute function public.handle_new_user();

-- When someone creates a room, they automatically become a member
create function public.add_creator_as_member()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  insert into public.room_members (room_id, user_id)
  values (new.id, new.created_by);
  return new;
end;
$$;

create trigger on_room_created
  after insert on public.rooms
  for each row execute function public.add_creator_as_member();

-- 4. SECURITY RULES (Row Level Security) -------------------

alter table public.profiles enable row level security;
alter table public.rooms enable row level security;
alter table public.room_members enable row level security;
alter table public.messages enable row level security;

-- profiles: logged-in users can see profiles; you can edit only your own
create policy "profiles are visible to logged-in users" on public.profiles
  for select to authenticated using (true);

create policy "users update own profile" on public.profiles
  for update to authenticated
  using (auth.uid() = id) with check (auth.uid() = id);

-- rooms: see public rooms, plus private rooms you belong to or created
create policy "see public rooms and own private rooms" on public.rooms
  for select to authenticated
  using (type = 'public' or created_by = auth.uid() or public.is_member(id));

create policy "create rooms" on public.rooms
  for insert to authenticated with check (created_by = auth.uid());

create policy "creator edits room" on public.rooms
  for update to authenticated
  using (created_by = auth.uid()) with check (created_by = auth.uid());

create policy "creator deletes room" on public.rooms
  for delete to authenticated using (created_by = auth.uid());

-- room_members: see members of your rooms; join public rooms; leave any room
create policy "see members of my rooms" on public.room_members
  for select to authenticated
  using (user_id = auth.uid() or public.is_member(room_id));

create policy "join public rooms" on public.room_members
  for insert to authenticated
  with check (
    user_id = auth.uid()
    and exists (select 1 from public.rooms where id = room_id and type = 'public')
  );

create policy "leave rooms" on public.room_members
  for delete to authenticated using (user_id = auth.uid());

-- messages: only members of a room can read and send its messages
create policy "members read messages" on public.messages
  for select to authenticated using (public.is_member(room_id));

create policy "members send messages" on public.messages
  for insert to authenticated
  with check (user_id = auth.uid() and public.is_member(room_id));

-- 5. REALTIME ----------------------------------------------
alter publication supabase_realtime add table public.messages;
