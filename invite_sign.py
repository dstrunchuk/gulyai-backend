"""Compact, recipient-bound Telegram callback token (~55 bytes)."""
import hashlib
import hmac
import time
import secrets

def create_invite(sender, recipient, key, now=None):
    now = int(time.time() if now is None else now)
    payload = f"{int(sender):x}.{int(recipient):x}.{now:x}.{secrets.token_hex(2)}"
    sig = hmac.new(key.encode(), ("invite:"+payload).encode(), hashlib.sha256).hexdigest()[:16]
    token = f"{payload}.{sig}"
    if len(("a:"+token).encode()) > 64:
        raise ValueError("Слишком длинный идентификатор")
    return token

def verify_invite(token, recipient, key, now=None):
    now = int(time.time() if now is None else now)
    sender, target, stamp, nonce, sig = token.split(".")
    payload = ".".join((sender,target,stamp,nonce))
    expected = hmac.new(key.encode(), ("invite:"+payload).encode(), hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(sig, expected) or int(target,16) != int(recipient):
        raise ValueError("Приглашение недействительно")
    if not -60 <= now-int(stamp, 16) <= 3600:
        raise ValueError("Приглашение истекло")
    return int(sender,16)
