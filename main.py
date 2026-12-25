from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from functools import lru_cache
import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from fastapi import FastAPI, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from dotenv import load_dotenv
from pydantic import BaseModel, Field
import httpx
from supabase import create_client
from security import verify_init_data
from invite_sign import create_invite, verify_invite
from domain import ACTIVITIES, VIBES, RADII, coordinates, distance, is_online, public_profile, own_profile, is_expired, active_condition, can_meet
from cloudinary_utils import upload_photo, remove_photo
from background_tasks import background_loop
from safety import sanction, sanctioned, hidden_ids, banned_ids, missing_table
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

load_dotenv()
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("gulyai")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://gulyai-webapp.vercel.app").rstrip("/")
def token():
    return os.getenv("TELEGRAM_TOKEN") or os.getenv("TOKEN") or ""

@lru_cache
def database():
    # Existing Railway variables remain supported. Prefer service role after reviewing DB permissions.
    return create_client(os.environ["SUPABASE_URL"], os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.environ["SUPABASE_ANON_KEY"])

def actor(x_telegram_init_data: str = Header(default="")):
    try:
        return verify_init_data(x_telegram_init_data, token())
    except (ValueError, KeyError, TypeError):
        raise HTTPException(401,"Открой Gulyai заново через Telegram")

def active_actor(user=Depends(actor),db=Depends(database)):
    if sanctioned(sanction(db,user["id"]) or {}):
        raise HTTPException(403,"Доступ ограничен администратором. Обратись в поддержку.")
    return user

def require_id(user, supplied):
    if supplied is not None and str(user["id"]) != str(supplied):
        raise HTTPException(403,"Нет доступа")

def read_user(db, chat_id):
    rows = db.table("users").select("*").eq("chat_id",str(chat_id)).limit(1).execute().data
    return rows[0] if rows else None

def get_user(db, chat_id):
    row = read_user(db, chat_id)
    if row is None:
        raise HTTPException(404,"Анкета не найдена")
    return row

def valid_text(s, max_len, title, required=False):
    s = s.strip()
    if len(s)>max_len or (required and not s):
        raise HTTPException(422,f"Проверь поле «{title}»")
    return s

def valid_activity(value):
    if value not in ACTIVITIES:
        raise HTTPException(422,"Выбери занятие")
    return value

def valid_vibe(value):
    if value not in VIBES and value != "":
        raise HTTPException(422,"Выбери настроение")
    return value

def valid_coords(lat, lon):
    try: return coordinates(lat, lon)
    except ValueError as e: raise HTTPException(422,str(e))

def now_ms(): return int(time.time()*1000)

async def telegram_send(chat_id, text, markup=None):
    if not token():
        raise RuntimeError("TELEGRAM_TOKEN is missing")
    data={"chat_id":str(chat_id),"text":text}
    if markup: data["reply_markup"]=markup
    async with httpx.AsyncClient(timeout=10) as client:
        res=await client.post(f"https://api.telegram.org/bot{token()}/sendMessage",json=data)
        if not res.is_success or not res.json().get("ok"):
            raise RuntimeError("Telegram delivery failed")
        return res.json()["result"]

def event(name, chat_id, **fields):
    # Pseudonymous event for campaign comparison in Railway logs, no names or coordinates.
    digest=hmac.new(token().encode(),f"analytics:{chat_id}".encode(),hashlib.sha256).hexdigest()[:16]
    log.info("event=%s user=%s %s",name,digest," ".join(f"{k}={v}" for k,v in fields.items()))

@asynccontextmanager
async def lifespan(app):
    worker=None
    if os.getenv("GULYAI_BACKGROUND","1") == "1" and os.getenv("SUPABASE_URL"):
        worker=asyncio.create_task(background_loop(database,telegram_send))
    try: yield
    finally:
        if worker:
            worker.cancel()
            try: await worker
            except asyncio.CancelledError: pass

app=FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware,allow_origins=[WEBAPP_URL,"http://localhost:5173"],allow_credentials=False,allow_methods=["GET","POST","OPTIONS"],allow_headers=["Content-Type","X-Telegram-Init-Data","Authorization"])

