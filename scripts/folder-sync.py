"""Synchronize only membership of a Telegram dialog folder. No message contents persisted."""
import argparse
import asyncio
import getpass
import json
import os
import time
import urllib.request
import urllib.error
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

def peer_id(peer):
    if isinstance(peer, (types.InputPeerUser, types.InputPeerChat, types.InputPeerChannel)):
        return utils.get_peer_id(peer)
    return None


def eligible(entity, owner_id):
    if isinstance(entity, types.User):
        return not entity.bot and not entity.deleted and entity.id != owner_id
    if isinstance(entity, types.Chat):
        return not entity.deactivated and not entity.left and not entity.migrated_to
    return isinstance(entity, types.Channel) and entity.megagroup and not entity.left


def name_for(entity):
    username = getattr(entity, "username", None)
    return utils.get_display_name(entity).strip() or ("@" + username if username else "")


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
    excluded = {peer_id(p) for p in getattr(f, "exclude_peers", [])}
    explicit = {peer_id(p): p for p in [*getattr(f, "pinned_peers", []), *getattr(f, "include_peers", [])] if peer_id(p) is not None}
    entities = {}
    for key, peer in explicit.items():
        if key in excluded:
            continue
        u = await client.get_entity(peer)
        if eligible(u, me.id):
            entities[utils.get_peer_id(u)] = u
    if getattr(f, "contacts", False) or getattr(f, "non_contacts", False) or getattr(f, "groups", False):
        # getDialogs returns last-message objects as protocol metadata; only user and dialog attributes are used.
        async for d in client.iter_dialogs():
            u = d.entity
            if not eligible(u, me.id):
                continue
            key = utils.get_peer_id(u)
            if key in excluded or key in explicit:
                continue
            if isinstance(u, types.User):
                if u.contact and not getattr(f, "contacts", False):
                    continue
                if not u.contact and not getattr(f, "non_contacts", False):
                    continue
            elif not getattr(f, "groups", False):
                continue
            if getattr(f, "exclude_archived", False) and d.archived:
                continue
            if getattr(f, "exclude_read", False) and not (d.unread_count or getattr(d.dialog, "unread_mark", False)):
                continue
            if getattr(f, "exclude_muted", False) and muted(d):
                continue
            entities[utils.get_peer_id(u)] = u
    members = []
    for key, user in sorted(entities.items()):
        name = name_for(user)
        if not name:
            raise RuntimeError("Не удалось получить имя одного клиента. Синхронизация отменена.")
        members.append({"id": str(key), "name": name})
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
        print("Подключено. Личных чатов и групп в папке:", len(data["members"]))
    finally:
        await client.disconnect()

def post_snapshot(settings, data):
    url = settings["FOLDER_SYNC_URL"]
    if not url.startswith("https://") or not url.endswith("/folder-sync"):
        raise RuntimeError("Неверный HTTPS адрес синхронизации.")
    req = urllib.request.Request(url, data=json.dumps(data, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + settings["FOLDER_SYNC_SECRET"], "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "SMM-Assist-FolderSync/0.3.1"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        raw = exc.read(2048)
        try:
            code = json.loads(raw).get("error")
        except (ValueError, AttributeError):
            code = "edge_response" if b"cloudflare" in raw.lower() else "non_json_response"
        if code not in {"forbidden", "not_found", "invalid_snapshot", "invalid_member", "folder_changed_or_stale", "size", "invalid", "edge_response", "non_json_response"}:
            code = "other_response"
        raise RuntimeError(f"Sync API HTTP {exc.code}: {code}") from None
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
            print("Личных чатов и групп:", len(data["members"]))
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
