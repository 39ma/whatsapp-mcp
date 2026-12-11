"""Tool-level enforcement of WHATSAPP_ALLOWED_JIDS, WHATSAPP_SEND_PREFIX and WHATSAPP_ENABLED_TOOLS."""

import asyncio
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.server.fastmcp import FastMCP

import access_policy
import main
import whatsapp

ALICE = "79990000001@s.whatsapp.net"  # allowlisted as a formatted phone number
BOB = "79990000002@s.whatsapp.net"  # not allowlisted
CAROL_LID = "555000111222333@lid"  # allowlisted by phone number; chat stored under her LID
WORK = "120363000000000001@g.us"  # allowlisted group
FAMILY = "120363000000000002@g.us"  # not allowlisted

ALLOWLIST = "+7 999 000-00-01, 120363000000000001@g.us, 79990000003"
PREFIX = "🤖 AI reply:"

SCHEMA = """
    CREATE TABLE chats (
        jid TEXT PRIMARY KEY,
        name TEXT,
        last_message_time TIMESTAMP,
        last_read_time TIMESTAMP
    );
    CREATE TABLE messages (
        id TEXT,
        chat_jid TEXT,
        sender TEXT,
        content TEXT,
        timestamp TIMESTAMP,
        is_from_me BOOLEAN,
        media_type TEXT,
        filename TEXT,
        quoted_message_id TEXT,
        PRIMARY KEY (id, chat_jid)
    );
"""

CHATS = [
    (ALICE, "Alice", "2026-12-11 10:00:00+00:00"),
    (BOB, "Bob", "2026-12-11 10:05:00+00:00"),
    (WORK, "Work", "2026-12-11 10:10:00+00:00"),
    (FAMILY, "Family", "2026-12-11 10:15:00+00:00"),
    (CAROL_LID, "Carol", "2026-12-11 10:20:00+00:00"),
]

MESSAGES = [
    ("a1", ALICE, "79990000001", "When is the report due?", "2026-12-11 10:00:00+00:00", 0),
    ("b1", BOB, "79990000002", "Private note from Bob", "2026-12-11 10:05:00+00:00", 0),
    ("g1", WORK, "79990000002", "Bob in the work group", "2026-12-11 10:10:00+00:00", 0),
    ("f1", FAMILY, "79990000002", "Bob in the family group", "2026-12-11 10:15:00+00:00", 0),
    ("c1", CAROL_LID, "555000111222333", "Carol asks about the invoice", "2026-12-11 10:20:00+00:00", 0),
]


@pytest.fixture
def store(tmp_path, monkeypatch):
    messages_db = tmp_path / "messages.db"
    conn = sqlite3.connect(messages_db)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO chats (jid, name, last_message_time) VALUES (?, ?, ?)", CHATS)
    conn.executemany(
        "INSERT INTO messages (id, chat_jid, sender, content, timestamp, is_from_me) VALUES (?, ?, ?, ?, ?, ?)",
        MESSAGES,
    )
    conn.commit()
    conn.close()

    whatsmeow_db = tmp_path / "whatsapp.db"
    conn = sqlite3.connect(whatsmeow_db)
    conn.execute("CREATE TABLE whatsmeow_lid_map (lid TEXT PRIMARY KEY, pn TEXT UNIQUE NOT NULL)")
    conn.execute("INSERT INTO whatsmeow_lid_map (lid, pn) VALUES (?, ?)", ("555000111222333", "79990000003"))
    conn.commit()
    conn.close()

    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(messages_db))
    monkeypatch.setattr(whatsapp, "WHATSMEOW_DB_PATH", str(whatsmeow_db))


@pytest.fixture
def allowlist(store, monkeypatch):
    monkeypatch.setenv(access_policy.ALLOWED_JIDS_ENV, ALLOWLIST)


