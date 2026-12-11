"""Обновление whatsapp-mcp из репозиториев: форка (origin) и оригинала (upstream).

Схема:
  check()            — MCP-инструмент check_for_updates: git fetch, список новых
                       коммитов, пробное слияние без изменения файлов, код подтверждения.
  request(code)      — MCP-инструмент apply_update: проверяет код и кладёт заявку
                       в update/request.json. MCP-служба больше ничего не делает.
  apply()            — whatsapp-mcp-update.service (root), запускается
                       whatsapp-mcp-update.path при появлении заявки: слияние,
                       сборка, перезапуск служб, при любой ошибке откат.
  status()           — MCP-инструмент update_status: результат последнего обновления.

Слияния локальные: в GitHub ничего не отправляется.
CLI (от root): updater.py check | apply | status
"""
import hashlib
import json
import os
import pwd
import subprocess
import sys
import time
from datetime import datetime

ROOT = "/opt/whatsapp-mcp"
APP = f"{ROOT}/app"
UPDATE_DIR = f"{ROOT}/update"
REQUEST = f"{UPDATE_DIR}/request.json"
STATUS = f"{UPDATE_DIR}/status.json"
LOG = f"{UPDATE_DIR}/update.log"
BRANCH = "main"
REMOTES = ("origin", "upstream")
GIT_ID = ["-c", "user.name=whatsapp-mcp updater", "-c", "user.email=updater@localhost"]
BUILD_ENV = {
    "HOME": ROOT,
    "PATH": f"{ROOT}/.bin:/usr/lib/go-1.26/bin:/usr/bin:/bin",
    "UV_PYTHON_INSTALL_DIR": f"{ROOT}/.python",
    "UV_CACHE_DIR": f"{ROOT}/.cache/uv",
    "GOTOOLCHAIN": "local",
    "GOPATH": f"{ROOT}/.go",
    "GOMODCACHE": f"{ROOT}/.go/mod",
    "GOCACHE": f"{ROOT}/.cache/go-build",
    "CGO_ENABLED": "1",
}


class UpdateError(Exception):
    pass


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _as_owner():
    """Для root: команды git и сборки выполняем от владельца кода."""
    if os.geteuid() != 0:
        return {}
    w = pwd.getpwnam("whatsapp")

    def demote():
        os.setgid(w.pw_gid)
        os.setuid(w.pw_uid)

    return {"preexec_fn": demote}


def run(args, cwd=None, timeout=120, check=True):
    p = subprocess.run(args, cwd=cwd or APP, env=BUILD_ENV, capture_output=True, text=True, timeout=timeout, **_as_owner())
    if check and p.returncode != 0:
        raise UpdateError(f"{' '.join(args[:3])}…: {(p.stderr or p.stdout).strip()[-800:]}")
    return p


def git(*args, **kw):
    return run(["git", *args], **kw)


def _sha(ref):
    return git("rev-parse", ref).stdout.strip()


def _commits(a, b, limit=20):
    out = git("log", "--no-merges", f"--max-count={limit}", "--format=%h %ad %s", "--date=short", f"{a}..{b}").stdout
    return out.strip().splitlines()


def _conflicts(a, b):
    """Пробное слияние без изменения рабочей копии (git merge-tree)."""
    p = git("merge-tree", "--write-tree", "--name-only", a, b, check=False)
    if p.returncode == 0:
        return []
    lines = p.stdout.strip().splitlines()[1:]
    return [l for l in lines if l and not l.startswith(("Auto-merging", "CONFLICT"))][:30] or ["(конфликт)"]


def _state():
    head = _sha("HEAD")
    targets = {r: _sha(f"{r}/{BRANCH}") for r in REMOTES}
    code = hashlib.sha256((head + "".join(targets.values())).encode()).hexdigest()[:10]
    return head, targets, code


def _ahead(base, target):
    return int(git("rev-list", "--count", f"{base}..{target}").stdout.strip())


def check():
    git("fetch", "--quiet", "origin", BRANCH, timeout=90)
    git("fetch", "--quiet", "upstream", BRANCH, timeout=90)
    head, targets, code = _state()
    dirty = git("status", "--porcelain", "--untracked-files=no").stdout.strip()
    result = {"current": head[:7], "sources": {}, "update_available": False}
    for remote, sha in targets.items():
        n = _ahead(head, sha)
        result["sources"][remote] = {
            "repo": git("remote", "get-url", remote).stdout.strip(),
            "commit": sha[:7],
            "new_commits": n,
            "commits": _commits(head, sha) if n else [],
            "conflicts": _conflicts(head, sha) if n else [],
        }
        result["update_available"] |= n > 0
    if result["update_available"]:
        conflicts = any(s["conflicts"] for s in result["sources"].values())
        if dirty:
            result["blocked"] = f"в рабочей копии есть незакоммиченные изменения:\n{dirty}"
        elif conflicts:
            result["blocked"] = "слияние даст конфликты (см. conflicts) — автоматически не применить"
        else:
            result["confirm_code"] = code
            result["next_step"] = (
                "Покажи пользователю новые коммиты и спроси подтверждение. После явного «да» "
                f'вызови apply_update(confirm_code="{code}").'
            )
    return result


