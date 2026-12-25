import math
import time
from datetime import datetime, timezone, timedelta

ACTIVITIES = ("Прогулка", "Кофе", "С собакой", "Пробежка")
VIBES = ("Просто пройтись", "Поговорить", "Хочу активности")
RADII = (500, 1000, 2000, 5000, 10000, 30000)

def coordinates(lat, lon):
    if lat is None or lon is None or not math.isfinite(lat) or not math.isfinite(lon) or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise ValueError("Разреши доступ к геолокации")
    return lat, lon

def distance(lat1, lon1, lat2, lon2):
    a,b,c,d = map(math.radians, (lat1,lon1,lat2,lon2))
    h = math.sin((c-a)/2)**2 + math.cos(a)*math.cos(c)*math.sin((d-b)/2)**2
    return 6371000*2*math.asin(min(1, math.sqrt(max(0,h))))

def expires_at(row):
    try:
        created=datetime.fromisoformat(str(row.get("created_at")).replace("Z","+00:00"))
        if created.tzinfo is None: created=created.replace(tzinfo=timezone.utc)
        last_online=row.get("last_online_date")
        if last_online:
            # Existing schema stores local activity as a UTC calendar date; retain the entire last day.
            try:
                active=datetime.fromisoformat(str(last_online)[:10]).replace(tzinfo=timezone.utc)+timedelta(days=1)
                created=max(created,active)
            except (ValueError,TypeError): pass
        return created+timedelta(days=30)
    except (ValueError,TypeError):
        return None

def active_condition(now=None):
    cutoff=(now or datetime.now(timezone.utc))-timedelta(days=30)
    return f"created_at.gte.{cutoff.isoformat()},last_online_date.gte.{cutoff.date().isoformat()}"

def expired_condition(now):
    cutoff=now-timedelta(days=30)
    return cutoff.isoformat(),f"last_online_date.is.null,last_online_date.lt.{cutoff.date().isoformat()}"

def is_expired(row, now=None):
    expiry=expires_at(row)
    return bool(expiry and expiry <= (now or datetime.now(timezone.utc)))

def is_online(row, now=None):
    now = int(time.time()*1000) if now is None else now
    try:
        return not is_expired(row, datetime.fromtimestamp(now/1000,tz=timezone.utc)) and row.get("status") == "online" and int(row.get("online_until") or 0) > now
    except (TypeError, ValueError):
        return False

def can_meet(row):
    try: return int(row.get("age",0)) >= 18
    except (ValueError, TypeError): return False

def public_profile(row, metres=None):
    # Intentionally never return exact coordinates, street, private status timestamps or raw DB fields.
    return {
        "chat_id": str(row["chat_id"]), "name": row.get("name",""),
        "age": row.get("age"), "interests": row.get("interests") or "",
        "activity": row.get("activity") or "Прогулка", "vibe": row.get("vibe") or "",
        "photo_url": row.get("photo_url"),
        "address": (row.get("address") or "").split(",")[0].strip(),
        "status": "online" if is_online(row) else "offline",
        **({"distance_m": max(500, math.ceil(metres/500)*500)} if metres is not None else {})
    }

def own_profile(row):
    return {**public_profile(row), "address": (row.get("address") or "").strip(),
        "online_until":row.get("online_until"), "status_duration":row.get("status_duration"),
        "nearby_radius_m":row.get("nearby_radius_m") or 5000,
        "expires_at":expires_at(row).isoformat() if expires_at(row) else None}
