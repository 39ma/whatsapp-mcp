import sqlite3

import pytest

import access_policy as ap


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("79991234567", "79991234567@s.whatsapp.net"),
        ("+7 (999) 123-45-67", "79991234567@s.whatsapp.net"),
        ("  +1 202.555.0100 ", "12025550100@s.whatsapp.net"),
        ("123456789012345", "123456789012345@s.whatsapp.net"),  # 15 digits, the E.164 maximum
        ("79991234567@s.whatsapp.net", "79991234567@s.whatsapp.net"),
        ("79991234567@S.WHATSAPP.NET", "79991234567@s.whatsapp.net"),
        ("79991234567:12@s.whatsapp.net", "79991234567@s.whatsapp.net"),
        ("79991234567.0:3@s.whatsapp.net", "79991234567@s.whatsapp.net"),
        ("79991234567@c.us", "79991234567@s.whatsapp.net"),
        ("184125298348272@lid", "184125298348272@lid"),
        ("184125298348272:7@lid", "184125298348272@lid"),
        ("120363012345678901@g.us", "120363012345678901@g.us"),
        ("79991234567-1600000000@g.us", "79991234567-1600000000@g.us"),
    ],
)
def test_normalize_jid_accepts_phone_numbers_and_chat_jids(value, expected):
    assert ap.normalize_jid(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "Alice",
        "+7 999 abc",
        "+",
        "0079991234567",  # international dialling prefix: no country code starts with 0
        "0",
        "1234567890123456",  # 16 digits is longer than any phone number
        "79991234567 79997654321",  # two numbers that lost their comma
        "status@broadcast",
        "123@newsletter",
        "a@b@s.whatsapp.net",
        "@s.whatsapp.net",
        "+79991234567@s.whatsapp.net",
        "abc@lid",
        "group name@g.us",
        "٧٩٩٩",  # non-ASCII digits are not phone digits
    ],
)
def test_normalize_jid_rejects_everything_else(value):
    assert ap.normalize_jid(value) is None


@pytest.mark.parametrize("raw", [None, "", "   ", "\n"])
def test_parse_allowlist_unset_or_blank_means_unrestricted(raw):
    assert ap.parse_allowlist(raw) is None


def test_parse_allowlist_normalizes_and_deduplicates():
    raw = "+7 999 123-45-67, 79991234567@s.whatsapp.net;120363012345678901@g.us\n184125298348272@lid"

    assert ap.parse_allowlist(raw) == {
        "79991234567@s.whatsapp.net",
        "120363012345678901@g.us",
        "184125298348272@lid",
    }


@pytest.mark.parametrize("raw", [",", " ; , "])
def test_parse_allowlist_without_entries_fails_instead_of_allowing_everything(raw):
    with pytest.raises(ValueError, match="lists no chats"):
        ap.parse_allowlist(raw)


def test_parse_allowlist_names_every_invalid_entry():
    with pytest.raises(ValueError) as excinfo:
        ap.parse_allowlist("79991234567, Alice, status@broadcast")

    message = str(excinfo.value)
    assert "'Alice'" in message
    assert "'status@broadcast'" in message
    assert "'79991234567'" not in message


def test_parse_allowlist_rejects_numbers_separated_only_by_spaces():
    # Spaces are allowed inside a number, so two numbers without a comma would
    # otherwise merge into one that matches nobody.
    with pytest.raises(ValueError, match="'79991234567 79997654321'"):
        ap.parse_allowlist("79991234567 79997654321")


def _make_whatsmeow_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE whatsmeow_lid_map (lid TEXT PRIMARY KEY, pn TEXT UNIQUE NOT NULL)")
    conn.executemany("INSERT INTO whatsmeow_lid_map (lid, pn) VALUES (?, ?)", rows)
    conn.commit()
    conn.close()


def test_expand_lid_aliases_adds_both_directions(tmp_path):
    db = tmp_path / "whatsapp.db"
    _make_whatsmeow_db(db, [("111111111111111", "79990000001"), ("222222222222222", "79990000002")])

    expanded = ap.expand_lid_aliases(
        {"79990000001@s.whatsapp.net", "222222222222222@lid", "120363012345678901@g.us"},
        str(db),
    )

    assert expanded == {
        "79990000001@s.whatsapp.net",
        "111111111111111@lid",
        "222222222222222@lid",
        "79990000002@s.whatsapp.net",
        "120363012345678901@g.us",
    }


def test_expand_lid_aliases_without_store_keeps_literal_forms(tmp_path):
    jids = {"79990000001@s.whatsapp.net"}

    assert ap.expand_lid_aliases(jids, str(tmp_path / "missing.db")) == jids
    assert ap.expand_lid_aliases(jids, None) == jids


def test_expand_lid_aliases_without_map_table_keeps_literal_forms(tmp_path):
    db = tmp_path / "whatsapp.db"
    sqlite3.connect(db).close()

    assert ap.expand_lid_aliases({"79990000001@s.whatsapp.net"}, str(db)) == {"79990000001@s.whatsapp.net"}


