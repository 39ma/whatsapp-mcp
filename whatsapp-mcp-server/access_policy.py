"""Operator guardrails for running the MCP server under an unattended agent.

Opt-in controls, all off by default so stock behaviour is unchanged:

- WHATSAPP_ALLOWED_JIDS: the only chats the tools may read from or act on.
- WHATSAPP_SEND_PREFIX: a label put in front of every outgoing text, so
  recipients can tell an AI-written reply from one the owner typed.
- WHATSAPP_ENABLED_TOOLS: the only tools the server exposes.
- WHATSAPP_DRY_RUN: tools that would act on WhatsApp report what they would
  do instead, so an agent can be watched before it is trusted.

They are enforced in code rather than left to the agent's prompt: a model can
be talked out of a prompt rule by the very messages it is reading, but it
cannot get past a tool that refuses to run.

This module only parses and checks values. main.py reads the environment and
applies the result, so importing this module never reads env vars or exits.
"""

import re
import sqlite3
from collections.abc import Collection, Iterable
from pathlib import Path

ALLOWED_JIDS_ENV = "WHATSAPP_ALLOWED_JIDS"
SEND_PREFIX_ENV = "WHATSAPP_SEND_PREFIX"
ENABLED_TOOLS_ENV = "WHATSAPP_ENABLED_TOOLS"
DRY_RUN_ENV = "WHATSAPP_DRY_RUN"

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"", "0", "false", "no", "off"}

USER_SERVER = "s.whatsapp.net"
LEGACY_USER_SERVER = "c.us"
LID_SERVER = "lid"
GROUP_SERVER = "g.us"

# Formatting people use when writing phone numbers: "+7 (999) 123-45-67".
# Anything else (letters, a contact's name) is rejected rather than guessed at.
_PHONE_CHARS = re.compile(r"[0-9\s+\-().]+")
_DIGITS = re.compile(r"[0-9]+")
_GROUP_USER = re.compile(r"[0-9]+(-[0-9]+)?")
_ALLOWLIST_SEPARATORS = re.compile(r"[,;\n]+")
_TOOL_SEPARATORS = re.compile(r"[,\s]+")
# E.164 caps a full number, country code included, at 15 digits.
_MAX_PHONE_DIGITS = 15


class ChatNotAllowedError(PermissionError):
    """A tool was asked to touch a chat outside WHATSAPP_ALLOWED_JIDS."""


def chat_not_allowed(value: str) -> ChatNotAllowedError:
    return ChatNotAllowedError(
        f"Chat {value!r} is not in {ALLOWED_JIDS_ENV}; this server only exposes allowlisted chats."
    )


def normalize_jid(value: str | None) -> str | None:
    """Canonical chat JID for a phone number or JID, or None if it is neither.

    Phone numbers may carry the usual formatting and map to their DM JID. They
    must be in international form: no country code starts with 0, and more
    than 15 digits is several numbers that lost the separator between them.
    User JIDs drop any device/agent suffix: "123:5@s.whatsapp.net" is the same
    chat as "123@s.whatsapp.net". Broadcast lists, status and channels are not
    chats an agent should answer in, so their JIDs normalize to None.
    """
    value = (value or "").strip()
    if not value:
        return None

    if "@" not in value:
        if not _PHONE_CHARS.fullmatch(value):
            return None
        digits = "".join(_DIGITS.findall(value))
        if not digits or digits.startswith("0") or len(digits) > _MAX_PHONE_DIGITS:
            return None
        return f"{digits}@{USER_SERVER}"

    parts = value.split("@")
    if len(parts) != 2:
        return None
    user, server = parts[0].strip(), parts[1].strip().lower()
    if server == LEGACY_USER_SERVER:
        server = USER_SERVER

    if server in (USER_SERVER, LID_SERVER):
        # whatsmeow writes AD JIDs as "user.agent:device@server".
        user = user.split(":", 1)[0].split(".", 1)[0]
        return f"{user}@{server}" if _DIGITS.fullmatch(user) else None
    if server == GROUP_SERVER:
        return f"{user}@{server}" if _GROUP_USER.fullmatch(user) else None
    return None


def parse_allowlist(raw: str | None) -> frozenset[str] | None:
    """Parse WHATSAPP_ALLOWED_JIDS into canonical chat JIDs.

    Returns None when the variable is unset or blank, meaning no restriction.
    Raises ValueError for any entry that is not a phone number or chat JID: a
    typo must fail loudly rather than silently drop a contact, and a value that
    parses to nothing must never fall back to "every chat".
    """
    if raw is None or not raw.strip():
        return None

    entries = [entry.strip() for entry in _ALLOWLIST_SEPARATORS.split(raw) if entry.strip()]
    if not entries:
        raise ValueError(f"{ALLOWED_JIDS_ENV} is set but lists no chats")

    jids: set[str] = set()
    invalid: list[str] = []
    for entry in entries:
        jid = normalize_jid(entry)
        if jid is None:
            invalid.append(entry)
        else:
            jids.add(jid)
    if invalid:
        raise ValueError(
            f"Invalid {ALLOWED_JIDS_ENV} entries: {', '.join(repr(entry) for entry in invalid)}. "
            "Use phone numbers in international format, country code first and at most "
            "15 digits (e.g. 79991234567), or chat JIDs ending in @s.whatsapp.net, @lid "
            "or @g.us; separate entries with commas."
        )
    return frozenset(jids)


