"""Synchronize only membership of a Telegram dialog folder. No message contents persisted."""
import argparse
import asyncio
import getpass
import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient, functions, types, utils
from telethon.sessions import StringSession

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".env.folder-sync.json"
FOLDER = "СММ"

def folder_title(folder):
    title = getattr(folder, "title", "")
    return getattr(title, "text", title)

def private_peer_id(peer):
    if isinstance(peer, types.InputPeerUser):
        return peer.user_id
    return None

def personal(entity, owner_id):
    return isinstance(entity, types.User) and not entity.bot and not entity.deleted and entity.id != owner_id

def name_for(entity):
    return utils.get_display_name(entity).strip() or ("@" + entity.username if entity.username else "")

def muted(dialog):
    until = getattr(getattr(dialog.dialog, "notify_settings", None), "mute_until", None)
    if isinstance(until, datetime):
        return until.timestamp() > time.time()
    return isinstance(until, int) and until > time.time()

async def snapshot(client):
    me = await client.get_me()
    result = await client(functions.messages.GetDialogFiltersRequest())
    filters = getattr(result, "filters", result)
    matches = [f for f in filters if folder_title(f) == FOLDER]
    if len(matches) != 1:
        raise RuntimeError("Папка СММ не найдена или неоднозначна. Данные не изменены.")
    f = matches[0]
    excluded = {private_peer_id(p) for p in getattr(f, "exclude_peers", [])}
    explicit = {private_peer_id(p): p for p in [*getattr(f, "pinned_peers", []), *getattr(f, "include_peers", [])] if private_peer_id(p) is not None}
    entities = {}
    for peer_id, peer in explicit.items():
        if peer_id in excluded:
            continue
        u = await client.get_entity(peer)
        if personal(u, me.id):
            entities[u.id] = u
    if getattr(f, "contacts", False) or getattr(f, "non_contacts", False):
        # getDialogs returns last-message objects as protocol metadata; only user and dialog attributes are used.
        async for d in client.iter_dialogs():
            u = d.entity
            if not personal(u, me.id) or u.id in excluded or u.id in explicit:
                continue
            if u.contact and not getattr(f, "contacts", False):
                continue
            if not u.contact and not getattr(f, "non_contacts", False):
                continue
            if getattr(f, "exclude_archived", False) and d.archived:
                continue
            if getattr(f, "exclude_read", False) and not (d.unread_count or getattr(d.dialog, "unread_mark", False)):
                continue
            if getattr(f, "exclude_muted", False) and muted(d):
                continue
            entities[u.id] = u
    members = []
    for user in sorted(entities.values(), key=lambda e: e.id):
        name = name_for(user)
        if not name:
            raise RuntimeError("Не удалось получить имя одного клиента. Синхронизация отменена.")
        members.append({"id": str(user.id), "name": name})
    return {"owner_id": str(me.id), "folder_id": f.id, "name": FOLDER,
            "synced_at": int(time.time()), "members": members}

def load_config():
    values = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    for key in ["TG_API_ID", "TG_API_HASH", "TG_SESSION", "FOLDER_SYNC_URL", "FOLDER_SYNC_SECRET"]:
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values

async def login(settings):
    # Only the user enters the code and optional Telegram 2FA password.
    api_id = int(settings.get("TG_API_ID") or input("Telegram API ID: ").strip())
    api_hash = settings.get("TG_API_HASH") or getpass.getpass("Telegram API hash: ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash, receive_updates=False)
    try:
        await client.start(phone=lambda: input("Номер телефона аккаунта Нюта: ").strip(),
                           code_callback=lambda: getpass.getpass("Код Telegram: ").strip(),
                           password=lambda: getpass.getpass("Облачный пароль Telegram (если включён): "))
        data = await snapshot(client)
        settings.update(TG_API_ID=str(api_id), TG_API_HASH=api_hash, TG_SESSION=client.session.save())
        # Local-only credentials; never print them.
        CONFIG.write_text(json.dumps(settings), encoding="utf-8")
        print("Подключено. Личных чатов в папке:", len(data["members"]))
    finally:
        await client.disconnect()

def post_snapshot(settings, data):
    url = settings["FOLDER_SYNC_URL"]
    if not url.startswith("https://") or not url.endswith("/folder-sync"):
        raise RuntimeError("Неверный HTTPS адрес синхронизации.")
    req = urllib.request.Request(url, data=json.dumps(data, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + settings["FOLDER_SYNC_SECRET"], "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=25) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError("Сервер не подтвердил синхронизацию.")
    print("Синхронизация:", {k:result[k] for k in ("active","added","removed")})

async def run(settings, preview):
    client = TelegramClient(StringSession(settings["TG_SESSION"]), int(settings["TG_API_ID"]),
                            settings["TG_API_HASH"], receive_updates=False)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Сессия Telegram истекла, требуется авторизация владельца.")
        data=await snapshot(client)
        if preview:
            print("Личных чатов:", len(data["members"]))
        else:
            post_snapshot(settings,data)
    finally:
        await client.disconnect()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--login", action="store_true")
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    settings=load_config()
    asyncio.run(login(settings) if args.login else run(settings,args.preview))

if __name__ == "__main__":
    main()
