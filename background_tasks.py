"""Keep the legacy notification behavior, without pulling the whole users table when idle."""
import asyncio
import os
import logging
import time
from datetime import datetime, timezone, timedelta
from functools import lru_cache
from domain import distance, active_condition, expired_condition, can_meet, is_online, RADII
from cloudinary_utils import remove_photo
from safety import banned_ids,missing_table
from timezonefinder import TimezoneFinder
from zoneinfo import ZoneInfo
log=logging.getLogger("gulyai")
@lru_cache
def finder():return TimezoneFinder()

def local_time(user,now):
    try:return now.astimezone(ZoneInfo(finder().timezone_at(lat=user["latitude"],lng=user["longitude"]) or "UTC"))
    except Exception:return now

def nearby_ids(row, others, radius=30000, blocked=None):
    uid=str(row["chat_id"]);blocked=blocked or set();matches=set()
    for other in others:
        peer=str(other["chat_id"])
        if uid==peer or (uid,peer) in blocked:continue
        try:
            if distance(row["latitude"],row["longitude"],other["latitude"],other["longitude"])<=radius:matches.add(peer)
        except (TypeError,ValueError,KeyError):continue
    return matches

def blocked_pairs(db, ids):
    ids=list(set(str(x) for x in ids));pairs=set()
    for i in range(0,len(ids),100):
        rows=db.table("gulyai_blocks").select("owner,target").in_("owner",ids[i:i+100]).limit(1000).execute().data
        if len(rows)>=1000: raise RuntimeError("Предел выборки блокировок: уведомления отложены")
        for row in rows:
            a,b=str(row["owner"]),str(row["target"]);pairs.update(((a,b),(b,a)))
    return pairs

async def active_notices(db,send,online,blocked):
    if len(online)<2:return
    ids=[str(r["chat_id"]) for r in online];stored={}
    for i in range(0,len(ids),100):
        rows=db.table("gulyai_nearby_alerts").select("chat_id,session_until,seen").in_("chat_id",ids[i:i+100]).execute().data
        stored.update((str(row["chat_id"]),row) for row in rows)
    markup={"inline_keyboard":[[{"text":"🌿 Открыть Gulyai","web_app":{"url":os.getenv("WEBAPP_URL","https://gulyai-webapp.vercel.app")}}]]}
    for row in online:
        uid=str(row["chat_id"]);until=int(row["online_until"])
        radius=row.get("nearby_radius_m") or 5000
        if radius not in RADII:radius=5000
        old=stored.get(uid,{})
        seen=set(old.get("seen") or []) if old.get("session_until")==until else set()
        new=nearby_ids(row,online,radius,blocked)-seen
        if not new:continue
        try:
            await send(uid,"👋 Рядом появилась компания для прогулки! Твой статус ещё активен — загляни в Gulyai.",markup)
        except Exception:continue
        # ponytail: a single scheduler sends a single digest per tick per active session.
        # Keep deduplication persistent across restarts; only remember successful notifications.
        db.table("gulyai_nearby_alerts").upsert({"chat_id":uid,"session_until":until,"seen":sorted(seen|new)},on_conflict="chat_id").execute()

async def expire(db,send,now_ms):
    rows=db.table("users").update({"status":"offline","online_until":None,"status_duration":None}).eq("status","online").lt("online_until",now_ms).execute().data
    for row in rows:
        try: await send(row["chat_id"],"⏰ Время прогулки закончилось. Можно включить статус снова.")
        except Exception: pass