@app.exception_handler(Exception)
async def safe_error(request,exc):
    log.error("Внутренняя ошибка %s",type(exc).__name__)
    return JSONResponse(status_code=500,content={"detail":"Временная ошибка сервера. Попробуй ещё раз."})

@app.get("/")
@app.get("/health")
def health():
    return {"ok":True,"service":"gulyai-backend"}

@app.get("/health/ready")
def readiness():
    try:
        database().table("users").select("chat_id").limit(1).execute()
        return {"ok":True,"database":"connected"}
    except Exception:
        return JSONResponse(status_code=503,content={"ok":False,"database":"unavailable"})

@app.get("/api/me")
def me(user=Depends(actor),db=Depends(database)):
    row=read_user(db,user["id"])
    return {"ok":True,"profile":own_profile(row) if row and not is_expired(row) else None,"restricted":sanctioned(sanction(db,user["id"]) or {}),"telegram":{"first_name":user.get("first_name",""),"username":user.get("username","")}}

@app.get("/api/profile/{chat_id}")
def profile(chat_id:str, invite:str|None=None, user=Depends(active_actor), db=Depends(database)):
    row=get_user(db,chat_id)
    if str(user["id"])==str(chat_id): return {"ok":True,"profile":own_profile(row)}
    if chat_id in hidden_ids(db,user["id"]) or sanctioned(sanction(db,chat_id) or {}):raise HTTPException(404,"Анкета недоступна")
    permitted=False
    viewer=read_user(db,user["id"])
    if viewer and can_meet(viewer) and is_online(viewer) and is_online(row):
        try:
            a=coordinates(viewer.get("latitude"),viewer.get("longitude"))
            b=coordinates(row.get("latitude"),row.get("longitude"))
            permitted=distance(*a,*b)<=30000
        except ValueError:pass
    if invite:
        try: permitted=permitted or str(verify_invite(invite,user["id"],token()))==chat_id
        except (ValueError,TypeError): pass
    if not permitted or not can_meet(row) or is_expired(row): raise HTTPException(404,"Анкета недоступна")
    return {"ok":True,"profile":public_profile(row)}

@app.post("/api/form")
async def receive_form(name:str=Form(...),address:str=Form(...),age:int=Form(...),interests:str=Form(""),activity:str=Form(...),vibe:str=Form(""),consent:bool=Form(...),chat_id:str|None=Form(None),latitude:float|None=Form(None),longitude:float|None=Form(None),photo:UploadFile|None=File(None),user=Depends(active_actor),db=Depends(database)):
    require_id(user,chat_id)
    if not consent:raise HTTPException(422,"Подтверди правила сообщества")
    if not 18<=age<=100: raise HTTPException(422,"Gulyai для пользователей от 18 лет")
    uid=str(user["id"])
    old=read_user(db,uid)
    data={"name":valid_text(name,60,"имя",True),"address":valid_text(address,100,"город и район",True),"age":str(age),"interests":valid_text(interests,350,"интересы"),"activity":valid_activity(activity),"vibe":valid_vibe(vibe)}
    if latitude is not None or longitude is not None:
        data["latitude"],data["longitude"]=valid_coords(latitude,longitude)
    new_photo=await upload_photo(photo) if photo else None
    if new_photo: data["photo_url"]=new_photo
    if not old or is_expired(old):
        data.update(created_at=datetime.now(timezone.utc).isoformat(), status="offline",online_until=None,status_duration=None,last_online_date=None)
        if not old:data["chat_id"]=uid
        elif not new_photo:data["photo_url"]=None
    else:
        # Re-submitting an existing profile does not silently extend the promised 30-day retention.
        pass
    try:
        result=(db.table("users").update(data).eq("chat_id",uid) if old else db.table("users").insert(data)).execute()
    except Exception:
        if new_photo: remove_photo(new_photo)
        raise
    if old and "photo_url" in data and old.get("photo_url")!=data["photo_url"]: remove_photo(old.get("photo_url"))
    saved=(result.data or [get_user(db,uid)])[0]
    if not old or is_expired(old):
        event("registration",uid)
        event("consent",uid,version="2026-12")
    return {"ok":True,"profile":own_profile(saved),"photo_url":saved.get("photo_url")}

