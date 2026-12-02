#!/usr/bin/env python3
"""Сверка контактов Telegram с вашей телефонной книгой (vCard / CSV)."""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.functions.contacts import DeleteContactsRequest, GetContactsRequest, ImportContactsRequest
from telethon.tl.types import InputPhoneContact

from organize import DATA_DIR, client

PHONE_DIGITS = re.compile(r"\d")


def digits_only(raw: str) -> str:
    d = PHONE_DIGITS.sub("", raw or "")
    if len(d) == 11 and d.startswith("8"):
        return "7" + d[1:]
    if len(d) == 10 and d[0] == "9":
        return "7" + d
    return d


def phones_from_vcf(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    found: set[str] = set()
    for line in text.splitlines():
        if line.upper().startswith("TEL"):
            part = line.split(":", 1)[-1]
            d = digits_only(part)
            if len(d) >= 10:
                found.add(d)
    return found


def phones_from_csv(path: Path) -> set[str]:
    found: set[str] = set()
    with path.open(encoding="utf-8", errors="ignore") as f:
        reader = csv.reader(f)
        for row in reader:
            for cell in row:
                d = digits_only(cell)
                if len(d) >= 10:
                    found.add(d)
    return found


def load_reference(path: Path) -> set[str]:
    low = path.suffix.lower()
    if low in (".vcf", ".vcard"):
        return phones_from_vcf(path)
    if low == ".csv":
        return phones_from_csv(path)
    raise SystemExit(f"Формат не поддерживается: {path.suffix} (нужен .vcf или .csv)")


async def fetch_telegram_contacts(c: TelegramClient) -> list[dict]:
    res = await c(GetContactsRequest(hash=0))
    by_id = {u.id: u for u in res.users}
    out = []
    for contact in res.contacts:
        u = by_id.get(contact.user_id)
        if not u or getattr(u, "bot", False):
            continue
        phone = digits_only(getattr(u, "phone", None) or "")
        out.append(
            {
                "id": u.id,
                "first_name": getattr(u, "first_name", "") or "",
                "last_name": getattr(u, "last_name", "") or "",
                "username": getattr(u, "username", "") or "",
                "phone": phone,
                "mutual": bool(contact.mutual),
            }
        )
    return out


def write_contacts_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "name", "username", "phone", "mutual"])
        for r in rows:
            name = f"{r['first_name']} {r['last_name']}".strip()
            w.writerow([r["id"], name, r.get("username", ""), r.get("phone", ""), r.get("mutual", "")])


def write_contacts_vcf(path: Path, rows: list[dict]) -> None:
    blocks: list[str] = []
    for r in rows:
        name = f"{r['first_name']} {r['last_name']}".strip() or f"tg-{r['id']}"
        lines = ["BEGIN:VCARD", "VERSION:3.0", f"FN:{name}"]
        if r.get("username"):
            lines.append(f"X-SOCIALPROFILE;type=telegram:https://t.me/{r['username']}")
        phone = r.get("phone") or ""
        if phone:
            lines.append(f"TEL;TYPE=CELL:+{phone}")
        lines.append("END:VCARD")
        blocks.append("\n".join(lines))
    path.write_text("\n".join(blocks), encoding="utf-8")


async def cmd_export() -> None:
    c = client()
    await c.connect()
    rows = await fetch_telegram_contacts(c)
    await c.disconnect()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "telegram_contacts.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Контактов в Telegram: {len(rows)} → {path}")


