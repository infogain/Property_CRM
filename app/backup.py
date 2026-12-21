"""Backups: a complete copy of the data as one JSON file, pushed to Dropbox once a day.

Dropbox access uses an app you create in the Dropbox App Console with "App folder" access, so GAIN can only
write inside its own folder (Dropbox > Apps > your app name) and can see nothing else in the account.
"""
import base64
import datetime as dt
import hashlib
import json
import os
import urllib.parse
import urllib.request
from decimal import Decimal

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from sqlalchemy import text

from . import services as sv
from .models import db

FORMAT = "gain-backup-1"
SKIP_TABLES = {"user"}  # sign-in details never go into a backup file
SECRET_PREFIX = "secret:"
TOKEN_KEY = SECRET_PREFIX + "dropbox_refresh"


# ---------------------------------------------------------------- the backup file

def _plain(v):
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    return v


def build_backup():
    tables = {}
    for table in db.metadata.sorted_tables:
        if table.name in SKIP_TABLES:
            continue
        rows = [{k: _plain(v) for k, v in row.items()} for row in db.session.execute(table.select()).mappings()]
        if table.name == "setting":
            rows = [r for r in rows if not r["key"].startswith(SECRET_PREFIX)]
        tables[table.name] = rows
    return {"format": FORMAT, "created_at": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z", "tables": tables}


def backup_bytes():
    return json.dumps(build_backup(), separators=(",", ":")).encode("utf-8")


def restore_backup(payload):
    """Load a backup into an empty system. Refuses if any units, tenancies or charges already exist."""
    if payload.get("format") != FORMAT:
        raise ValueError("This is not a GAIN backup file.")
    for name in ("unit", "tenancy", "charge", "payment"):
        if db.session.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar():
            raise ValueError("A backup can only be restored into an empty system, and this one already holds data.")
    counts = {}
    for table in db.metadata.sorted_tables:
        rows = payload["tables"].get(table.name) or []
        if table.name in SKIP_TABLES or not rows:
            continue
        if table.name == "setting":
            db.session.execute(table.delete().where(~table.c.key.like(SECRET_PREFIX + "%")))
        clean = []
        for r in rows:
            item = {}
            for col in table.columns:
                v = r.get(col.name)
                if v is not None:
                    kind = col.type.python_type
                    if kind is dt.date:
                        v = dt.date.fromisoformat(v[:10])
                    elif kind is dt.datetime:
                        v = dt.datetime.fromisoformat(v)
                    elif kind is Decimal:
                        v = Decimal(str(v))
                item[col.name] = v
            clean.append(item)
        db.session.execute(table.insert(), clean)
        counts[table.name] = len(clean)
        if db.engine.dialect.name == "postgresql" and "id" in table.c:
            db.session.execute(text(f"SELECT setval(pg_get_serial_sequence('\"{table.name}\"', 'id'), (SELECT COALESCE(MAX(id), 1) FROM \"{table.name}\"))"))
    sv.audit("backup restored", ", ".join(f"{k}: {v}" for k, v in counts.items()))
    return counts


# ---------------------------------------------------------------- Dropbox

def dropbox_keys():
    return os.environ.get("DROPBOX_APP_KEY"), os.environ.get("DROPBOX_APP_SECRET")


def dropbox_ready():
    return all(dropbox_keys())


def _fernet():
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(current_app.config["SECRET_KEY"].encode()).digest()))


def _refresh_token():
    stored = sv.get_setting(TOKEN_KEY)
    if not stored:
        return None
    try:
        return _fernet().decrypt(stored.encode()).decode()
    except InvalidToken:
        return None


def dropbox_connected():
    return dropbox_ready() and _refresh_token() is not None


def _post(url, data=None, headers=None, body=None):
    """One place for outbound calls so tests can replace it."""
    payload = body if body is not None else urllib.parse.urlencode(data or {}).encode()
    req = urllib.request.Request(url, data=payload, headers=headers or {}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode() or "{}")


def authorize_url(redirect_uri, state):
    key, _ = dropbox_keys()
    return "https://www.dropbox.com/oauth2/authorize?" + urllib.parse.urlencode(
        {"client_id": key, "response_type": "code", "token_access_type": "offline", "redirect_uri": redirect_uri, "state": state})


def finish_connect(code, redirect_uri):
    key, secret = dropbox_keys()
    out = _post("https://api.dropboxapi.com/oauth2/token", {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "client_id": key, "client_secret": secret})
    if not out.get("refresh_token"):
        raise ValueError("Dropbox did not return a long-lived token.")
    sv.set_setting(TOKEN_KEY, _fernet().encrypt(out["refresh_token"].encode()).decode())
    sv.audit("Dropbox connected for backups")


def disconnect():
    sv.set_setting(TOKEN_KEY, "")
    sv.audit("Dropbox disconnected")


def run_backup(on=None):
    """Write today's backup into the app's Dropbox folder. Re-running on the same day replaces that day's file."""
    on = on or sv.today()
    token = _refresh_token()
    if not dropbox_ready() or not token:
        raise ValueError("Dropbox is not connected.")
    key, secret = dropbox_keys()
    access = _post("https://api.dropboxapi.com/oauth2/token", {"grant_type": "refresh_token", "refresh_token": token, "client_id": key, "client_secret": secret})["access_token"]
    name = f"/GAIN-backup-{on.isoformat()}.json"
    data = backup_bytes()
    _post("https://content.dropboxapi.com/2/files/upload", body=data, headers={
        "Authorization": f"Bearer {access}", "Content-Type": "application/octet-stream",
        "Dropbox-API-Arg": json.dumps({"path": name, "mode": "overwrite", "mute": True})})
    sv.set_setting("last_backup", dt.datetime.utcnow().isoformat(timespec="seconds"))
    sv.set_setting("last_backup_day", on.isoformat())
    sv.set_setting("backup_error", "")
    sv.audit("backup saved to Dropbox", f"{name.lstrip('/')} ({len(data) // 1024} KB)")
    return name.lstrip("/"), len(data)


def daily_backup_if_due():
    """Called on the first signed-in request of the day. A failure is recorded and shown in Settings; it never blocks the page."""
    if not dropbox_connected() or sv.get_setting("last_backup_day") == sv.today().isoformat():
        return
    try:
        run_backup()
    except Exception as e:  # noqa: BLE001 - any failure must not take the site down
        db.session.rollback()
        sv.set_setting("backup_error", f"{dt.datetime.utcnow().isoformat(timespec='seconds')}: {type(e).__name__}: {e}"[:500])
    db.session.commit()