class ProfileUpdate(BaseModel):
    chat_id: str|int|None=None
    activity: str|None=None
    vibe: str|None=None
    status: str|None=None
    status_duration: int|None=None
    nearby_radius_m: int|None=None
    latitude: float|None=None
    longitude: float|None=None
    address: str|None=None
    # Legacy clients may supply these; server computes its own clock.
    online_until: int|None=None
    last_online_date: str|None=None

@app.post("/api/update-profile")
def update_profile(data:ProfileUpdate,user=Depends(active_actor),db=Depends(database)):
    uid=str(user["id"]);require_id(user,data.chat_id)
    row=get_user(db,uid);updates={}
    if is_expired(row): raise HTTPException(409,"Анкета неактивна более 30 дней. Заполни её снова.")
    if data.nearby_radius_m is not None:
        if data.nearby_radius_m not in RADII: raise HTTPException(422,"Некорректный радиус")
        updates["nearby_radius_m"]=data.nearby_radius_m
    if data.activity is not None: updates["activity"]=valid_activity(data.activity)
    if data.vibe is not None: updates["vibe"]=valid_vibe(data.vibe)
    if data.address is not None: updates["address"]=valid_text(data.address,100,"город и район",True)
    if data.latitude is not None or data.longitude is not None:
        updates["latitude"],updates["longitude"]=valid_coords(data.latitude,data.longitude)
    if data.status == "online":
        if not can_meet(row): raise HTTPException(403,"Gulyai для пользователей от 18 лет")
        if not user.get("username"): raise HTTPException(422,"Добавь имя пользователя в настройках Telegram")
        if data.status_duration not in (1,2,3): raise HTTPException(422,"Выбери 1, 2 или 3 часа")
        valid_coords(data.latitude,data.longitude)
        updates.update(status="online",online_until=now_ms()+data.status_duration*3600000,status_duration=data.status_duration,last_online_date=datetime.now(timezone.utc).date().isoformat())
    elif data.status == "offline": updates.update(status="offline",online_until=None,status_duration=None)
    elif data.status is not None: raise HTTPException(422,"Некорректный статус")
    if updates: db.table("users").update(updates).eq("chat_id",uid).execute()
    return {"ok":True,"profile":own_profile(get_user(db,uid))}

@app.post("/api/set-offline")
def set_offline(user=Depends(actor),db=Depends(database)):
    db.table("users").update({"status":"offline","online_until":None,"status_duration":None}).eq("chat_id",str(user["id"])).execute()
    return {"ok":True}

@app.post("/api/delete-profile")
def delete_profile(user=Depends(actor),db=Depends(database)):
    row=read_user(db,user["id"])
    if row:
        try:
            db.table("gulyai_plans").delete().eq("chat_id",str(user["id"])).execute()
            db.table("gulyai_blocks").delete().eq("owner",str(user["id"])).execute()
            db.table("gulyai_nearby_alerts").delete().eq("chat_id",str(user["id"])).execute()
        except Exception as exc:
            if not missing_table(exc):raise
        db.table("users").delete().eq("chat_id",str(user["id"])).execute()
        remove_photo(row.get("photo_url"))
    return {"ok":True}