def test_allowed_chat_jids_combines_parsing_and_expansion(tmp_path):
    db = tmp_path / "whatsapp.db"
    _make_whatsmeow_db(db, [("111111111111111", "79990000001")])

    assert ap.allowed_chat_jids(None, str(db)) is None
    assert ap.allowed_chat_jids("+7 999 000-00-01", str(db)) == {
        "79990000001@s.whatsapp.net",
        "111111111111111@lid",
    }


def test_unmatched_allowlist_entries_finds_entries_without_a_chat_in_either_form(tmp_path):
    db = tmp_path / "whatsapp.db"
    _make_whatsmeow_db(db, [("111111111111111", "79990000001")])
    allowed = {
        "79990000001@s.whatsapp.net",  # chat stored under its LID
        "79990000002@s.whatsapp.net",  # chat stored under the number
        "89990000003@s.whatsapp.net",  # national format: matches nothing
        "120363012345678901@g.us",
        "120363000000000009@g.us",  # no such group
    }
    existing = {"111111111111111@lid", "79990000002@s.whatsapp.net", "120363012345678901@g.us"}

    assert ap.unmatched_allowlist_entries(allowed, str(db), existing) == [
        "120363000000000009@g.us",
        "89990000003@s.whatsapp.net",
    ]


def test_unmatched_allowlist_entries_without_lid_map_compares_literal_forms(tmp_path):
    allowed = {"79990000001@s.whatsapp.net"}

    assert ap.unmatched_allowlist_entries(allowed, None, {"111111111111111@lid"}) == ["79990000001@s.whatsapp.net"]
    assert ap.unmatched_allowlist_entries(allowed, None, {"79990000001@s.whatsapp.net"}) == []


def test_is_chat_allowed():
    allowed = frozenset({"79990000001@s.whatsapp.net", "120363012345678901@g.us"})

    assert ap.is_chat_allowed("anything", None)
    assert ap.is_chat_allowed("79990000001", allowed)
    assert ap.is_chat_allowed("+7 999 000 00 01", allowed)
    assert ap.is_chat_allowed("79990000001:3@s.whatsapp.net", allowed)
    assert ap.is_chat_allowed("120363012345678901@g.us", allowed)
    assert not ap.is_chat_allowed("79990000002", allowed)
    assert not ap.is_chat_allowed("79990000001@lid", allowed)  # a LID is a different identity
    assert not ap.is_chat_allowed("Alice", allowed)
    assert not ap.is_chat_allowed(None, allowed)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("\\n", ""),
        ("🤖 AI:", "🤖 AI:"),
        ("🤖 AI:\\n", "🤖 AI:\n"),
        ("[AI] ", "[AI] "),
    ],
)
def test_resolve_send_prefix(raw, expected):
    assert ap.resolve_send_prefix(raw) == expected


@pytest.mark.parametrize(
    ("text", "prefix", "expected"),
    [
        ("Hello", "", "Hello"),
        ("Hello", "🤖 AI:", "🤖 AI:\nHello"),
        ("Hello", "🤖 AI:\n", "🤖 AI:\nHello"),
        ("Hello", "[AI] ", "[AI] Hello"),
        # Already labelled by the agent: not labelled twice.
        ("🤖 AI: Hello", "🤖 AI:", "🤖 AI: Hello"),
        ("  🤖 AI:\nHello", "🤖 AI:\n", "  🤖 AI:\nHello"),
        # A label that merely appears later in the text still gets added.
        ("Hello 🤖 AI:", "🤖 AI:", "🤖 AI:\nHello 🤖 AI:"),
    ],
)
def test_label_message(text, prefix, expected):
    assert ap.label_message(text, prefix) == expected


@pytest.mark.parametrize("raw", [None, "", " ", "0", "false", "No", "OFF"])
def test_resolve_dry_run_off(raw):
    assert ap.resolve_dry_run(raw) is False


@pytest.mark.parametrize("raw", ["1", "true", "Yes", " ON "])
def test_resolve_dry_run_on(raw):
    assert ap.resolve_dry_run(raw) is True


def test_resolve_dry_run_rejects_anything_else():
    with pytest.raises(ValueError, match="WHATSAPP_DRY_RUN"):
        ap.resolve_dry_run("ture")


AVAILABLE_TOOLS = ["list_chats", "list_messages", "send_message", "send_file"]


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_resolve_enabled_tools_unset_keeps_every_tool(raw):
    assert ap.resolve_enabled_tools(raw, AVAILABLE_TOOLS) is None


def test_resolve_enabled_tools_accepts_commas_whitespace_and_client_prefixes():
    raw = "list_chats, mcp__whatsapp__list_messages\nmcp__my_wa_server__send_message"

    assert ap.resolve_enabled_tools(raw, AVAILABLE_TOOLS) == {"list_chats", "list_messages", "send_message"}


def test_resolve_enabled_tools_rejects_unknown_names():
    with pytest.raises(ValueError, match="send_mesage"):
        ap.resolve_enabled_tools("list_chats,send_mesage", AVAILABLE_TOOLS)


def test_resolve_enabled_tools_rejects_a_list_of_nothing():
    with pytest.raises(ValueError, match="lists no tools"):
        ap.resolve_enabled_tools(" , ", AVAILABLE_TOOLS)