def request(confirm_code):
    if os.path.exists(REQUEST):
        raise UpdateError("обновление уже запрошено и ещё не началось")
    st = status()
    if st.get("state") == "running":
        raise UpdateError("обновление уже идёт, проверь update_status")
    head, targets, code = _state()
    if confirm_code.strip() != code:
        raise UpdateError("код подтверждения устарел или неверен: снова вызови check_for_updates")
    if not any(_ahead(head, sha) for sha in targets.values()):
        raise UpdateError("обновлять нечего")
    os.makedirs(UPDATE_DIR, exist_ok=True)
    tmp = REQUEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"head": head, "targets": targets, "code": code, "requested_at": _now()}, f)
    os.replace(tmp, REQUEST)
    return {
        "started": True,
        "message": "Обновление запущено: слияние, сборка и перезапуск займут 1–3 минуты. "
        "MCP-сервер перезапустится, соединение может оборваться. Потом вызови update_status.",
    }


def status():
    try:
        with open(STATUS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"state": "never", "message": "обновлений ещё не было"}


# ----------------------------------------------------------- root side
def _write_status(**data):
    os.makedirs(UPDATE_DIR, exist_ok=True)
    data["updated_at"] = _now()
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATUS)
    w = pwd.getpwnam("whatsapp")
    os.chown(STATUS, w.pw_uid, w.pw_gid)


def _log(text):
    with open(LOG, "a") as f:
        f.write(f"{_now()} {text}\n")


def _build():
    run([f"{ROOT}/.bin/uv", "sync", "--frozen", "--no-dev", "--managed-python", "--python", "3.12"],
        cwd=f"{APP}/whatsapp-mcp-server", timeout=600)
    run(["go", "build", "-trimpath", "-o", "whatsapp-bridge.new", "."], cwd=f"{APP}/whatsapp-bridge", timeout=900)
    os.replace(f"{APP}/whatsapp-bridge/whatsapp-bridge.new", f"{APP}/whatsapp-bridge/whatsapp-bridge")


def _restart_and_check():
    subprocess.run(["systemctl", "restart", "whatsapp-bridge", "whatsapp-mcp"], check=True, timeout=120)
    time.sleep(10)
    bad = [s for s in ("whatsapp-bridge", "whatsapp-mcp")
           if subprocess.run(["systemctl", "is-active", "--quiet", s]).returncode != 0]
    if bad:
        raise UpdateError(f"после перезапуска не работают: {', '.join(bad)}")


def apply():
    if os.geteuid() != 0:
        raise SystemExit("apply запускается от root (whatsapp-mcp-update.service)")
    try:
        with open(REQUEST) as f:
            req = json.load(f)
    except (OSError, ValueError):
        return
    finally:
        if os.path.exists(REQUEST):
            os.remove(REQUEST)

    prev = req["head"]
    _write_status(state="running", message="идёт обновление", from_commit=prev[:7], requested_at=req["requested_at"])
    _log(f"старт: {req}")
    merged, stage = [], "проверка"
    try:
        for remote in REMOTES:
            git("fetch", "--quiet", remote, BRANCH, timeout=90)
        head, targets, code = _state()
        if code != req["code"]:
            raise UpdateError("после проверки в репозиториях появились новые коммиты: снова вызови check_for_updates")
        if git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise UpdateError("в рабочей копии есть незакоммиченные изменения")
        stage = "слияние"
        for remote, sha in targets.items():
            if _ahead(_sha("HEAD"), sha) == 0:
                continue
            p = git(*GIT_ID, "merge", "--no-edit", "-m", f"Merge {remote}/{BRANCH} ({sha[:7]})", sha, check=False)
            if p.returncode != 0:
                files = git("diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
                git("merge", "--abort", check=False)
                raise UpdateError(f"конфликт при слиянии {remote}: {', '.join(files) or p.stdout.strip()[-400:]}")
            merged.append(f"{remote} {sha[:7]}")
        stage = "сборка"
        _build()
        stage = "перезапуск"
        _restart_and_check()
    except Exception as exc:  # noqa: BLE001 — любая ошибка = откат
        _log(f"ошибка на этапе «{stage}»: {exc}")
        rollback = "не понадобился"
        if stage != "проверка":
            try:
                git("merge", "--abort", check=False)
                git("reset", "--hard", prev)
                if stage in ("сборка", "перезапуск"):
                    _build()
                    _restart_and_check()
                rollback = f"выполнен, код возвращён на {prev[:7]}"
            except Exception as rb:  # noqa: BLE001
                rollback = f"НЕ УДАЛСЯ: {rb}"
        _log(f"откат {rollback}")
        _write_status(state="failed", stage=stage, error=str(exc), rollback=rollback, from_commit=prev[:7])
        return
    new = _sha("HEAD")
    _log(f"готово: {prev[:7]} -> {new[:7]}, слито: {merged}")
    _write_status(state="success", message="обновление применено, службы перезапущены",
                  from_commit=prev[:7], to_commit=new[:7], merged=merged,
                  commits=_commits(prev, new, 30))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "check":
        print(json.dumps(check(), ensure_ascii=False, indent=1))
    elif cmd == "apply":
        apply()
    elif cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=1))
    else:
        print(__doc__)