@app.get("/api/people")
def people(radius:int=Query(10000),activity:str|None=None,chat_id:str|None=None,user=Depends(active_actor),db=Depends(database)):
    require_id(user,chat_id)
    if radius not in RADII: raise HTTPException(422,"Некорректный радиус")
    if activity: valid_activity(activity)
    row=get_user(db,user["id"])
    if not can_meet(row) or not is_online(row): return []
    lat,lon=valid_coords(row.get("latitude"),row.get("longitude"))
    import math
    dy=radius/111000; dx=dy/max(.01,math.cos(math.radians(lat)))
    query=db.table("users").select("chat_id,name,age,interests,activity,vibe,photo_url,address,status,online_until,latitude,longitude,created_at,last_online_date").eq("status","online").gt("online_until",now_ms()).or_(active_condition()).neq("chat_id",str(user["id"])).gte("latitude",lat-dy).lte("latitude",lat+dy)
    if -180<lon-dx and lon+dx<180: query=query.gte("longitude",lon-dx).lte("longitude",lon+dx)
    if activity: query=query.eq("activity",activity)
    # ponytail: pilot-scale candidates; use PostGIS distance and pagination for dense multi-city traffic.
    rows=query.limit(1000).execute().data
    nearby=[]
    excluded=hidden_ids(db,user["id"])|banned_ids(db,[r["chat_id"] for r in rows])
    for other in rows:
        if str(other["chat_id"]) in excluded:continue
        if not can_meet(other) or is_expired(other): continue
        try:
            p=coordinates(other.get("latitude"),other.get("longitude")); metres=distance(lat,lon,*p)
            if metres<=radius: nearby.append((metres,public_profile(other,metres)))
        except (TypeError,ValueError): continue
    return [p for _,p in sorted(nearby,key=lambda x:x[0])[:100]]

class Meet(BaseModel):
    to:str|int
    message:str=Field(default="Привет! Давай погуляем?",max_length=300)
    sender:str|int|None=Field(default=None,alias="from")

# ponytail: in-process pilot throttling, one Railway worker; durable DB limits for multiple instances.
recent={}
_support_recent={}
REPORT_REASONS=("Оскорбления или нежелательное поведение","Спам","Подозрительная анкета","Другое")
@app.post("/api/send-meet-request")
async def send_meet(data:Meet,user=Depends(active_actor),db=Depends(database)):
    uid=str(user["id"]);require_id(user,data.sender)
    target=str(data.to)
    if not target.isdigit(): raise HTTPException(422,"Некорректный получатель")
    if target==uid: raise HTTPException(422,"Выбери другого человека")
    sender=get_user(db,uid);receiver=get_user(db,target)
    if target in hidden_ids(db,uid) or sanctioned(sanction(db,target) or {}):raise HTTPException(404,"Анкета недоступна")
    if not all(can_meet(x) and is_online(x) for x in (sender,receiver)):
        raise HTTPException(409,"Кто-то уже ушёл с прогулки")
    left=valid_coords(sender.get("latitude"),sender.get("longitude")); right=valid_coords(receiver.get("latitude"),receiver.get("longitude"))
    if distance(*left,*right)>30000: raise HTTPException(422,"Этот человек слишком далеко")
    message=valid_text(data.message,300,"сообщение",True)
    now=time.monotonic()
    for k,v in list(recent.items()):
        if now-v>300: recent.pop(k,None)
    if (uid,target) in recent or sum(1 for (s,_),t in recent.items() if s==uid and now-t<60)>=5:
        raise HTTPException(429,"Подожди ответа, прежде чем отправлять новое приглашение")
    recent[(uid,target)]=now
    invite=create_invite(uid,target,token())
    try:
        await telegram_send(target,f"👋 {sender.get('name','Кто-то')} предлагает встречу!\n\n{message}",{"inline_keyboard":[[{"text":"Посмотреть анкету","web_app":{"url":f"{WEBAPP_URL}/view-profile/{uid}?invite={invite}"}}],[{"text":"✅ Согласен(-на)","callback_data":"a:"+invite},{"text":"Не сейчас","callback_data":"d:"+invite}]]})
    except Exception:
        recent.pop((uid,target),None)
        raise HTTPException(502,"Не удалось доставить приглашение. Попробуй позже.")
    event("invitation_sent",uid)
    try: await telegram_send(uid,"✅ Приглашение отправлено!")
    except Exception: pass
    return {"ok":True}

class ReportBody(BaseModel):
    target:str
    reason:str
    detail:str=Field(default="",max_length=500)
    hide:bool=True

def check_target(db,user,target):
    uid=str(user["id"])
    if not target.isdigit() or target==uid:raise HTTPException(422,"Выбери другого человека")
    return get_user(db,target)

def save_hide(db,uid,target):
    db.table("gulyai_blocks").upsert({"owner":uid,"target":target},on_conflict="owner,target").execute()

