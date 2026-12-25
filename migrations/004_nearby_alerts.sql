-- Existing profiles and sessions remain intact. Apply before publishing update #4.
begin;
alter table public.users add column if not exists nearby_radius_m integer not null default 5000
  check (nearby_radius_m in (500,1000,2000,5000,10000,30000));
create table if not exists public.gulyai_nearby_alerts (
 chat_id text primary key,
 session_until bigint not null,
 seen text[] not null default '{}'
);
create index if not exists gulyai_nearby_alerts_expiry on public.gulyai_nearby_alerts(session_until);
alter table public.gulyai_nearby_alerts enable row level security;
revoke all on public.gulyai_nearby_alerts from anon,authenticated;
grant select,insert,update,delete on public.gulyai_nearby_alerts to service_role;
commit;
