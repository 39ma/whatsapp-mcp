"""Сторож автоответчика: запускается таймером systemd раз в минуту.

Без ИИ и без токенов проверяет в messages.db последнее сообщение в чате
контакта. Claude запускается, только если одновременно:
  - последнее сообщение в чате от контакта (владелец ещё не ответил);
  - с него прошло не меньше DELAY_MIN минут, но не больше MAX_AGE_H часов;
  - это сообщение ещё не разбиралось.
Агент (claude -p) видит только два чата (контакт и владелец), может только
читать их и отправлять сообщения; к каждому сообщению сервер добавляет SEND_PREFIX.

Настройки: /opt/whatsapp-mcp/assistant/config.env, база знаний — knowledge.md там же.
Журнал: /opt/whatsapp-mcp/assistant/agent.log.
Разовый запуск без проверки задержки: assistant_watch.py --force
"""
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta

ROOT = "/opt/whatsapp-mcp"
DIR = f"{ROOT}/assistant"
CONFIG = f"{DIR}/config.env"
STATE = f"{DIR}/state.json"
LOG = f"{DIR}/agent.log"
MESSAGES_DB = f"{ROOT}/app/whatsapp-bridge/store/messages.db"
PYTHON = f"{ROOT}/app/whatsapp-mcp-server/.venv/bin/python"
MAIN = f"{ROOT}/app/whatsapp-mcp-server/main.py"
CLAUDE = f"{ROOT}/.bin/claude"
TOOLS = ["list_messages", "get_message_context", "send_message"]


def read_env(path):
    env = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            env[k.strip()] = v
    return env


def log(text):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {text}\n")


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def last_message(chat_jid):
    db = sqlite3.connect(f"file:{MESSAGES_DB}?mode=ro", uri=True, timeout=10)
    try:
        return db.execute(
            "SELECT id, timestamp, is_from_me FROM messages WHERE chat_jid = ? "
            "AND COALESCE(media_type, '') != 'reaction' ORDER BY timestamp DESC LIMIT 1",
            (chat_jid,),
        ).fetchone()
    finally:
        db.close()


def run_agent(cfg, minutes_waiting):
    bridge = read_env(f"{ROOT}/.env")
    mcp = {
        "mcpServers": {
            "whatsapp": {
                "command": PYTHON,
                "args": [MAIN],
                "env": {
                    "WHATSAPP_DB_PATH": bridge["WHATSAPP_DB_PATH"],
                    "WHATSMEOW_DB_PATH": bridge["WHATSMEOW_DB_PATH"],
                    "WHATSAPP_API_URL": bridge["WHATSAPP_API_URL"],
                    "WHATSAPP_ALLOWED_JIDS": f"{cfg['CONTACT_JID']}, {cfg['OWNER_JID']}",
                    "WHATSAPP_ENABLED_TOOLS": ",".join(TOOLS),
                    "WHATSAPP_SEND_PREFIX": cfg["SEND_PREFIX"],
                    "WHATSAPP_DRY_RUN": cfg.get("DRY_RUN", "true"),
                },
            }
        }
    }
    with open(f"{DIR}/mcp.json", "w") as f:
        json.dump(mcp, f, ensure_ascii=False, indent=1)

    with open(f"{ROOT}/deploy/assistant-prompt.md", encoding="utf-8") as f:
        prompt = f.read()
    for key in ("OWNER_NAME", "CONTACT_NAME", "CONTACT_JID", "OWNER_JID", "DELAY_MIN"):
        prompt = prompt.replace("{" + key + "}", cfg[key])
    try:
        with open(f"{DIR}/knowledge.md", encoding="utf-8") as f:
            prompt += "\n# База знаний\n\n" + f.read()
    except OSError:
        pass
    with open(f"{DIR}/system-prompt.md", "w", encoding="utf-8") as f:
        f.write(prompt)

    env = {
        "HOME": ROOT,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TZ": os.environ.get("TZ", "Asia/Almaty"),
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    token_file = f"{DIR}/oauth-token"
    if os.path.exists(token_file):
        with open(token_file) as f:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = f.read().strip()

    workdir = f"{DIR}/workdir"
    os.makedirs(workdir, exist_ok=True)
    now = datetime.now().astimezone().isoformat(timespec="minutes")
    cmd = [
        CLAUDE, "-p",
        f"Текущее время: {now}. {cfg['CONTACT_NAME']} ждёт ответа {minutes_waiting} мин. "
        "Выполни один проход по инструкции.",
        "--system-prompt-file", f"{DIR}/system-prompt.md",
        "--strict-mcp-config", "--mcp-config", f"{DIR}/mcp.json",
        "--tools", "",
        "--allowedTools", ",".join(f"mcp__whatsapp__{t}" for t in TOOLS),
        "--permission-mode", "dontAsk",
        "--max-turns", "15",
        "--output-format", "text",
    ]
    if cfg.get("MODEL"):
        cmd += ["--model", cfg["MODEL"]]
    try:
        p = subprocess.run(cmd, cwd=workdir, env=env, capture_output=True, text=True, timeout=600)
        out, rc = (p.stdout + p.stderr).strip(), p.returncode
    except subprocess.TimeoutExpired:
        out, rc = "таймаут 10 минут", 124
    log(f"агент завершился с кодом {rc}:\n{out}\n")
    return rc


def main():
    os.umask(0o077)
    force = "--force" in sys.argv
    lock = open(f"{DIR}/run.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # прошлый запуск ещё идёт

    cfg = read_env(CONFIG)
    if cfg.get("ENABLED", "true").lower() != "true" and not force:
        return 0
    row = last_message(cfg["CONTACT_JID"])
    if not row:
        return 0
    msg_id, ts, from_me = row
    if from_me and not force:
        return 0
    state = load_state()
    if state.get("handled_id") == msg_id and not force:
        return 0
    age = datetime.now().astimezone() - datetime.fromisoformat(str(ts))
    if not force:
        if age < timedelta(minutes=int(cfg["DELAY_MIN"])):
            return 0
        if age > timedelta(hours=float(cfg.get("MAX_AGE_H", "12"))):
            log(f"сообщение {msg_id} старше {cfg.get('MAX_AGE_H', '12')} ч, пропущено")
            save_state({"handled_id": msg_id})
            return 0

    minutes = int(age.total_seconds() // 60)
    log(f"=== {cfg['CONTACT_NAME']} ждёт {minutes} мин (сообщение {msg_id}), запускаю агента"
        f"{' [DRY_RUN]' if cfg.get('DRY_RUN', 'true') == 'true' else ''}")
    rc = run_agent(cfg, minutes)
    attempts = state.get("attempts", 0) + 1 if state.get("attempt_id") == msg_id else 1
    if rc == 0 or attempts >= 2:
        if rc != 0:
            log(f"агент дважды завершился с ошибкой на {msg_id}, больше не пробую")
        save_state({"handled_id": msg_id})
    else:
        save_state({**state, "attempt_id": msg_id, "attempts": attempts})
    return 0


if __name__ == "__main__":
    sys.exit(main())