@app.post("/api/report")
async def report(data:ReportBody,user=Depends(active_actor),db=Depends(database)):
    target=check_target(db,user,data.target);uid=str(user["id"])
    if data.reason not in REPORT_REASONS:raise HTTPException(422,"Выбери причину жалобы")
    cutoff=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()
    recent_reports=db.table("gulyai_reports").select("id").eq("reporter",uid).gte("created_at",cutoff).limit(3).execute().data
    if len(recent_reports)>=3:raise HTTPException(429,"Лимит жалоб на сегодня. Можно написать в поддержку.")
    old=db.table("gulyai_reports").select("id").eq("reporter",uid).eq("target",data.target).eq("status","pending").limit(1).execute().data
    if old:raise HTTPException(409,"Эта жалоба уже ожидает проверки")
    row=db.table("gulyai_reports").insert({"reporter":uid,"target":data.target,"reason":data.reason,"detail":data.detail.strip()}).execute().data[0]
    hidden=False
    if data.hide:
        try:save_hide(db,uid,data.target);hidden=True
        except Exception:log.warning("Не удалось скрыть пользователя")
    rid=str(row["id"])
    try:
        await telegram_send(os.getenv("ADMIN_ID","987664835"),f"⚠️ Жалоба Gulyai\nID жалобы: {rid}\nОт: {uid}\nНа: {target.get('name','—')} · ID {data.target}\nПричина: {data.reason}\n{data.detail.strip() or 'Без комментария'}",report_keyboard(rid))
    except Exception:log.warning("Жалоба сохранена, уведомление админу не доставлено")
    return {"ok":True,"hidden":hidden}

def report_keyboard(rid):
    return {"inline_keyboard":[[{"text":"⚠️ Предупредить","callback_data":"rep:warned:"+rid},{"text":"Отклонить","callback_data":"rep:dismissed:"+rid}],[{"text":"Блок на 7 дней","callback_data":"rep:banned_7d:"+rid},{"text":"Навсегда","callback_data":"rep:banned_permanent:"+rid}]]}

class TargetBody(BaseModel):
    target:str

@app.post("/api/hide")
def hide_person(data:TargetBody,user=Depends(active_actor),db=Depends(database)):
    check_target(db,user,data.target);save_hide(db,str(user["id"]),data.target)
    return {"ok":True}

@app.get("/api/hidden")
def hidden_people(user=Depends(actor),db=Depends(database)):
    rows=db.table("gulyai_blocks").select("target").eq("owner",str(user["id"])).limit(100).execute().data
    result=[]
    for r in rows:
        profile=read_user(db,r["target"])
        result.append({"chat_id":str(r["target"]),"name":profile.get("name","Анкета удалена") if profile else "Анкета удалена"})
    return result

@app.post("/api/unhide")
def unhide_person(data:TargetBody,user=Depends(actor),db=Depends(database)):
    db.table("gulyai_blocks").delete().eq("owner",str(user["id"])).eq("target",data.target).execute()
    return {"ok":True}

class PlanBody(BaseModel):
    starts_at:datetime
    duration:int
    activity:str
    note:str=Field(default="",max_length=120)
    latitude:float
    longitude:float
    timezone:str=Field(default="Europe/Minsk",max_length=64)

def read_plan(db,uid):
    rows=db.table("gulyai_plans").select("*").eq("chat_id",str(uid)).gt("ends_at",datetime.now(timezone.utc).isoformat()).limit(1).execute().data
    return rows[0] if rows else None

def plan_public(row):
    return {k:row.get(k) for k in ("chat_id","starts_at","ends_at","activity","note","timezone")}

@app.get("/api/plans/me")
def my_plan(user=Depends(active_actor),db=Depends(database)):
    row=read_plan(db,user["id"])
    return {"ok":True,"plan":plan_public(row) if row else None}

