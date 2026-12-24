"""Telegram Mini App authentication; no trust in client-supplied user IDs."""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

def verify_init_data(raw, token, now=None, max_age=86400):
    if not raw or not token or len(raw)>16384:
        raise ValueError("Требуется вход через Telegram")
    parts = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
    data = dict(parts)
    if len(data) != len(parts):
        raise ValueError("Некорректная подпись")
    received = data.pop("hash", "")
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    check = "\n".join(f"{k}={v}" for k,v in sorted(data.items()))
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(received, expected):
        raise ValueError("Некорректная подпись")
    now = time.time() if now is None else now
    age = now - int(data["auth_date"])
    if not -60 <= age <= max_age:
        raise ValueError("Сессия истекла. Открой приложение заново")
    user = json.loads(data["user"])
    if not isinstance(user,dict) or not isinstance(user.get("id"), int) or isinstance(user["id"], bool) or user["id"] <= 0:
        raise ValueError("Некорректный пользователь")
    return user
