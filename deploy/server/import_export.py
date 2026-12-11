"""Импорт экспорта чата WhatsApp («Экспорт чата» с телефона) в базу моста.

Использование (мост должен быть остановлен):
  sudo -u whatsapp /opt/whatsapp-mcp/app/whatsapp-mcp-server/.venv/bin/python -I \
      /opt/whatsapp-mcp/deploy/import_export.py <папка_экспорта> <jid_чата> <имя_контакта> \
      --me-name Иван --me-number 79991234567 [--tz +05:00] [--dry-run]

- Сообщения от --me-name пишутся как свои (is_from_me=1, sender=--me-number).
- Вложения копируются туда, где их ищет /api/download, поэтому download_media
  и view_media отдают их без обращения к WhatsApp.
- Повторный запуск безопасен: id сообщений детерминированы, дубликаты пропускаются.
"""
import argparse
import hashlib
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

STORE = "/opt/whatsapp-mcp/app/whatsapp-bridge/store"
LINE_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4}), (\d{1,2}):(\d{2}) - (.*)$")
ATTACH_RE = re.compile(r"^‎?(.+?) \((?:файл добавлен|file attached)\)$")
OMITTED = {"<Без медиафайлов>", "<Media omitted>"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
AUDIO_EXT = {".opus", ".ogg", ".m4a", ".mp3", ".aac"}
VIDEO_EXT = {".mp4", ".3gp", ".mov"}
# Расширение файла в хранилище моста (mediaDownloadStorePaths в main.go).
STORE_EXT = {"image": ".jpg", "video": ".mp4", "audio": ".ogg", "document": ""}


def parse_tz(value):
    m = re.fullmatch(r"([+-])(\d{2}):(\d{2})", value)
    if not m:
        raise SystemExit(f"--tz: ожидается вид +05:00, получено {value!r}")
    sign = 1 if m.group(1) == "+" else -1
    return timezone(sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3))))


def media_type_for(filename):
    ext = os.path.splitext(filename)[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in VIDEO_EXT:
        return "video"
    return "document"


def parse(path, senders, tz):
    msgs = []
    with open(path, encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.rstrip("\n")
            m = LINE_RE.match(line)
            if m:
                dd, mm, yyyy, hh, mi, rest = m.groups()
                ts = datetime(int(yyyy), int(mm), int(dd), int(hh), int(mi), tzinfo=tz)
                sender = next((s for s in senders if rest.startswith(s + ": ") or rest == s + ":"), None)
                if sender is None:
                    msgs.append(None)  # системное сообщение — пропускаем вместе с продолжением
                    continue
                msgs.append({"ts": ts, "sender": sender, "lines": [rest[len(sender) + 1 :].lstrip(" ")]})
            elif msgs and msgs[-1] is not None:
                msgs[-1]["lines"].append(line)
    return [m for m in msgs if m is not None]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("export_dir")
    ap.add_argument("chat_jid")
    ap.add_argument("contact_name")
    ap.add_argument("--me-name", required=True)
    ap.add_argument("--me-number", required=True)
    ap.add_argument("--tz", default="+05:00")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    tz = parse_tz(a.tz)
    contact_number = a.chat_jid.split("@", 1)[0]
    txts = [f for f in os.listdir(a.export_dir) if f.endswith(".txt")]
    if len(txts) != 1:
        raise SystemExit(f"в {a.export_dir} должен быть ровно один .txt, найдено: {txts}")
    msgs = parse(os.path.join(a.export_dir, txts[0]), [a.me_name, a.contact_name], tz)

    rows, copies, missing = [], [], []
    per_minute = {}
    for i, msg in enumerate(msgs):
        # В экспорте точность до минуты: раскладываем по секундам, чтобы сохранить порядок.
        sec = per_minute.get(msg["ts"], 0)
        per_minute[msg["ts"]] = sec + 1
        ts = msg["ts"] + timedelta(seconds=min(sec, 59))

        lines = msg["lines"]
        media_type = filename = None
        am = ATTACH_RE.match(lines[0])
        if am:
            filename = am.group(1)
            media_type = media_type_for(filename)
            body = "\n".join(lines[1:])
        elif lines[0] in OMITTED:
            body = "\n".join(["[медиафайл не вошёл в экспорт]"] + lines[1:])
        else:
            body = "\n".join(lines)
        body = body.strip()
        if not body and not media_type:
            continue  # пустые строки экспорта (удалённые/служебные сообщения)

        from_me = msg["sender"] == a.me_name
        key = f"{a.chat_jid}|{i}|{ts.isoformat()}|{msg['sender']}|{body}|{filename}"
        msg_id = "IMPORT" + hashlib.sha1(key.encode()).hexdigest()[:24].upper()
        rows.append(
            (
                msg_id,
                a.chat_jid,
                a.me_number if from_me else contact_number,
                body,
                ts.strftime("%Y-%m-%d %H:%M:%S") + ts.strftime("%z")[:3] + ":" + ts.strftime("%z")[3:],
                1 if from_me else 0,
                media_type,
                filename,
            )
        )
        if media_type:
            src = os.path.join(a.export_dir, filename)
            if os.path.isfile(src):
                dst_name = f"{media_type}_{ts.strftime('%Y%m%d_%H%M%S')}_{msg_id}{STORE_EXT[media_type]}"
                copies.append((src, os.path.join(STORE, a.chat_jid.replace(":", "_"), dst_name)))
            else:
                missing.append(filename)

    mine = sum(r[5] for r in rows)
    print(f"сообщений: {len(rows)} (мои: {mine}, контакта: {len(rows) - mine}); "
          f"вложений: {len(copies)}, нет в архиве: {len(missing)}")
    print(f"период: {rows[0][4]} — {rows[-1][4]}")
    if missing:
        print("нет файлов:", ", ".join(missing))
    if a.dry_run:
        for r in rows[:3] + rows[-3:]:
            print(" ", r[4], "me" if r[5] else "them", r[6] or "", (r[3] or "")[:60].replace("\n", " | "))
        return

    db = sqlite3.connect(os.path.join(STORE, "messages.db"))
    with db:
        db.execute(
            "INSERT INTO chats (jid, name, last_message_time) VALUES (?, ?, ?) "
            "ON CONFLICT(jid) DO UPDATE SET name = COALESCE(chats.name, excluded.name), "
            "last_message_time = MAX(COALESCE(chats.last_message_time, ''), excluded.last_message_time)",
            (a.chat_jid, a.contact_name, rows[-1][4]),
        )
        before = db.total_changes
        db.executemany(
            # url/file_length не NULL: мост читает их в string/uint64 и на NULL падает.
            "INSERT OR IGNORE INTO messages (id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename, url, file_length) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 0)",
            rows,
        )
        inserted = db.total_changes - before
    db.close()

    for src, dst in copies:
        os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
        if not os.path.exists(dst):
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o600)
    print(f"записано новых сообщений: {inserted}, файлы скопированы в {os.path.dirname(copies[0][1]) if copies else '-'}")


if __name__ == "__main__":
    sys.exit(main())