@app.post("/api/plans")
def make_plan(data:PlanBody,user=Depends(active_actor),db=Depends(database)):
    profile=get_user(db,user["id"])
    if not can_meet(profile) or is_expired(profile):raise HTTPException(422,"Заполни действующую анкету")
    if not user.get("username"):raise HTTPException(422,"Добавь имя пользователя в Telegram")
    now=datetime.now(timezone.utc)
    if not data.starts_at.tzinfo:raise HTTPException(422,"Укажи дату со временем")
    start=data.starts_at.astimezone(timezone.utc)
    if not now+timedelta(minutes=5)<=start<=now+timedelta(days=7):raise HTTPException(422,"Выбери время от 5 минут до 7 дней вперёд")
    if data.duration not in (1,2,3):raise HTTPException(422,"Выбери от 1 до 3 часов")
    try:ZoneInfo(data.timezone)
    except (ZoneInfoNotFoundError,ValueError):raise HTTPException(422,"Некорректный часовой пояс")
    lat,lon=valid_coords(data.latitude,data.longitude)
    row={"chat_id":str(user["id"]),"starts_at":start.isoformat(),"ends_at":(start+timedelta(hours=data.duration)).isoformat(),"activity":valid_activity(data.activity),"note":valid_text(data.note,120,"место встречи"),"latitude":lat,"longitude":lon,"timezone":data.timezone,"reminder_sent":False}
    db.table("gulyai_plans").upsert(row,on_conflict="chat_id").execute()
    return {"ok":True,"plan":plan_public(row)}

@app.post("/api/plans/cancel")
def cancel_plan(user=Depends(actor),db=Depends(database)):
    db.table("gulyai_plans").delete().eq("chat_id",str(user["id"])).execute()
    return {"ok":True}

@app.get("/api/plans/people")
def planned_people(radius:int=5000,activity:str|None=None,user=Depends(active_actor),db=Depends(database)):
    uid=str(user["id"]);own=read_plan(db,uid)
    if not own:return []
    if radius not in RADII:raise HTTPException(422,"Некорректный радиус")
    if activity:valid_activity(activity)
    lat,lon=valid_coords(own["latitude"],own["longitude"])
    import math
    dy=radius/111000; dx=dy/max(.01,math.cos(math.radians(lat)))
    query=db.table("gulyai_plans").select("*").neq("chat_id",uid).lt("starts_at",own["ends_at"]).gt("ends_at",own["starts_at"]).gt("ends_at",datetime.now(timezone.utc).isoformat()).gte("latitude",lat-dy).lte("latitude",lat+dy)
    if -180<lon-dx and lon+dx<180:query=query.gte("longitude",lon-dx).lte("longitude",lon+dx)
    if activity:query=query.eq("activity",activity)
    rows=query.limit(1000).execute().data
    excluded=hidden_ids(db,uid)|banned_ids(db,[r["chat_id"] for r in rows])
    found=[]
    for plan in rows:
        if str(plan["chat_id"]) in excluded:continue
        metres=distance(lat,lon,*valid_coords(plan["latitude"],plan["longitude"]))
        if metres<=radius:found.append((metres,plan))
    found.sort(key=lambda x:x[0])
    ids=[r["chat_id"] for _,r in found[:100]]
    profiles={str(r["chat_id"]):r for r in db.table("users").select("*").in_("chat_id",ids).execute().data} if ids else {}
    return [{**public_profile(profiles[str(plan["chat_id"])],metres),"activity":plan["activity"],"plan":plan_public(plan)} for metres,plan in found[:100] if str(plan["chat_id"]) in profiles and can_meet(profiles[str(plan["chat_id"])]) and not is_expired(profiles[str(plan["chat_id"])])]