@pytest.fixture
def bridge(monkeypatch):
    """Record every call that would reach the bridge instead of making it."""
    calls = []

    def recorder(name, result):
        def fake(*args, **kwargs):
            calls.append((name, args, kwargs))
            return result

        return fake

    monkeypatch.setattr(main, "whatsapp_send_message", recorder("send_message", (True, "sent")))
    monkeypatch.setattr(main, "whatsapp_send_reaction", recorder("send_reaction", (True, "Reaction sent")))
    monkeypatch.setattr(main, "whatsapp_mark_messages_read", recorder("mark_messages_read", (True, "marked")))
    monkeypatch.setattr(main, "whatsapp_send_file", recorder("send_file", (True, "sent")))
    monkeypatch.setattr(main, "whatsapp_audio_voice_message", recorder("send_audio_message", (True, "sent")))
    monkeypatch.setattr(main, "whatsapp_download_media", recorder("download_media", None))
    return calls


# --- reading -----------------------------------------------------------------


def test_list_chats_shows_only_allowlisted_chats(allowlist):
    assert {chat["jid"] for chat in main.list_chats()} == {ALICE, WORK, CAROL_LID}


def test_list_chats_without_allowlist_is_unchanged(store):
    assert {chat["jid"] for chat in main.list_chats()} == {ALICE, BOB, WORK, FAMILY, CAROL_LID}


def test_list_chats_search_cannot_reach_other_chats(allowlist):
    assert main.list_chats(query="Bob") == []
    assert main.list_chats(query="Family") == []


@pytest.mark.parametrize("include_context", [False, True])
def test_list_messages_shows_only_allowlisted_chats(allowlist, include_context):
    messages = main.list_messages(include_context=include_context)

    assert {message["id"] for message in messages} == {"a1", "g1", "c1"}


def test_list_messages_search_cannot_reach_other_chats(allowlist):
    messages = main.list_messages(query="Bob", include_context=False)

    assert [message["id"] for message in messages] == ["g1"]


def test_list_messages_rejects_a_chat_outside_the_allowlist(allowlist):
    with pytest.raises(access_policy.ChatNotAllowedError):
        main.list_messages(chat_jid=BOB)


def test_list_messages_accepts_a_formatted_phone_number_for_an_allowed_chat(allowlist):
    messages = main.list_messages(chat_jid="+7 999 000-00-01", include_context=False)

    assert [message["id"] for message in messages] == ["a1"]


def test_get_chat_respects_the_allowlist(allowlist):
    assert main.get_chat(ALICE)["jid"] == ALICE
    with pytest.raises(access_policy.ChatNotAllowedError):
        main.get_chat(BOB)


def test_get_message_context_respects_the_allowlist(allowlist):
    assert main.get_message_context("a1")["message"]["id"] == "a1"
    with pytest.raises(access_policy.ChatNotAllowedError):
        main.get_message_context("b1")


def test_get_contact_chats_hides_chats_outside_the_allowlist(allowlist):
    assert [chat["jid"] for chat in main.get_contact_chats("79990000002")] == [WORK]


def test_get_last_interaction_ignores_chats_outside_the_allowlist(allowlist):
    assert main.get_last_interaction("79990000002")["id"] == "g1"


def test_get_direct_chat_by_contact_respects_the_allowlist(allowlist):
    assert main.get_direct_chat_by_contact("79990000001")["jid"] == ALICE
    with pytest.raises(access_policy.ChatNotAllowedError):
        main.get_direct_chat_by_contact("79990000002")


@pytest.mark.parametrize("number", ["+7 999 000-00-01", "79990000001:5@s.whatsapp.net"])
def test_get_direct_chat_by_contact_finds_the_chat_it_checked(allowlist, number):
    # The allowlist check accepts any form of an allowed number; the lookup
    # must then use that same chat, not the raw input.
    assert main.get_direct_chat_by_contact(number)["jid"] == ALICE


def test_get_contact_respects_the_allowlist(allowlist):
    assert main.get_contact("79990000001")["jid"] == ALICE
    with pytest.raises(access_policy.ChatNotAllowedError):
        main.get_contact("79990000002")


def test_search_contacts_drops_contacts_outside_the_allowlist(allowlist, monkeypatch):
    monkeypatch.setattr(
        main,
        "whatsapp_search_contacts",
        lambda query: [
            {"phone_number": "79990000001", "name": "Alice", "jid": ALICE},
            {"phone_number": "79990000002", "name": "Bob", "jid": BOB},
            {"phone_number": "555000111222333", "name": "Carol", "jid": CAROL_LID},
        ],
    )

    assert [contact["jid"] for contact in main.search_contacts("a")] == [ALICE, CAROL_LID]


