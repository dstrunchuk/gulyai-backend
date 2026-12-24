-- OPTIONAL, REVIEW BEFORE APPLYING: bot and backend both need SUPABASE_SERVICE_ROLE_KEY.
-- No clients connect directly to Supabase in the refreshed Gulyai, only the two servers.
-- Check other apps using this Supabase project BEFORE applying these changes.
begin;
alter table public.users enable row level security;
revoke all on table public.users from anon, authenticated;
grant select, insert, update, delete on public.users to service_role;
commit;