def expand_lid_aliases(jids: Iterable[str], whatsmeow_db_path: str | None) -> frozenset[str]:
    """Add the other identity of each DM chat: a phone JID's LID and vice versa.

    WhatsApp is moving contacts to opaque LIDs, and a chat the bridge could not
    resolve to a phone number stays stored as "<lid>@lid". whatsmeow's
    whatsmeow_lid_map links the two forms, so allowlisting a phone number also
    covers that contact's LID chat. Without the map only the literal forms are
    allowed, which errs on the side of showing less.
    """
    jids = frozenset(jids)
    result = set(jids)
    if not whatsmeow_db_path or not Path(whatsmeow_db_path).is_file():
        return jids

    try:
        conn = sqlite3.connect(Path(whatsmeow_db_path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return jids
    try:
        for jid in jids:
            user, server = jid.split("@", 1)
            if server == USER_SERVER:
                row = conn.execute("SELECT lid FROM whatsmeow_lid_map WHERE pn = ?", (user,)).fetchone()
                if row and row[0]:
                    result.add(f"{row[0]}@{LID_SERVER}")
            elif server == LID_SERVER:
                row = conn.execute("SELECT pn FROM whatsmeow_lid_map WHERE lid = ?", (user,)).fetchone()
                if row and row[0]:
                    result.add(f"{row[0]}@{USER_SERVER}")
    except sqlite3.Error:
        # Whatever was added so far is still correct; the rest stays hidden.
        pass
    finally:
        conn.close()
    return frozenset(result)


def allowed_chat_jids(raw: str | None, whatsmeow_db_path: str | None) -> frozenset[str] | None:
    """Allowlisted chat JIDs including LID aliases, or None when unrestricted."""
    base = parse_allowlist(raw)
    if base is None:
        return None
    return expand_lid_aliases(base, whatsmeow_db_path)


def unmatched_allowlist_entries(
    allowed: Iterable[str], whatsmeow_db_path: str | None, existing_chats: Collection[str]
) -> list[str]:
    """Allowlist entries with no chat in messages.db under either DM identity.

    A number in national format (89991234567 for 79991234567) is well-formed,
    so parse_allowlist accepts it, yet it never matches a chat. Neither does a
    contact who has not written yet. Only the operator can tell the two apart,
    so main.py warns about these entries instead of refusing to start.
    """
    existing = set(existing_chats)
    return sorted(jid for jid in allowed if existing.isdisjoint(expand_lid_aliases([jid], whatsmeow_db_path)))


def is_chat_allowed(value: str | None, allowed: frozenset[str] | None) -> bool:
    if allowed is None:
        return True
    jid = normalize_jid(value)
    return jid is not None and jid in allowed


def resolve_send_prefix(raw: str | None) -> str:
    """Decode WHATSAPP_SEND_PREFIX; an unset or blank value disables labelling.

    A literal "\\n" becomes a newline, since many env files and launchers
    cannot hold a real one.
    """
    prefix = (raw or "").replace("\\n", "\n")
    return prefix if prefix.strip() else ""


def label_message(text: str, prefix: str) -> str:
    """Put the operator's label in front of an outgoing text.

    A text that already starts with the label is left alone, so an agent that
    writes the label itself does not produce it twice. When the label does not
    end in whitespace it gets its own line.
    """
    if not prefix:
        return text
    if text.lstrip().startswith(prefix.strip()):
        return text
    separator = "" if prefix[-1].isspace() else "\n"
    return f"{prefix}{separator}{text}"


def resolve_dry_run(raw: str | None) -> bool:
    """Parse WHATSAPP_DRY_RUN. Unrecognized values raise rather than guess."""
    value = (raw or "").strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid {DRY_RUN_ENV}={raw!r}; use true or false")


def resolve_enabled_tools(raw: str | None, available: Iterable[str]) -> frozenset[str] | None:
    """Parse WHATSAPP_ENABLED_TOOLS against the tools the server defines.

    Returns None when unset or blank, meaning every tool stays enabled. Names
    may be separated by commas or whitespace and may carry a client's
    "mcp__<server>__" prefix. An unknown name raises ValueError: a misspelt
    tool would otherwise vanish without a trace.
    """
    if raw is None or not raw.strip():
        return None

    names: set[str] = set()
    for name in _TOOL_SEPARATORS.split(raw.strip()):
        if not name:
            continue
        if name.startswith("mcp__") and name.count("__") >= 2:
            name = name.rsplit("__", 1)[1]
        names.add(name)
    if not names:
        raise ValueError(f"{ENABLED_TOOLS_ENV} is set but lists no tools")

    available = set(available)
    unknown = sorted(names - available)
    if unknown:
        raise ValueError(
            f"Unknown tool(s) in {ENABLED_TOOLS_ENV}: {', '.join(unknown)}. Available: {', '.join(sorted(available))}"
        )
    return frozenset(names)