def test_a_malformed_allowlist_fails_closed(store, monkeypatch, bridge):
    monkeypatch.setenv(access_policy.ALLOWED_JIDS_ENV, "Alice")

    with pytest.raises(ValueError):
        main.list_chats()
    assert main.send_message(ALICE, "hi")["success"] is False
    assert bridge == []


# --- sending -----------------------------------------------------------------


def test_send_message_to_an_allowed_chat_uses_the_checked_jid(allowlist, bridge):
    result = main.send_message("+7 999 000-00-01", "On it")

    assert result == {"success": True, "message": "sent"}
    assert bridge == [("send_message", (ALICE, "On it", "", "", "", None), {})]


def test_send_message_outside_the_allowlist_never_reaches_the_bridge(allowlist, bridge):
    result = main.send_message(BOB, "hi")

    assert result["success"] is False
    assert access_policy.ALLOWED_JIDS_ENV in result["message"]
    assert bridge == []


def test_send_message_reaches_the_lid_chat_of_an_allowlisted_number(allowlist, bridge):
    assert main.send_message(CAROL_LID, "Invoice sent")["success"] is True
    assert bridge[0][1][0] == CAROL_LID


def test_send_message_without_guardrails_passes_arguments_through(bridge):
    main.send_message("79990000002", "hi")

    assert bridge == [("send_message", ("79990000002", "hi", "", "", "", None), {})]


def test_send_message_labels_ai_replies_once(monkeypatch, bridge):
    monkeypatch.setenv(access_policy.SEND_PREFIX_ENV, PREFIX)

    main.send_message(ALICE, "The report is due Friday.")
    main.send_message(ALICE, f"{PREFIX} Already labelled.")

    assert [args[1] for _, args, _ in bridge] == [
        f"{PREFIX}\nThe report is due Friday.",
        f"{PREFIX} Already labelled.",
    ]


def test_send_message_refuses_to_send_a_bare_label(monkeypatch, bridge):
    monkeypatch.setenv(access_policy.SEND_PREFIX_ENV, PREFIX)

    assert main.send_message(ALICE, "   ")["success"] is False
    assert bridge == []


def test_send_reaction_and_mark_read_respect_the_allowlist(allowlist, bridge):
    assert main.send_reaction(BOB, "b1", "👍")["success"] is False
    assert main.mark_messages_read(["b1"], BOB)["success"] is False
    assert bridge == []

    assert main.send_reaction(ALICE, "a1", "👍")["success"] is True
    assert main.mark_messages_read(["a1"], ALICE)["success"] is True
    assert [name for name, _, _ in bridge] == ["send_reaction", "mark_messages_read"]


def test_send_file_respects_the_allowlist_and_labels_the_caption(allowlist, monkeypatch, bridge):
    monkeypatch.setenv(access_policy.SEND_PREFIX_ENV, PREFIX)

    assert main.send_file(BOB, "/tmp/report.pdf", "Report")["success"] is False
    main.send_file(ALICE, "/tmp/report.pdf", "Report")
    main.send_file(ALICE, "/tmp/report.pdf")

    assert [args for _, args, _ in bridge] == [
        (ALICE, "/tmp/report.pdf", f"{PREFIX}\nReport"),
        (ALICE, "/tmp/report.pdf", PREFIX),
    ]


def test_send_audio_message_is_refused_when_replies_must_be_labelled(monkeypatch, bridge):
    monkeypatch.setenv(access_policy.SEND_PREFIX_ENV, PREFIX)

    result = main.send_audio_message(ALICE, "/tmp/note.ogg")

    assert result["success"] is False
    assert access_policy.SEND_PREFIX_ENV in result["message"]
    assert bridge == []


def test_send_audio_message_respects_the_allowlist(allowlist, bridge):
    assert main.send_audio_message(BOB, "/tmp/note.ogg")["success"] is False
    assert main.send_audio_message(ALICE, "/tmp/note.ogg")["success"] is True
    assert bridge == [("send_audio_message", (ALICE, "/tmp/note.ogg"), {})]