@app.post("/api/plans/invite")
async def invite_planned(data:Meet,user=Depends(active_actor),db=Depends(database)):
    uid=str(user["id"]);target=str(data.to);require_id(user,data.sender)
    receiver=check_target(db,user,target);sender=get_user(db,uid)
    if target in hidden_ids(db,uid) or sanctioned(sanction(db,target) or {}):raise HTTPException(404,"Анкета недоступна")
    if not all(can_meet(r) and not is_expired(r) for r in (sender,receiver)):raise HTTPException(409,"Анкета недоступна")
    a=read_plan(db,uid);b=read_plan(db,target)
    if not a or not b:raise HTTPException(409,"Планы уже не совпадают")
    def dt(row,k):return datetime.fromisoformat(row[k].replace("Z","+00:00"))
    start=max(dt(a,"starts_at"),dt(b,"starts_at"),datetime.now(timezone.utc))
    if start>=min(dt(a,"ends_at"),dt(b,"ends_at")):raise HTTPException(409,"Планы уже не совпадают")
    if distance(*valid_coords(a["latitude"],a["longitude"]),*valid_coords(b["latitude"],b["longitude"]))>30000:raise HTTPException(422,"Слишком далеко")
    message=valid_text(data.message,300,"сообщение",True)
    now=time.monotonic()
    for k,v in list(recent.items()):
        if now-v>300:recent.pop(k,None)
    if (uid,target) in recent or sum(1 for (s,_),t in recent.items() if s==uid and now-t<60)>=5:raise HTTPException(429,"Подожди ответа")
    recent[(uid,target)]=now
    invite=create_invite(uid,target,token())
    local=start.astimezone(ZoneInfo(b["timezone"]))
    try:
        await telegram_send(target,f"🗓️ {sender.get('name','Кто-то')} предлагает запланированную встречу!\n{local.strftime('%d.%m в %H:%M')} · {a['activity']}\n\n{message}",{"inline_keyboard":[[{"text":"Посмотреть анкету","web_app":{"url":f"{WEBAPP_URL}/view-profile/{uid}?invite={invite}"}}],[{"text":"✅ Согласен(-на)","callback_data":"a:"+invite},{"text":"Не сейчас","callback_data":"d:"+invite}]]})
    except Exception:
        recent.pop((uid,target),None);raise HTTPException(502,"Не удалось отправить приглашение")
    try:await telegram_send(uid,"✅ Приглашение на запланированную прогулку отправлено!")
    except Exception:pass
    return {"ok":True}

class SupportMessage(BaseModel):
    message: str=Field(min_length=1,max_length=1200)

@app.post("/api/support")
async def support_message(data:SupportMessage,user=Depends(actor)):
    uid=str(user["id"])
    message=valid_text(data.message,1200,"вопрос",True)
    now=time.monotonic()
    for k,v in list(_support_recent.items()):
        if now-v>300:_support_recent.pop(k,None)
    if uid in _support_recent:
        raise HTTPException(429,"Вопрос уже отправлен недавно. Подожди ответа.")
    _support_recent[uid]=now
    name=str(user.get("first_name") or "Пользователь").replace("\n"," ").replace("\r"," ")[:80]
    admin_id=os.getenv("ADMIN_ID","987664835")
    try:
        await telegram_send(admin_id,f"Запрос Gulyai\nID: {uid}\nПользователь: {name}\n\n{message}")
    except Exception:
        _support_recent.pop(uid,None)
        raise HTTPException(502,"Не удалось отправить вопрос. Попробуй позже.")
    return {"ok":True}

@app.get("/api/stats")
def stats(user=Depends(actor),db=Depends(database)):
    result=db.table("users").select("chat_id",count="exact").or_(active_condition()).limit(1).execute()
    total=None
    try:
        rows=db.table("gulyai_metrics").select("value").eq("name","profiles_created_min").limit(1).execute().data
        if rows: total=int(rows[0]["value"])
    except Exception:pass  # current Railway schema still works without optional migration
    return {"count":result.count,"total_created_min":total}

# Existing optional broadcast endpoint. Refuse all calls unless secret configured.
class Broadcast(BaseModel):
    message:str=Field(min_length=1,max_length=3000)

@app.post("/api/text")
async def broadcast(data:Broadcast,authorization:str=Header(default=""),db=Depends(database)):
    secret=os.getenv("BROADCAST_SECRET")
    if not secret or not hmac.compare_digest(authorization,f"Bearer {secret}"): raise HTTPException(403,"Forbidden")
    success=0;offset=0
    while True:
        rows=db.table("users").select("chat_id").range(offset,offset+499).execute().data
        for row in rows:
            try: await telegram_send(row["chat_id"],data.message);success+=1
            except Exception: pass
            await asyncio.sleep(.04)
        if len(rows)<500:break
        offset+=500
    return {"ok":True,"sent":success}