async def cmd_diff(ref_path: Path) -> None:
    ref = load_reference(ref_path)
    print(f"Номеров в вашей книге: {len(ref)}")
    c = client()
    await c.connect()
    tg = await fetch_telegram_contacts(c)
    await c.disconnect()

    known: list[dict] = []
    unknown: list[dict] = []
    no_phone: list[dict] = []
    for row in tg:
        if not row["phone"]:
            no_phone.append(row)
            continue
        # совпадение по последним 10 цифрам (разные форматы +7)
        tail = row["phone"][-10:]
        if any(p.endswith(tail) or tail in p for p in ref):
            known.append(row)
        else:
            unknown.append(row)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    unk_path = DATA_DIR / "contacts_unknown.json"
    unk_path.write_text(json.dumps(unknown, ensure_ascii=False, indent=2), encoding="utf-8")
    nop_path = DATA_DIR / "contacts_no_phone.json"
    nop_path.write_text(json.dumps(no_phone, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Совпало с книгой: {len(known)}")
    print(f"Лишние в Telegram (не в книге): {len(unknown)} → {unk_path}")
    print(f"Без номера в TG (проверьте вручную): {len(no_phone)} → {nop_path}")
    if unknown:
        print("\nПримеры лишних:")
        for u in unknown[:15]:
            name = f"{u['first_name']} {u['last_name']}".strip()
            print(f"  • {name}  +{u['phone']}  id={u['id']}")


async def cmd_import_ref(ref_path: Path) -> None:
    """Залить номера из книги в Telegram (обновит привязку контактов)."""
    ref = load_reference(ref_path)
    c = client()
    await c.connect()
    batch: list[InputPhoneContact] = []
    n = 0
    for i, phone in enumerate(sorted(ref)):
        batch.append(
            InputPhoneContact(
                client_id=i,
                phone="+" + phone if not phone.startswith("+") else phone,
                first_name="",
                last_name="",
            )
        )
        if len(batch) >= 400:
            await c(ImportContactsRequest(batch))
            n += len(batch)
            batch = []
    if batch:
        await c(ImportContactsRequest(batch))
        n += len(batch)
    await c.disconnect()
    print(f"Импортировано номеров в Telegram: {n}")


async def cmd_backup_for_ex() -> None:
    """Всё, что сейчас в TG (до чистки) — отдать бывшей."""
    c = client()
    await c.connect()
    rows = await fetch_telegram_contacts(c)
    await c.disconnect()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = DATA_DIR / "for_ex_telegram_contacts.csv"
    vcf_path = DATA_DIR / "for_ex_telegram_contacts.vcf"
    json_path = DATA_DIR / "for_ex_telegram_contacts.json"
    write_contacts_csv(csv_path, rows)
    write_contacts_vcf(vcf_path, rows)
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    with_phone = sum(1 for r in rows if r.get("phone"))
    print(f"Сохранено {len(rows)} контактов (с номером: {with_phone})")
    print(f"  CSV (удобно в Excel): {csv_path}")
    print(f"  vCard (импорт в телефон): {vcf_path}")
    print("Передайте ей один из файлов, затем — reset-to-book со своей книгой.")


async def cmd_reset_to_book(ref_path: Path, dry_run: bool) -> None:
    """Удалить все контакты TG и загрузить только вашу книгу с iPhone."""
    ref_phones = load_reference(ref_path)
    c = client()
    await c.connect()
    rows = await fetch_telegram_contacts(c)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    write_contacts_csv(DATA_DIR / "backup_before_reset.csv", rows)
    write_contacts_vcf(DATA_DIR / "backup_before_reset.vcf", rows)
    if not dry_run:
        print(f"Бэкап (на всякий): backup_before_reset.csv / .vcf")

    entities = []
    for row in rows:
        try:
            entities.append(await c.get_entity(row["id"]))
        except Exception:
            pass

    print(f"Сейчас в Telegram: {len(entities)} контактов")
    print(f"В вашей книге (файл): {len(ref_phones)} номеров")
    if dry_run:
        print("[dry-run] Шаги: 1) backup 2) удалить все 3) импорт книги")
        await c.disconnect()
        return

    deleted = 0
    for i in range(0, len(entities), 100):
        chunk = entities[i : i + 100]
        await c(DeleteContactsRequest(id=chunk))
        deleted += len(chunk)
    print(f"Удалено из TG: {deleted}")

  # import from vcf with names
    entries = parse_vcf_entries(ref_path) if ref_path.suffix.lower() in (".vcf", ".vcard") else []
    batch: list[InputPhoneContact] = []
    n = 0
    for i, entry in enumerate(entries or [{"phone": p, "first_name": "", "last_name": ""} for p in sorted(ref_phones)]):
        phone = entry["phone"]
        batch.append(
            InputPhoneContact(
                client_id=i,
                phone="+" + phone if not phone.startswith("+") else phone,
                first_name=entry.get("first_name", "")[:100],
                last_name=entry.get("last_name", "")[:100],
            )
        )
        if len(batch) >= 400:
            await c(ImportContactsRequest(batch))
            n += len(batch)
            batch = []
    if batch:
        await c(ImportContactsRequest(batch))
        n += len(batch)
    await c.disconnect()
    print(f"Импортировано номеров: {n}")
    print("Перезапустите Telegram Desktop. Уведомления о «регистрации» должны стихнуть.")
    print("Telegram: снова можно включить синхронизацию только со СВОЕГО Apple ID.")


def parse_vcf_entries(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    entries: list[dict] = []
    current: dict = {}
    for line in text.splitlines():
        if line.strip() == "BEGIN:VCARD":
            current = {}
            continue
        if line.strip() == "END:VCARD":
            if current.get("phone"):
                entries.append(current)
            current = {}
            continue
        if line.upper().startswith("FN:"):
            parts = line.split(":", 1)[-1].strip().split(None, 1)
            current["first_name"] = parts[0] if parts else ""
            current["last_name"] = parts[1] if len(parts) > 1 else ""
        if line.upper().startswith("TEL"):
            d = digits_only(line.split(":", 1)[-1])
            if len(d) >= 10:
                current["phone"] = d
    return entries


async def cmd_delete_unknown(ref_path: Path, dry_run: bool) -> None:
    ref = load_reference(ref_path)
    c = client()
    await c.connect()
    tg = await fetch_telegram_contacts(c)
    to_delete = []
    for row in tg:
        if not row["phone"]:
            continue
        tail = row["phone"][-10:]
        if not any(p.endswith(tail) or tail in p for p in ref):
            to_delete.append(row)

    print(f"К удалению из контактов TG: {len(to_delete)}")
    if dry_run:
        for u in to_delete[:20]:
            print(f"  [dry-run] {u['first_name']} +{u['phone']} id={u['id']}")
        if len(to_delete) > 20:
            print(f"  … ещё {len(to_delete) - 20}")
        await c.disconnect()
        return

    deleted = 0
    chunk = []
    for row in to_delete:
        ent = await c.get_entity(row["id"])
        chunk.append(ent)
        if len(chunk) >= 100:
            await c(DeleteContactsRequest(id=chunk))
            deleted += len(chunk)
            chunk = []
    if chunk:
        await c(DeleteContactsRequest(id=chunk))
        deleted += len(chunk)
    await c.disconnect()
    print(f"Удалено: {deleted}")


def main() -> None:
    p = argparse.ArgumentParser(description="Контакты Telegram ↔ телефонная книга")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("export", help="Выгрузить контакты TG в data/telegram_contacts.json")

    d = sub.add_parser("diff", help="Сравнить с .vcf/.csv")
    d.add_argument("reference", type=Path, help="real_contacts.vcf или .csv")

    im = sub.add_parser("import", help="Импорт номеров из книги в Telegram")
    im.add_argument("reference", type=Path)

    rm = sub.add_parser("delete-unknown", help="Удалить из TG контакты, которых нет в книге")
    rm.add_argument("reference", type=Path)
    rm.add_argument("--dry-run", action="store_true")

    sub.add_parser(
        "backup-for-ex",
        help="Сохранить текущий список TG для передачи бывшей (CSV + vCard)",
    )

    rs = sub.add_parser(
        "reset-to-book",
        help="Удалить ВСЕ контакты в TG и импортировать только вашу книгу",
    )
    rs.add_argument("reference", type=Path)
    rs.add_argument("--dry-run", action="store_true")

    args = p.parse_args()
    import asyncio

    if args.cmd == "export":
        asyncio.run(cmd_export())
    elif args.cmd == "diff":
        asyncio.run(cmd_diff(args.reference))
    elif args.cmd == "import":
        asyncio.run(cmd_import_ref(args.reference))
    elif args.cmd == "delete-unknown":
        asyncio.run(cmd_delete_unknown(args.reference, args.dry_run))
    elif args.cmd == "backup-for-ex":
        asyncio.run(cmd_backup_for_ex())
    elif args.cmd == "reset-to-book":
        asyncio.run(cmd_reset_to_book(args.reference, args.dry_run))


if __name__ == "__main__":
    main()