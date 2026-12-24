-- Additive only. Run before deploying update #3. Existing users/photos are untouched.
begin;
create table if not exists public.gulyai_reports (
 id uuid primary key default gen_random_uuid(),
 reporter text not null, target text not null check (reporter<>target),
 reason text not null, detail text not null default '',
 status text not null default 'pending' check (status in ('pending','dismissed','warned','banned_7d','banned_permanent')),
 created_at timestamptz not null default now(),
 decided_at timestamptz, decided_by text
);
create unique index if not exists gulyai_pending_report on public.gulyai_reports(reporter,target) where status='pending';
create index if not exists gulyai_report_recent on public.gulyai_reports(reporter,created_at);
create table if not exists public.gulyai_moderation (
 chat_id text primary key, warning_count integer not null default 0,
 blocked_until timestamptz, permanent boolean not null default false
);
create table if not exists public.gulyai_blocks (
 owner text not null, target text not null check(owner<>target),
 created_at timestamptz not null default now(), primary key(owner,target)
);
create index if not exists gulyai_blocks_reverse on public.gulyai_blocks(target);
create table if not exists public.gulyai_plans (
 chat_id text primary key,
 starts_at timestamptz not null, ends_at timestamptz not null check(ends_at>starts_at),
 activity text not null, note text not null default '',
 latitude double precision not null check(latitude between -90 and 90),
 longitude double precision not null check(longitude between -180 and 180),
 timezone text not null default 'Europe/Minsk',
 reminder_sent boolean not null default false
);
create index if not exists gulyai_plans_time on public.gulyai_plans(starts_at,ends_at);
alter table public.gulyai_reports enable row level security;
alter table public.gulyai_moderation enable row level security;
alter table public.gulyai_blocks enable row level security;
alter table public.gulyai_plans enable row level security;
revoke all on public.gulyai_reports,public.gulyai_moderation,public.gulyai_blocks,public.gulyai_plans from anon,authenticated;
grant select,insert,update,delete on public.gulyai_reports,public.gulyai_moderation,public.gulyai_blocks,public.gulyai_plans to service_role;

-- One transaction: only pending reports can receive a decision; no automatic sanctions.
create or replace function public.gulyai_decide_report(p_id uuid,p_decision text,p_admin text)
returns jsonb language plpgsql security definer set search_path=pg_catalog,public as $$
declare report public.gulyai_reports%rowtype;
begin
 if p_decision not in ('dismissed','warned','banned_7d','banned_permanent') then raise exception 'invalid decision'; end if;
 update public.gulyai_reports set status=p_decision,decided_at=now(),decided_by=p_admin
   where id=p_id and status='pending' returning * into report;
 if not found then return jsonb_build_object('ok',false); end if;
 if p_decision='warned' then
  insert into public.gulyai_moderation as m(chat_id,warning_count) values(report.target,1)
  on conflict(chat_id) do update set warning_count=m.warning_count+1;
 elsif p_decision in ('banned_7d','banned_permanent') then
  insert into public.gulyai_moderation as m(chat_id,blocked_until,permanent)
  values(report.target,case when p_decision='banned_7d' then now()+interval '7 days' else null end,p_decision='banned_permanent')
  on conflict(chat_id) do update set
   permanent=m.permanent or excluded.permanent,
   blocked_until=case when m.permanent or excluded.permanent then null
                      else greatest(m.blocked_until,excluded.blocked_until) end;
  update public.users set status='offline',online_until=null,status_duration=null where chat_id::text=report.target;
 end if;
 return jsonb_build_object('ok',true,'reporter',report.reporter,'target',report.target,'decision',p_decision);
end;
$$;
revoke all on function public.gulyai_decide_report(uuid,text,text) from public,anon,authenticated;
grant execute on function public.gulyai_decide_report(uuid,text,text) to service_role;
commit;
