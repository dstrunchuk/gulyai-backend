"""Server-side moderation & personal visibility. Only missing tables permit legacy fallback."""
from datetime import datetime,timezone

def missing_table(exc):
    return str(getattr(exc,"code","")) in ("PGRST205","42P01")

def sanctioned(row,now=None):
    if row.get("permanent"):return True
    try:
        until=datetime.fromisoformat(str(row.get("blocked_until")).replace("Z","+00:00"))
        if until.tzinfo is None:until=until.replace(tzinfo=timezone.utc)
        return until>(now or datetime.now(timezone.utc))
    except (ValueError,TypeError):return False

def sanction(db,uid):
    try:
        rows=db.table("gulyai_moderation").select("chat_id,permanent,blocked_until,warning_count").eq("chat_id",str(uid)).limit(1).execute().data
        return rows[0] if rows else None
    except Exception as exc:
        if missing_table(exc):return None
        raise

def hidden_ids(db,uid):
    uid=str(uid)
    try:
        rows=db.table("gulyai_blocks").select("owner,target").or_(f"owner.eq.{uid},target.eq.{uid}").execute().data
        return {str(r["target"]) if str(r["owner"])==uid else str(r["owner"]) for r in rows}
    except Exception as exc:
        if missing_table(exc):return set()
        raise

def banned_ids(db,ids):
    ids=list(set(str(x) for x in ids));result=set()
    for i in range(0,len(ids),100):
        try:
            rows=db.table("gulyai_moderation").select("chat_id,permanent,blocked_until").in_("chat_id",ids[i:i+100]).execute().data
            result.update(str(r["chat_id"]) for r in rows if sanctioned(r))
        except Exception as exc:
            if missing_table(exc):return set()
            raise
    return result
