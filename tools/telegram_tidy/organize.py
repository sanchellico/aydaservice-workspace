#!/usr/bin/env python3
"""
Раскладка диалогов Telegram по папкам (chat folders) через Telethon.

Один раз: python organize.py login  (код + при 2FA — пароль облачного пароля)
Потом:     python organize.py apply   (по умолчанию ДОБАВЛЯЕТ чаты к вашим папкам)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml
from telethon import TelegramClient, utils
from telethon.tl.functions.account import UpdateNotifySettingsRequest
from telethon.tl.functions.contacts import GetContactsRequest
from telethon.tl.functions.messages import GetDialogFiltersRequest, UpdateDialogFilterRequest
from telethon.tl.types import (
    DialogFilter,
    InputDialogPeer,
    InputNotifyPeer,
    InputPeerNotifySettings,
    TextWithEntities,
)

ROOT = Path(__file__).resolve().parent
RULES_PATH = ROOT / "rules.yaml"
DATA_DIR = ROOT / "data"
SESSION_DIR = ROOT / ".session"
SESSION_NAME = "telegram_tidy"
OVERRIDES_PATH = ROOT / "overrides.json"

API_ID = int(os.environ.get("TELEGRAM_API_ID", "30002618"))
API_HASH = os.environ.get(
    "TELEGRAM_API_HASH", "c51c73ce98cfa1355b19ef9c0eb6bac0"
)


@dataclass
class ChatInfo:
    dialog_id: int
    title: str
    username: str
    kind: str
    peer: object
    is_contact: bool = False
    folder: str | None = None


def load_rules() -> dict:
    with RULES_PATH.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_overrides() -> dict[str, str]:
    if not OVERRIDES_PATH.exists():
        return {}
    return json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))


def haystack(chat: ChatInfo) -> str:
    u = f" @{chat.username}" if chat.username else ""
    return f"{chat.title}{u}".lower()


def protected_titles(rules: dict) -> set[str]:
    return {t.strip().lower() for t in rules.get("protected_titles") or []}


def work_patterns_match(text: str, rules: dict) -> bool:
    for pat in rules["folders"]["work"].get("patterns", []):
        if re.search(pat, text, re.I):
            return True
    return False


def classify(chat: ChatInfo, rules: dict, overrides: dict[str, str]) -> str | None:
    oid = str(chat.dialog_id)
    if oid in overrides:
        return overrides[oid]
    text = haystack(chat)
    skip_keys = {"work", "dinpin", "personal"}
    for folder_key in rules["priority"]:
        if folder_key in skip_keys:
            continue
        folder = rules["folders"][folder_key]
        for pat in folder.get("patterns", []):
            if re.search(pat, text, re.I):
                return folder_key
    if work_patterns_match(text, rules):
        return "dinpin" if chat.kind == "user" else "work"
    if chat.kind == "user":
        personal_cfg = rules["folders"].get("personal") or {}
        if personal_cfg.get("contacts_only") and not chat.is_contact:
            return None
        return "personal"
    return None


def client() -> TelegramClient:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    session = str(SESSION_DIR / SESSION_NAME)
    return TelegramClient(session, API_ID, API_HASH)


def titles_for_cfg(cfg: dict) -> list[str]:
    out = [cfg["title"].strip().lower()]
    for a in cfg.get("title_aliases") or []:
        out.append(str(a).strip().lower())
    return out


def filter_title_str(f: DialogFilter) -> str:
    t = f.title
    if hasattr(t, "text"):
        return str(t.text).strip()
    return str(t).strip()


def index_existing_filters(filters: list) -> dict[str, DialogFilter]:
    by_title: dict[str, DialogFilter] = {}
    for f in filters or []:
        if isinstance(f, DialogFilter):
            by_title[filter_title_str(f).lower()] = f
    return by_title


def pick_filter_id(
    cfg: dict,
    by_title: dict[str, DialogFilter],
    taken: set[int],
    protected: set[str],
) -> tuple[int, DialogFilter | None]:
    for t in titles_for_cfg(cfg):
        if t in protected:
            continue
        if t in by_title:
            old = by_title[t]
            if filter_title_str(old).lower() in protected:
                continue
            return int(old.id), old
    preferred = cfg.get("filter_id")
    if preferred is not None and int(preferred) not in taken:
        return int(preferred), by_title.get(cfg["title"].strip().lower())
    for fid in range(2, 32):
        if fid not in taken:
            return fid, None
    raise RuntimeError("Нет свободного id для новой папки (лимит Telegram ~10 папок)")


async def cmd_login() -> None:
    c = client()
    await c.start()
    me = await c.get_me()
    print(f"OK: {me.first_name} (@{me.username or '—'})")
    await c.disconnect()


async def load_contact_user_ids(c: TelegramClient) -> set[int]:
    ids: set[int] = set()
    try:
        res = await c(GetContactsRequest(hash=0))
        for u in res.users:
            if not getattr(u, "bot", False):
                ids.add(int(u.id))
    except Exception:
        pass
    return ids


async def fetch_chats() -> list[ChatInfo]:
    c = client()
    await c.connect()
    if not await c.is_user_authorized():
        print("Сессии нет. Запустите: python organize.py login", file=sys.stderr)
        await c.disconnect()
        sys.exit(1)

    me = await c.get_me()
    contact_ids = await load_contact_user_ids(c)
    out: list[ChatInfo] = []
    async for d in c.iter_dialogs():
        ent = d.entity
        username = getattr(ent, "username", None) or ""
        if getattr(ent, "bot", False):
            kind = "bot"
        elif d.is_user:
            kind = "user"
        elif d.is_group:
            kind = "group"
        elif d.is_channel:
            kind = "channel"
        else:
            kind = "other"
        uid = getattr(ent, "id", None)
        is_contact = bool(
            uid
            and int(uid) in contact_ids
            or getattr(ent, "contact", False)
            or getattr(ent, "mutual_contact", False)
        )
        if me and uid and int(uid) == int(me.id):
            is_contact = False
        out.append(
            ChatInfo(
                dialog_id=utils.get_peer_id(ent),
                title=(d.title or d.name or "?").strip(),
                username=username,
                kind=kind,
                peer=ent,
                is_contact=is_contact,
            )
        )
    await c.disconnect()
    return out


async def cmd_export_missing() -> None:
    rules = load_rules()
    overrides = load_overrides()
    chats = await fetch_chats()
    c = client()
    await c.connect()
    res = await c(GetDialogFiltersRequest())
    by_key: dict[str, DialogFilter] = {}
    for folder_key in rules["priority"]:
        cfg = rules["folders"][folder_key]
        if cfg.get("auto_fill") is False:
            continue
        fid, old = pick_filter_id(cfg, index_existing_filters(res.filters), set(), protected_titles(rules))
        if old:
            by_key[folder_key] = old
    await c.disconnect()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for folder_key in rules["priority"]:
        cfg = rules["folders"][folder_key]
        if cfg.get("auto_fill") is False:
            continue
        in_folder: set[int] = set()
        old = by_key.get(folder_key)
        if old:
            c2 = client()
            await c2.connect()
            for idp in old.include_peers or []:
                try:
                    in_folder.add(utils.get_peer_id(await c2.get_entity(idp.peer)))
                except Exception:
                    pass
            await c2.disconnect()
        missing = []
        for chat in chats:
            if classify(chat, rules, overrides) != folder_key:
                continue
            if chat.dialog_id in in_folder:
                continue
            line = chat.title
            if chat.username:
                line += f" @{chat.username}"
            missing.append(line)
        path = DATA_DIR / f"missing_{folder_key}.txt"
        path.write_text("\n".join(sorted(missing, key=str.lower)), encoding="utf-8")
        print(f"{cfg['title']}: {len(missing)} → {path}")


async def cmd_list_folders() -> None:
    c = client()
    await c.connect()
    if not await c.is_user_authorized():
        print("Сначала: python organize.py login", file=sys.stderr)
        sys.exit(1)
    res = await c(GetDialogFiltersRequest())
    print("Текущие папки в аккаунте:")
    for f in res.filters or []:
        if isinstance(f, DialogFilter):
            n = len(f.include_peers or [])
            print(f"  id={f.id}  «{filter_title_str(f)}»  ({n} чатов в include_peers)")
    await c.disconnect()


async def cmd_audit() -> None:
    rules = load_rules()
    overrides = load_overrides()
    chats = await fetch_chats()
    buckets: dict[str, list[ChatInfo]] = {k: [] for k in rules["folders"]}
    buckets["(без папки)"] = []

    for chat in chats:
        folder = classify(chat, rules, overrides)
        chat.folder = folder
        if folder:
            buckets[folder].append(chat)
        else:
            buckets["(без папки)"].append(chat)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = []
    for chat in chats:
        payload.append(
            {
                "id": chat.dialog_id,
                "title": chat.title,
                "username": chat.username,
                "kind": chat.kind,
                "folder": chat.folder,
            }
        )
    (DATA_DIR / "audit.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"Всего диалогов: {len(chats)}\n")
    for key in [*rules["priority"], "(без папки)"]:
        items = buckets.get(key, [])
        if not items:
            continue
        label = rules["folders"][key]["title"] if key in rules["folders"] else key
        print(f"=== {label} ({len(items)}) ===")
        for ch in sorted(items, key=lambda x: x.title.lower())[:40]:
            extra = f" @{ch.username}" if ch.username else ""
            print(f"  • {ch.title}{extra} [{ch.kind}]")
        if len(items) > 40:
            print(f"  … ещё {len(items) - 40}")
        print()
    print(f"Полный список: {DATA_DIR / 'audit.json'}")
    print("Правки вручную: overrides.json  {\"<id>\": \"work\"|\"prices\"|…}")


async def sanitize_peer_rows(c: TelegramClient, rows: list) -> list:
    ok: list = []
    for idp in rows or []:
        try:
            await c.get_entity(idp.peer)
            ok.append(idp)
        except Exception:
            continue
    return ok


async def build_include_peers(
    c: TelegramClient,
    entities: list,
    old: DialogFilter | None,
    merge: bool,
) -> list[InputDialogPeer]:
    seen: set[int] = set()
    out: list[InputDialogPeer] = []

    async def add_entity(ent) -> None:
        try:
            pid = utils.get_peer_id(ent)
            if pid in seen:
                return
            seen.add(pid)
            inp = await c.get_input_entity(ent)
            out.append(InputDialogPeer(peer=inp))
        except Exception:
            return

    if merge and old:
        for idp in old.include_peers or []:
            try:
                ent = await c.get_entity(idp.peer)
                await add_entity(ent)
            except Exception:
                pass

    for ent in entities:
        await add_entity(ent)
    return out


def filter_shell(
    filter_id: int,
    cfg: dict,
    old: DialogFilter | None,
    merge: bool,
    include_peers: list,
    pinned: list,
    exclude: list,
    *,
    contacts: bool | None = None,
    groups: bool | None = None,
    broadcasts: bool | None = None,
    bots: bool | None = None,
) -> DialogFilter:
    if merge and old and old.title is not None:
        title = old.title
    else:
        title = TextWithEntities(text=cfg["title"], entities=[])
    emoticon = (old.emoticon if (merge and old and old.emoticon) else None) or cfg.get("emoticon") or None
    color = getattr(old, "color", None) if (merge and old) else None
    return DialogFilter(
        id=filter_id,
        title=title,
        emoticon=emoticon,
        color=color,
        pinned_peers=pinned,
        include_peers=include_peers,
        exclude_peers=exclude,
        contacts=bool(contacts) if contacts is not None else False,
        non_contacts=False,
        groups=bool(groups) if groups is not None else False,
        broadcasts=bool(broadcasts) if broadcasts is not None else False,
        bots=bool(bots) if bots is not None else False,
        exclude_muted=bool(old.exclude_muted) if (merge and old) else False,
        exclude_read=bool(old.exclude_read) if (merge and old) else False,
        exclude_archived=bool(old.exclude_archived) if (merge and old) else False,
        title_noanimate=bool(old.title_noanimate) if (merge and old) else False,
    )


async def commit_filter(c: TelegramClient, filter_id: int, filt: DialogFilter) -> bool:
    try:
        await c(UpdateDialogFilterRequest(id=filter_id, filter=filt))
        return True
    except Exception:
        return False


async def apply_personal_contacts_filter(
    c: TelegramClient,
    filter_id: int,
    cfg: dict,
    old: DialogFilter | None,
    merge: bool,
    exclude_entities: list,
) -> tuple[DialogFilter, bool]:
    """Personal: все контакты (флаг contacts), без групп/каналов; рабочие лички в exclude."""
    pinned = list(old.pinned_peers or []) if (merge and old) else []
    include_peers = list(old.include_peers or []) if (merge and old) else []
    exclude_peers = await sanitize_peer_rows(c, list(old.exclude_peers or [])) if (merge and old) else []
    seen: set[int] = set()
    for idp in exclude_peers:
        try:
            seen.add(utils.get_peer_id(await c.get_entity(idp.peer)))
        except Exception:
            pass
    def build_filt(excl: list) -> DialogFilter:
        return filter_shell(
            filter_id,
            cfg,
            old,
            merge,
            include_peers,
            pinned,
            excl,
            contacts=True,
            groups=False,
            broadcasts=False,
            bots=False,
        )

    for ent in exclude_entities:
        try:
            pid = utils.get_peer_id(ent)
            if pid in seen:
                continue
            inp = await c.get_input_entity(ent)
            trial = exclude_peers + [InputDialogPeer(peer=inp)]
            if await commit_filter(c, filter_id, build_filt(trial)):
                exclude_peers = trial
                seen.add(pid)
        except Exception:
            continue
    filt = build_filt(exclude_peers)
    ok = await commit_filter(c, filter_id, filt)
    return filt, ok


async def upsert_filter(
    c: TelegramClient,
    filter_id: int,
    cfg: dict,
    entities: list,
    old: DialogFilter | None,
    merge: bool,
) -> tuple[DialogFilter, int]:
    """Собирает папку; по одному добавляет чаты, чтобы Telegram не отклонил весь список."""
    max_peers = int(cfg.get("max_peers") or 100)
    pinned = await sanitize_peer_rows(c, list(old.pinned_peers or [])) if (merge and old) else []
    exclude = await sanitize_peer_rows(c, list(old.exclude_peers or [])) if (merge and old) else []

    working = list(old.include_peers or []) if (merge and old) else []
    if merge and old:
        seed = filter_shell(filter_id, cfg, old, merge, working, pinned, exclude)
        if not await commit_filter(c, filter_id, seed):
            working = []

    added = 0
    seen: set[int] = set()
    for idp in working:
        try:
            seen.add(utils.get_peer_id(await c.get_entity(idp.peer)))
        except Exception:
            continue

    for ent in entities:
        if len(working) >= max_peers:
            break
        try:
            pid = utils.get_peer_id(ent)
            if pid in seen:
                continue
            inp = await c.get_input_entity(ent)
            trial = working + [InputDialogPeer(peer=inp)]
            filt = filter_shell(filter_id, cfg, old, merge, trial, pinned, exclude)
            if await commit_filter(c, filter_id, filt):
                working = trial
                seen.add(pid)
                added += 1
        except Exception:
            continue

    filt = filter_shell(filter_id, cfg, old, merge, working, pinned, exclude)
    return filt, added


async def cmd_apply(dry_run: bool, mute_noise: bool, merge: bool) -> None:
    rules = load_rules()
    overrides = load_overrides()
    chats = await fetch_chats()
    by_folder: dict[str, list[ChatInfo]] = {k: [] for k in rules["folders"]}

    for chat in chats:
        folder = classify(chat, rules, overrides)
        if folder:
            by_folder[folder].append(chat)

    c = client()
    await c.connect()
    if not await c.is_user_authorized():
        print("Сначала: python organize.py login", file=sys.stderr)
        await c.disconnect()
        sys.exit(1)

    res = await c(GetDialogFiltersRequest())
    protected = protected_titles(rules)
    existing = [
        f
        for f in (res.filters or [])
        if isinstance(f, DialogFilter) and filter_title_str(f).lower() not in protected
    ]
    by_title = index_existing_filters(existing)
    all_filters = [f for f in (res.filters or []) if isinstance(f, DialogFilter)]
    taken = {int(f.id) for f in all_filters}

    mode = "добавление к существующим" if merge else "замена списка чатов в папке"
    print(f"Режим: {mode}")
    if protected:
        print(f"Не трогаем: {', '.join(sorted(protected))}\n")

    for folder_key in rules["priority"]:
        cfg = rules["folders"][folder_key]
        if cfg.get("auto_fill") is False:
            print(f"«{cfg['title']}»: пропуск (auto_fill=false, папка только вручную)")
            continue
        if folder_key == "personal" and cfg.get("contacts_filter"):
            fid, old = pick_filter_id(cfg, by_title, taken, protected)
            taken.add(fid)
            title_show = filter_title_str(old) if old else cfg["title"]
            work_exclude = [ch.peer for ch in by_folder["dinpin"]]
            if dry_run:
                print(
                    f"«{title_show}»: все контакты (кроме ~{len(work_exclude)} в DinPin), id={fid}"
                )
                continue
            filt, ok = await apply_personal_contacts_filter(
                c, fid, cfg, old, merge, work_exclude
            )
            if ok:
                print(
                    f"«{title_show}»: OK — вкладка «контакты», "
                    f"исключено {len(filt.exclude_peers)} чатов (рабочие → DinPin)"
                )
            else:
                print(f"«{title_show}»: ошибка API")
            continue
        ents = [ch.peer for ch in by_folder[folder_key]]
        fid, old = pick_filter_id(cfg, by_title, taken, protected)
        taken.add(fid)
        title_show = filter_title_str(old) if old else cfg["title"]
        print(
            f"«{title_show}»: +{len(ents)} новых по правилам "
            f"(id={fid}, всего в папке будет ~{len(old.include_peers or []) + len(ents) if merge and old else len(ents)})"
        )
        if dry_run:
            continue
        if not ents and not (merge and old):
            continue
        filt, added = await upsert_filter(c, fid, cfg, ents, old, merge)
        if not filt.include_peers:
            print("  пропуск: нет валидных чатов для API")
            continue
        print(f"  OK: +{added} чатов, всего {len(filt.include_peers)} в папке")

    if mute_noise and not dry_run:
        noise = by_folder.get("noise", [])
        for ch in noise:
            inp = await c.get_input_entity(ch.peer)
            await c(
                UpdateNotifySettingsRequest(
                    peer=InputNotifyPeer(peer=inp),
                    settings=InputPeerNotifySettings(mute_until=2**31 - 1),
                )
            )
        if noise:
            print(f"Заглушены уведомления: {len(noise)} чатов в «Шум»")

    await c.disconnect()
    if dry_run:
        print("\nDry-run: папки не менялись. Уберите --dry-run для применения.")
    else:
        print("\nГотово. Telegram Desktop подхватит папки через несколько секунд.")
        print("Чаты, которые уже лежали в папке вручную, сохранены (режим merge).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram: папки чатов")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("login", help="Войти (код из Telegram, при 2FA — облачный пароль)")
    sub.add_parser("audit", help="Показать раскладку и сохранить audit.json")
    sub.add_parser("folders", help="Список папок, уже созданных в аккаунте")
    sub.add_parser(
        "export-missing",
        help="Файлы data/missing_<папка>.txt — чаты для ручного переноса в Desktop",
    )
    ap = sub.add_parser("apply", help="Обновить папки")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mute-noise", action="store_true", help="Mute для папки Шум")
    ap.add_argument(
        "--no-merge",
        action="store_true",
        help="Не добавлять к старым чатам в папке, а заменить список (осторожно)",
    )

    args = parser.parse_args()
    if args.cmd == "login":
        asyncio.run(cmd_login())
    elif args.cmd == "audit":
        asyncio.run(cmd_audit())
    elif args.cmd == "folders":
        asyncio.run(cmd_list_folders())
    elif args.cmd == "export-missing":
        asyncio.run(cmd_export_missing())
    elif args.cmd == "apply":
        asyncio.run(cmd_apply(args.dry_run, args.mute_noise, not args.no_merge))


if __name__ == "__main__":
    main()