@pytest.mark.parametrize("tool", [main.download_media, main.view_media, main.transcribe_audio])
def test_media_tools_refuse_chats_outside_the_allowlist(allowlist, bridge, tool):
    result = tool("b1", BOB)

    assert result["success"] is False
    assert access_policy.ALLOWED_JIDS_ENV in result["message"]
    assert bridge == []


# --- dry run -----------------------------------------------------------------


def test_dry_run_reports_the_checked_and_labelled_message_without_sending(allowlist, monkeypatch, bridge):
    monkeypatch.setenv(access_policy.DRY_RUN_ENV, "true")
    monkeypatch.setenv(access_policy.SEND_PREFIX_ENV, PREFIX)

    result = main.send_message("+7 999 000-00-01", "The report is due Friday.")

    assert result["success"] is True
    assert result["dry_run"] is True
    assert result["request"] == {"recipient": ALICE, "message": f"{PREFIX}\nThe report is due Friday."}
    assert bridge == []


def test_dry_run_reports_every_field_the_bridge_would_get(monkeypatch, bridge):
    monkeypatch.setenv(access_policy.DRY_RUN_ENV, "true")

    reply = main.send_message(
        WORK,
        "Yes, it is ready.",
        quoted_message_id="g1",
        quoted_sender_jid=BOB,
        quoted_content="Is the report ready?",
        mentions=[BOB],
    )
    reaction = main.send_reaction(WORK, "g1", "👍", sender_jid=BOB)
    read = main.mark_messages_read(["g1"], WORK, sender_jid=BOB, timestamp="2026-12-11T10:10:00Z")

    assert reply["request"] == {
        "recipient": WORK,
        "message": "Yes, it is ready.",
        "quoted_message_id": "g1",
        "quoted_sender_jid": BOB,
        "quoted_content": "Is the report ready?",
        "mentions": [BOB],
    }
    assert reaction["request"] == {
        "recipient": WORK,
        "message_id": "g1",
        "emoji": "👍",
        "from_me": False,
        "sender_jid": BOB,
    }
    assert read["request"] == {
        "chat_jid": WORK,
        "message_ids": ["g1"],
        "sender_jid": BOB,
        "timestamp": "2026-12-11T10:10:00Z",
    }
    assert bridge == []


def test_dry_run_still_enforces_the_allowlist(allowlist, monkeypatch, bridge):
    monkeypatch.setenv(access_policy.DRY_RUN_ENV, "true")

    result = main.send_message(BOB, "hi")

    assert result["success"] is False
    assert "dry_run" not in result


def test_dry_run_covers_every_tool_that_acts_on_whatsapp(monkeypatch, bridge):
    monkeypatch.setenv(access_policy.DRY_RUN_ENV, "1")

    results = [
        main.send_message(ALICE, "hi"),
        main.send_reaction(ALICE, "a1", "👍"),
        main.mark_messages_read(["a1"], ALICE),
        main.send_file(ALICE, "/tmp/report.pdf", "Report"),
        main.send_audio_message(ALICE, "/tmp/note.ogg"),
    ]

    assert all(result["success"] and result["dry_run"] for result in results)
    assert bridge == []


def test_an_unrecognized_dry_run_value_does_not_send(monkeypatch, bridge):
    monkeypatch.setenv(access_policy.DRY_RUN_ENV, "ture")

    result = main.send_message(ALICE, "hi")

    assert result["success"] is False
    assert access_policy.DRY_RUN_ENV in result["message"]
    assert bridge == []


# --- tool filter and startup -------------------------------------------------


def _server_with_tools(*names):
    server = FastMCP("test")
    for name in names:
        server.add_tool(lambda: None, name=name)
    return server


def _tool_names(server):
    return sorted(tool.name for tool in asyncio.run(server.list_tools()))


def test_apply_enabled_tools_keeps_only_the_listed_tools():
    server = _server_with_tools("list_chats", "send_message", "send_file")

    enabled = main.apply_enabled_tools(server, "list_chats, mcp__whatsapp__send_message")

    assert enabled == {"list_chats", "send_message"}
    assert _tool_names(server) == ["list_chats", "send_message"]


def test_apply_enabled_tools_unset_keeps_every_tool():
    server = _server_with_tools("list_chats", "send_message")

    assert main.apply_enabled_tools(server, None) is None
    assert _tool_names(server) == ["list_chats", "send_message"]