async def notices(db,send,now):
    today=now.date().isoformat();yesterday=(now.date()-timedelta(days=1)).isoformat()
    now_ms=int(now.timestamp()*1000);cols="chat_id,latitude,longitude,age"
    online=db.table("users").select(cols+",online_until,nearby_radius_m").eq("status","online").gt("online_until",now_ms).or_(active_condition(now)).limit(1000).execute().data
    previous=db.table("users").select(cols).eq("last_online_date",yesterday).or_(active_condition(now)).limit(1000).execute().data
    if not online and not previous:return
    # ponytail: bounded pilot audience, spatial SQL queries if the community outgrows the 1000-row cap.
    candidates=db.table("users").select(cols+",status,online_until,last_notify_date,last_summary_sent").or_(active_condition(now)).not_.is_("latitude","null").not_.is_("longitude","null").limit(1000).execute().data
    ids=[r["chat_id"] for r in candidates+online+previous]
    banned=banned_ids(db,ids);blocked=blocked_pairs(db,ids)
    def eligible(row):return str(row["chat_id"]) not in banned and can_meet(row)
    online=[r for r in online if eligible(r)]
    previous=[r for r in previous if eligible(r)]
    # A failure in the new notification mechanism must not suppress legacy reminders.
    try:await active_notices(db,send,online,blocked)
    except Exception as exc:log.warning("Активные уведомления: %s",type(exc).__name__)
    for row in candidates:
        if not eligible(row) or is_online(row,now_ms):continue
        local=local_time(row,now);hour=local.hour
        if online and (10<=hour<20 if local.weekday()==6 else 17<=hour<23) and row.get("last_notify_date")!=today and nearby_ids(row,online,blocked=blocked):
            try:
                await send(row["chat_id"],"👋 Кто-то рядом хочет погулять! Загляни в Gulyai.")
                db.table("users").update({"last_notify_date":today}).eq("chat_id",str(row["chat_id"])).execute()
            except Exception:pass
        last=row.get("last_summary_sent")
        sent_today=False
        if last:
            try:
                dt=datetime.fromisoformat(str(last).replace("Z","+00:00")) if isinstance(last,str) else datetime.fromtimestamp(last/1000,tz=timezone.utc)
                sent_today=dt.astimezone(local.tzinfo).date()==local.date()
            except (ValueError,TypeError):pass
        if previous and 9<=hour<12 and not sent_today and nearby_ids(row,previous,blocked=blocked):
            try:
                await send(row["chat_id"],"📍 Вчера рядом с тобой кто-то хотел гулять. А сегодня?")
                db.table("users").update({"last_summary_sent":now.isoformat()}).eq("chat_id",str(row["chat_id"])).execute()
            except Exception:pass

async def purge_expired(db,send,now):
    cutoff,forgot=expired_condition(now)
    # Protect social-proof history before the first destructive cleanup.
    metrics=db.table("gulyai_metrics").select("value").eq("name","profiles_created_min").limit(1).execute().data
    if not metrics:
        log.warning("Очистка отложена: сначала установи счётчик анкет")
        return
    # Delete only still-expired rows; a concurrent renewal must not be removed.
    rows=db.table("users").select("chat_id,photo_url,created_at").lt("created_at",cutoff).or_(forgot).limit(500).execute().data
    for row in rows:
        removed=db.table("users").delete().eq("chat_id",str(row["chat_id"])).lt("created_at",cutoff).or_(forgot).execute().data
        if removed:
            try:
                db.table("gulyai_plans").delete().eq("chat_id",str(row["chat_id"])).execute()
                db.table("gulyai_nearby_alerts").delete().eq("chat_id",str(row["chat_id"])).execute()
            except Exception as exc:
                if not missing_table(exc):log.warning("Не удалось удалить старый план")
            remove_photo(row.get("photo_url"))
            try:await send(row["chat_id"],"Анкета удалена после 30 дней без активности. Захочешь гулять — создай новую в Gulyai.")
            except Exception:pass
    log.info("30-day cleanup candidates=%s",len(rows))

async def plan_reminders(db,send,now):
    try:
        rows=db.table("gulyai_plans").select("chat_id,starts_at,ends_at,activity").eq("reminder_sent",False).lte("starts_at",(now+timedelta(minutes=30)).isoformat()).gte("starts_at",(now-timedelta(minutes=10)).isoformat()).gt("ends_at",now.isoformat()).limit(200).execute().data
    except Exception as exc:
        if missing_table(exc):return
        raise
    banned=banned_ids(db,[r["chat_id"] for r in rows])
    for row in rows:
        if str(row["chat_id"]) in banned:continue
        try:
            await send(row["chat_id"],f"🗓️ Приближается запланированная прогулка · {row['activity']}. Открой Gulyai, если всё в силе.")
            db.table("gulyai_plans").update({"reminder_sent":True}).eq("chat_id",str(row["chat_id"])).eq("starts_at",row["starts_at"]).execute()
        except Exception:pass
    # Plans are not history: delete only completed plans after 24 hours.
    db.table("gulyai_plans").delete().lt("ends_at",(now-timedelta(days=1)).isoformat()).execute()

async def background_loop(database,send):
    last_purge=None;last_alert_cleanup=None
    while True:
        try:
            now=datetime.now(timezone.utc)
            db=database()
            await expire(db,send,int(now.timestamp()*1000))
            try:await notices(db,send,now)
            except Exception as exc:log.warning("Уведомления рядом: %s",type(exc).__name__)
            try:await plan_reminders(db,send,now)
            except Exception as exc:log.warning("Напоминания о планах: %s",type(exc).__name__)
            if last_alert_cleanup != now.date():
                db.table("gulyai_nearby_alerts").delete().lt("session_until",int(now.timestamp()*1000)).execute()
                last_alert_cleanup=now.date()
            if os.getenv("GULYAI_PURGE_OLD_PROFILES","0")=="1" and last_purge != now.date():
                await purge_expired(db,send,now)
                last_purge=now.date()
        except asyncio.CancelledError:raise
        except Exception as exc:log.warning("Фоновая задача: %s",type(exc).__name__)
        await asyncio.sleep(600)
