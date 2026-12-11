"""MCP-сервер WhatsApp для удалённых клиентов (Claude Duet) с OAuth 2.1.

Запускает whatsapp-mcp-server/main.py без изменений: все его ограничения
(WHATSAPP_ALLOWED_JIDS, WHATSAPP_ENABLED_TOOLS, WHATSAPP_SEND_PREFIX,
WHATSAPP_DRY_RUN) работают как обычно. Перед /mcp стоит OAuth: регистрация
клиента разрешена только с redirect_uri Claude, вход — по паролю владельца
(см. oauth_provider.py).

Адрес для коннектора: <WA_MCP_PUBLIC_URL>/mcp
"""
import os
import runpy
import sys

APP_DIR = "/opt/whatsapp-mcp/app/whatsapp-mcp-server"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

public_url = os.environ.get("WA_MCP_PUBLIC_URL", "").strip().rstrip("/")
if not public_url.startswith("https://"):
    raise SystemExit("WA_MCP_PUBLIC_URL: нужен внешний https-адрес, например https://wa.example.keenetic.link")

os.environ["WHATSAPP_MCP_TRANSPORT"] = "http"

import uvicorn  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.auth.provider import ProviderTokenVerifier  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

import oauth_provider  # noqa: E402

provider, auth_settings, login_routes = oauth_provider.build(public_url)

sys.path.insert(0, APP_DIR)
import allowlist_tools  # noqa: E402

allowlist_tools.init()  # добавленные через MCP номера — к базовому белому списку до старта main.py


def _add_get_new_messages(server) -> None:
    """Дешёвая проверка новых сообщений для периодических проверок (Duet).

    Работает поверх list_messages, поэтому белый список действует как обычно.
    Если list_messages выключен через WHATSAPP_ENABLED_TOOLS, инструмент не появится.
    """
    from datetime import datetime

    base = server._tool_manager.get_tool("list_messages")
    if base is None:
        return
    list_messages = base.fn

    def get_new_messages(chat_jid: str, since: str, limit: int = 30) -> dict:
        """Cheap check for new messages in one chat since a moment in time.

        Use this for periodic checks instead of list_chats/list_messages: when nothing
        is new it returns only {"count": 0, "checked_until": ...}.

        Args:
            chat_jid: Chat JID, e.g. "12025551234@s.whatsapp.net".
            since: ISO-8601 time; only messages strictly after it are returned.
                Pass the "checked_until" value from the previous call.
            limit: Max messages to return, oldest first (default 30, max 100).

        Returns:
            {"count": n, "checked_until": <time of the newest returned message, or since>,
             "has_more": bool, "messages": [{"id", "time", "from_me", "sender", "text", "media_type"}]}
        """
        try:
            t = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"since must be ISO-8601, got {since!r}") from None
        # В базе время хранится в поясе сервера: сравниваем в нём же.
        t = t.astimezone()  # без пояса — считается временем сервера
        limit = max(1, min(int(limit), 100))
        rows = list_messages(after=t.isoformat(sep=" "), chat_jid=chat_jid, limit=limit + 1,
                             include_context=False, sort_by="oldest")
        has_more = len(rows) > limit
        rows = rows[:limit]
        messages = [
            {
                "id": m.get("id"),
                "time": m.get("timestamp"),
                "from_me": bool(m.get("is_from_me")),
                "sender": m.get("sender_display"),
                "text": (m.get("content") or "")[:2000],
                "media_type": m.get("media_type"),
            }
            for m in rows
        ]
        return {
            "count": len(messages),
            "checked_until": messages[-1]["time"] if messages else t.isoformat(),
            "has_more": has_more,
            "messages": messages,
        }

    server.add_tool(get_new_messages, name="get_new_messages")


def _add_update_tools(server) -> None:
    """Проверка и применение обновлений кода (deploy/updater.py)."""
    import anyio

    import updater

    async def check_for_updates() -> dict:
        """Check the fork (origin) and the original repository (upstream) for new commits.

        Fetches both, lists new commits and test-merges them without touching files.
        If an update can be applied, returns a confirm_code. Show the commits to the user
        and call apply_update only after the user explicitly confirms.
        """
        try:
            return await anyio.to_thread.run_sync(updater.check)
        except updater.UpdateError as exc:
            raise ValueError(str(exc)) from None

    async def apply_update(confirm_code: str) -> dict:
        """Apply the update found by check_for_updates. Only after explicit user confirmation.

        Merges the new commits locally, rebuilds, restarts the bridge and this MCP server
        (the connection may drop for a few seconds). On any merge conflict, build or start
        error everything is rolled back and update_status reports the error.

        Args:
            confirm_code: The confirm_code returned by the latest check_for_updates call.
        """
        try:
            return await anyio.to_thread.run_sync(updater.request, confirm_code)
        except updater.UpdateError as exc:
            raise ValueError(str(exc)) from None

    async def update_status() -> dict:
        """Result of the last update: state running/success/failed/never, commits or error."""
        return updater.status()

    for fn in (check_for_updates, apply_update, update_status):
        server.add_tool(fn, name=fn.__name__)


async def _serve_with_oauth(self) -> None:
    _add_get_new_messages(self)
    _add_update_tools(self)
    allowlist_tools.register(self)
    self.settings.auth = auth_settings
    self._auth_server_provider = provider
    self._token_verifier = ProviderTokenVerifier(provider)
    self._custom_starlette_routes.extend(login_routes)
    self.settings.streamable_http_path = "/mcp"
    # Проверка Host/Origin в FastMCP по умолчанию пускает только localhost.
    # Keenetic проксирует с Host = IP сервера в LAN (WA_MCP_PROXY_HOSTS).
    hosts = [public_url.split("://", 1)[1], "127.0.0.1:*", "localhost:*"]
    for h in os.environ.get("WA_MCP_PROXY_HOSTS", "").replace(",", " ").split():
        hosts += [h, f"{h}:*"]
    self.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=["https://claude.ai", "https://claude.com", public_url],
    )
    config = uvicorn.Config(
        self.streamable_http_app(),
        host=self.settings.host,
        port=self.settings.port,
        log_level="info",
        access_log=False,
        proxy_headers=False,
        server_header=False,
    )
    await uvicorn.Server(config).serve()


FastMCP.run_streamable_http_async = _serve_with_oauth

os.chdir(APP_DIR)
sys.path.insert(0, APP_DIR)
sys.argv = [os.path.join(APP_DIR, "main.py")]
runpy.run_path(sys.argv[0], run_name="__main__")