def test_apply_enabled_tools_rejects_unknown_names_before_removing_anything():
    server = _server_with_tools("list_chats", "send_message")

    with pytest.raises(ValueError, match="send_mesage"):
        main.apply_enabled_tools(server, "list_chats,send_mesage")
    assert _tool_names(server) == ["list_chats", "send_message"]


def test_every_server_tool_can_be_enabled_by_name():
    names = _tool_names(main.mcp)

    assert "send_message" in names
    assert access_policy.resolve_enabled_tools(",".join(names), names) == set(names)


def test_describe_guardrails():
    assert main.describe_guardrails(None, "", None) is None
    assert main.describe_guardrails(frozenset({ALICE, WORK}), PREFIX, frozenset({"send_message", "list_chats"})) == (
        "WhatsApp MCP guardrails: 2 allowlisted chat(s); send prefix on; tools: list_chats, send_message"
    )
    assert main.describe_guardrails(None, PREFIX, None) == (
        "WhatsApp MCP guardrails: all chats; send prefix on; all tools"
    )
    assert main.describe_guardrails(None, "", None, dry_run=True) == (
        "WhatsApp MCP guardrails: all chats; send prefix off; all tools; DRY RUN: nothing is sent"
    )


def test_allowlist_warnings_name_entries_without_a_chat(store):
    # ALLOWLIST itself matches Alice, the work group and Carol's LID chat.
    allowed = access_policy.parse_allowlist(f"{ALLOWLIST}, 89990000001, 120363000000000009@g.us")

    warnings = main.allowlist_warnings(allowed)

    assert len(warnings) == 2
    group_warning, number_warning = warnings
    assert "120363000000000009@g.us" in group_warning
    assert "check the JID" in group_warning
    assert "89990000001@s.whatsapp.net" in number_warning
    assert "country code" in number_warning


def test_allowlist_warnings_stay_quiet_without_an_allowlist_or_a_store(tmp_path, monkeypatch):
    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setattr(whatsapp, "WHATSMEOW_DB_PATH", str(tmp_path / "missing-whatsapp.db"))

    assert main.allowlist_warnings(None) == []
    assert main.allowlist_warnings(frozenset({ALICE})) == []


GUARDRAIL_ENVS = (
    access_policy.ALLOWED_JIDS_ENV,
    access_policy.SEND_PREFIX_ENV,
    access_policy.ENABLED_TOOLS_ENV,
    access_policy.DRY_RUN_ENV,
)


@pytest.mark.parametrize(
    ("env_name", "value", "expected"),
    [
        (access_policy.ALLOWED_JIDS_ENV, "Alice", "Invalid WHATSAPP_ALLOWED_JIDS entries"),
        (access_policy.ENABLED_TOOLS_ENV, "send_mesage", "Unknown tool(s) in WHATSAPP_ENABLED_TOOLS"),
        (access_policy.DRY_RUN_ENV, "ture", "Invalid WHATSAPP_DRY_RUN"),
    ],
)
def test_server_refuses_to_start_with_a_misconfigured_guardrail(env_name, value, expected):
    server_dir = Path(main.__file__).resolve().parent
    env = {key: val for key, val in os.environ.items() if key not in GUARDRAIL_ENVS}
    env[env_name] = value

    result = subprocess.run(
        [sys.executable, "main.py"],
        cwd=server_dir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode != 0
    assert expected in result.stderr


def test_a_refused_start_does_not_claim_to_be_listening():
    server_dir = Path(main.__file__).resolve().parent
    env = {key: val for key, val in os.environ.items() if key not in GUARDRAIL_ENVS}
    env.pop("WHATSAPP_MCP_HOST", None)
    env.pop("WHATSAPP_MCP_PORT", None)
    env["WHATSAPP_MCP_TRANSPORT"] = "http"
    env[access_policy.DRY_RUN_ENV] = "ture"

    result = subprocess.run(
        [sys.executable, "main.py"],
        cwd=server_dir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode != 0
    assert "Invalid WHATSAPP_DRY_RUN" in result.stderr
    assert "listening" not in result.stderr
