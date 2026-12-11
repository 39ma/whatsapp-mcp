"""OAuth 2.1 для MCP-сервера WhatsApp: сервер авторизации и проверка токенов.

Как это работает для Claude (Duet, claude.ai, Claude Code):
1. Клиент получает 401 на /mcp, находит метаданные OAuth и регистрируется
   (Dynamic Client Registration). Зарегистрироваться можно только с
   redirect_uri из ALLOWED_REDIRECT_URIS: токен можно выдать только Claude.
2. Браузер открывает /login. Пароль знает только владелец. После 5 неверных
   попыток за 15 минут вход блокируется на 15 минут.
3. Код авторизации (PKCE, одноразовый, живёт 5 минут) обменивается на
   access-токен (1 час) и refresh-токен (30 дней, меняется при каждом обновлении).

В базе лежат только SHA-256 токенов и scrypt-хэш пароля. Токены и клиенты
переживают перезапуск службы.

Управление (от root):
  .venv/bin/python -I deploy/oauth_provider.py set-password   # новый пароль, все сессии сбрасываются
  .venv/bin/python -I deploy/oauth_provider.py revoke-all     # выйти на всех устройствах
  .venv/bin/python -I deploy/oauth_provider.py status
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
from urllib.parse import urlparse

AUTH_DIR = "/opt/whatsapp-mcp/auth"
DB_PATH = os.path.join(AUTH_DIR, "oauth.db")
PASSWORD_FILE = os.path.join(AUTH_DIR, "password.scrypt")

ALLOWED_REDIRECT_URIS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
SCOPE = "whatsapp"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 300
LOGIN_TTL = 600
MAX_CLIENTS = 50
FAIL_WINDOW = 900
FAIL_LIMIT = 5

SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024}


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **SCRYPT)
    return f"scrypt${salt.hex()}${dk.hex()}"


def check_password(password: str) -> bool:
    try:
        with open(PASSWORD_FILE) as f:
            _, salt_hex, dk_hex = f.read().strip().split("$")
    except (OSError, ValueError):
        return False
    dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), dklen=32, **SCRYPT)
    return hmac.compare_digest(dk.hex(), dk_hex)


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS tokens (
            hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL, scopes TEXT NOT NULL,
            expires_at INTEGER NOT NULL, resource TEXT, family TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS tokens_family ON tokens(family);
        """
    )
    return db


