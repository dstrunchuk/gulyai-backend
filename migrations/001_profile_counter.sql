-- Run once in the Supabase SQL editor BEFORE enabling automatic cleanup.
-- Preserves users, photos and all existing schema; counts profile creations, not people.
begin;
lock table public.users in share row exclusive mode;
create table if not exists public.gulyai_metrics (
  name text primary key,
  value bigint not null check (value >= 0)
);
insert into public.gulyai_metrics(name,value)
select 'profiles_created_min', count(*) from public.users
on conflict (name) do nothing;
alter table public.gulyai_metrics enable row level security;
revoke all on public.gulyai_metrics from anon, authenticated;
grant select on public.gulyai_metrics to anon, authenticated, service_role;
drop policy if exists gulyai_metrics_read on public.gulyai_metrics;
create policy gulyai_metrics_read on public.gulyai_metrics
for select to anon, authenticated using (name='profiles_created_min');
create or replace function public.gulyai_count_profile() returns trigger
language plpgsql security definer set search_path = pg_catalog, public as $$
begin
  if TG_OP = 'INSERT' then
    update public.gulyai_metrics set value=value+1 where name='profiles_created_min';
  elsif OLD.created_at is distinct from NEW.created_at then
    -- Count re-registration only after the old profile has expired.
    if OLD.created_at < now() - interval '30 days' and (OLD.last_online_date is null or OLD.last_online_date::text < (current_date - 30)::text) and NEW.created_at >= now() - interval '5 minutes' then
      update public.gulyai_metrics set value=value+1 where name='profiles_created_min';
    end if;
  end if;
  return NEW;
end;
$$;
revoke all on function public.gulyai_count_profile() from public, anon, authenticated;
drop trigger if exists gulyai_count_profile_insert on public.users;
create trigger gulyai_count_profile_insert after insert or update of created_at on public.users
for each row execute function public.gulyai_count_profile();
commit;