# ---------------------------------------------------------------- MCP provider
def build(issuer_url: str):
    """Возвращает (provider, auth_settings, login_routes) для FastMCP."""
    from mcp.server.auth.provider import (
        AccessToken,
        AuthorizationCode,
        AuthorizationParams,
        AuthorizeError,
        RefreshToken,
        RegistrationError,
        TokenError,
        construct_redirect_uri,
    )
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
    from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, RedirectResponse, Response
    from starlette.routing import Route

    issuer_url = issuer_url.rstrip("/")
    lock = threading.Lock()
    pending: dict[str, tuple[float, str, AuthorizationParams]] = {}  # login request id -> (expires, client_id, params)
    codes: dict[str, AuthorizationCode] = {}
    failures: list[float] = []

    def now() -> float:
        return time.time()

    def purge() -> None:
        t = now()
        for k in [k for k, v in pending.items() if v[0] < t]:
            pending.pop(k, None)
        for k in [k for k, v in codes.items() if v.expires_at < t]:
            codes.pop(k, None)
        failures[:] = [f for f in failures if f > t - FAIL_WINDOW]

    def issue(db, client_id: str, scopes: list[str], resource: str | None, family: str) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        t = int(now())
        db.executemany(
            "INSERT INTO tokens VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (_sha(access), "access", client_id, " ".join(scopes), t + ACCESS_TTL, resource, family),
                (_sha(refresh), "refresh", client_id, " ".join(scopes), t + REFRESH_TTL, resource, family),
            ],
        )
        db.execute("DELETE FROM tokens WHERE expires_at < ?", (t,))
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
            refresh_token=refresh, scope=" ".join(scopes),
        )

    class Provider:
        async def get_client(self, client_id: str):
            row = _db().execute("SELECT info FROM clients WHERE client_id = ?", (client_id,)).fetchone()
            return OAuthClientInformationFull.model_validate_json(row[0]) if row else None

        async def register_client(self, client_info: OAuthClientInformationFull) -> None:
            uris = {str(u) for u in (client_info.redirect_uris or [])}
            if not uris or not uris <= ALLOWED_REDIRECT_URIS:
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description="this server only accepts Claude redirect URIs",
                )
            db = _db()
            if db.execute("SELECT count(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                db.execute(
                    "DELETE FROM clients WHERE client_id NOT IN (SELECT DISTINCT client_id FROM tokens) "
                    "AND created < ?", (int(now()) - 3600,),
                )
                if db.execute("SELECT count(*) FROM clients").fetchone()[0] >= MAX_CLIENTS:
                    raise RegistrationError(error="invalid_client_metadata", error_description="too many clients")
            db.execute(
                "INSERT OR REPLACE INTO clients VALUES (?, ?, ?)",
                (client_info.client_id, client_info.model_dump_json(), int(now())),
            )

        async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
            if str(params.redirect_uri) not in ALLOWED_REDIRECT_URIS:
                raise AuthorizeError(error="unauthorized_client", error_description="redirect_uri not allowed")
            with lock:
                purge()
                req = secrets.token_urlsafe(32)
                pending[req] = (now() + LOGIN_TTL, client.client_id, params)
            return f"{issuer_url}/login?req={req}"

        async def load_authorization_code(self, client, authorization_code: str):
            with lock:
                purge()
                code = codes.get(authorization_code)
            return code if code and code.client_id == client.client_id else None

        async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
            with lock:
                if codes.pop(authorization_code.code, None) is None:
                    raise TokenError(error="invalid_grant", error_description="code already used")
            return issue(_db(), client.client_id, authorization_code.scopes, authorization_code.resource,
                         secrets.token_hex(16))

        async def load_refresh_token(self, client, refresh_token: str):
            row = _db().execute(
                "SELECT client_id, scopes, expires_at, resource FROM tokens WHERE hash = ? AND kind = 'refresh'",
                (_sha(refresh_token),),
            ).fetchone()
            if not row or row[0] != client.client_id or row[2] < now():
                return None
            return RefreshToken(token=refresh_token, client_id=row[0], scopes=row[1].split(),
                                expires_at=row[2], resource=row[3])

        async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
            db = _db()
            row = db.execute("SELECT family FROM tokens WHERE hash = ? AND kind = 'refresh'",
                             (_sha(refresh_token.token),)).fetchone()
            if not row:
                raise TokenError(error="invalid_grant", error_description="refresh token revoked")
            # Ротация: старая пара (и всё семейство) больше не действует.
            db.execute("DELETE FROM tokens WHERE family = ?", (row[0],))
            return issue(db, client.client_id, scopes or refresh_token.scopes, refresh_token.resource, row[0])

        async def load_access_token(self, token: str):
            row = _db().execute(
                "SELECT client_id, scopes, expires_at, resource FROM tokens WHERE hash = ? AND kind = 'access'",
                (_sha(token),),
            ).fetchone()
            if not row or row[2] < now():
                return None
            return AccessToken(token=token, client_id=row[0], scopes=row[1].split(), expires_at=row[2],
                               resource=row[3])

        async def revoke_token(self, token) -> None:
            db = _db()
            row = db.execute("SELECT family FROM tokens WHERE hash = ?", (_sha(token.token),)).fetchone()
            if row:
                db.execute("DELETE FROM tokens WHERE family = ?", (row[0],))

    # ------------------------------------------------------------ login page
    page = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>WhatsApp MCP — вход</title>
<style>body{{font:16px system-ui,sans-serif;max-width:380px;margin:12vh auto;padding:0 20px;color:#222}}
h1{{font-size:20px}}input,button{{width:100%;box-sizing:border-box;font:inherit;padding:10px;margin:6px 0}}
button{{background:#1f7a4d;color:#fff;border:0;border-radius:6px;cursor:pointer}}
.err{{color:#b00020}}.muted{{color:#666;font-size:14px}}</style></head><body>
<h1>Доступ к WhatsApp</h1>
<p class="muted">Запрос от <b>{client}</b>, ответ уйдёт на <b>{host}</b>.</p>
{error}
<form method="post" action="/login"><input type="hidden" name="req" value="{req}">
<input type="password" name="password" placeholder="Пароль" autofocus required autocomplete="current-password">
<button type="submit">Разрешить доступ</button></form></body></html>"""
    headers = {
        "Cache-Control": "no-store",
        "X-Frame-Options": "DENY",
        # form-action действует и на редирект после отправки формы: без адресов Claude
        # браузер молча блокирует возврат с кодом авторизации.
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self' https://claude.ai https://claude.com; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
    }

    def render(req: str, error: str = "", status: int = 200) -> Response:
        with lock:
            item = pending.get(req)
        if not item:
            return HTMLResponse("<p>Ссылка входа уже использована или устарела. Начните подключение в Claude заново.</p>",
                                status_code=400, headers=headers)
        _, client_id, params = item
        client_row = _db().execute("SELECT info FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        name = json.loads(client_row[0]).get("client_name") if client_row else None
        return HTMLResponse(
            page.format(
                client=html.escape(name or "неизвестный клиент"),
                host=html.escape(urlparse(str(params.redirect_uri)).netloc),
                req=html.escape(req),
                error=f'<p class="err">{html.escape(error)}</p>' if error else "",
            ),
            status_code=status, headers=headers,
        )

    async def login_get(request: Request) -> Response:
        return render(request.query_params.get("req", ""))

    async def login_post(request: Request) -> Response:
        form = await request.form()
        req, password = str(form.get("req", "")), str(form.get("password", ""))
        with lock:
            purge()
            item = pending.get(req)
            locked = len(failures) >= FAIL_LIMIT
        if not item:
            return render(req)
        if locked:
            return render(req, "Слишком много неверных попыток. Подождите 15 минут.", 429)
        if not check_password(password):
            with lock:
                failures.append(now())
            print(f"oauth: неверный пароль ({len(failures)}/{FAIL_LIMIT})", file=sys.stderr)
            return render(req, "Неверный пароль.", 401)
        with lock:
            item = pending.pop(req, None)
        if not item:
            return render(req)
        _, client_id, params = item
        code = secrets.token_urlsafe(32)
        with lock:
            codes[code] = AuthorizationCode(
                code=code, scopes=params.scopes or [SCOPE], expires_at=now() + CODE_TTL, client_id=client_id,
                code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource, subject="owner",
            )
        print(f"oauth: вход выполнен, клиент {client_id}", file=sys.stderr)
        return RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
            status_code=302, headers={"Cache-Control": "no-store"},
        )

    settings = AuthSettings(
        issuer_url=issuer_url,
        resource_server_url=f"{issuer_url}/mcp",
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE],
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[SCOPE],
    )
    routes = [
        Route("/login", login_get, methods=["GET"]),
        Route("/login", login_post, methods=["POST"]),
    ]
    os.makedirs(AUTH_DIR, exist_ok=True)
    _db().close()
    if not os.path.exists(PASSWORD_FILE):
        raise SystemExit(f"нет {PASSWORD_FILE}: задайте пароль командой set-password")
    return Provider(), settings, routes


# ------------------------------------------------------------------------ CLI
def _cli() -> None:
    import getpass
    import pwd

    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    # Файлы авторизации принадлежат службе: работаем от её пользователя,
    # иначе root создаст -wal/-shm, которые служба не сможет писать.
    w = pwd.getpwnam("whatsapp")
    if os.geteuid() == 0:
        os.setgid(w.pw_gid)
        os.setuid(w.pw_uid)
    elif os.geteuid() != w.pw_uid:
        raise SystemExit("запускайте от root или от пользователя whatsapp")
    os.umask(0o077)
    if cmd == "set-password":
        if sys.stdin.isatty():
            p1 = getpass.getpass("Новый пароль (не короче 12 символов): ")
            if getpass.getpass("Ещё раз: ") != p1:
                raise SystemExit("пароли не совпадают")
        else:
            p1 = sys.stdin.readline().rstrip("\n")
        if len(p1) < 12:
            raise SystemExit("слишком короткий пароль")
        os.makedirs(AUTH_DIR, exist_ok=True)
        tmp = PASSWORD_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(hash_password(p1) + "\n")
        os.replace(tmp, PASSWORD_FILE)
        _db().execute("DELETE FROM tokens")
        print("пароль сохранён, все выданные токены отозваны")
    elif cmd == "revoke-all":
        _db().execute("DELETE FROM tokens")
        print("все токены отозваны")
    elif cmd == "status":
        db = _db()
        t = int(time.time())
        print("клиентов:", db.execute("SELECT count(*) FROM clients").fetchone()[0])
        print("активных сессий:", db.execute(
            "SELECT count(DISTINCT family) FROM tokens WHERE kind='refresh' AND expires_at > ?", (t,)).fetchone()[0])
    else:
        print(__doc__)


if __name__ == "__main__":
    _cli()
