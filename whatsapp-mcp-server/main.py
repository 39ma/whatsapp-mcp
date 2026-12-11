import asyncio
import os
import signal
import sys
import tempfile
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP, Image
from pydantic import Field

import access_policy
import media_preview
import transcription
import whatsapp
from mcp_config import resolve_host, resolve_port, resolve_transport
from parent_watchdog import install_stdio_parent_watchdog
from whatsapp import (
    MESSAGES_DB_PATH,
    msg_to_dict,
)
from whatsapp import (
    download_media as whatsapp_download_media,
)
from whatsapp import (
    get_chat as whatsapp_get_chat,
)
from whatsapp import (
    get_contact_chats as whatsapp_get_contact_chats,
)
from whatsapp import (
    get_direct_chat_by_contact as whatsapp_get_direct_chat_by_contact,
)
from whatsapp import (
    get_last_interaction as whatsapp_get_last_interaction,
)
from whatsapp import (
    get_message_context as whatsapp_get_message_context,
)
from whatsapp import (
    get_sender_name as whatsapp_get_sender_name,
)
from whatsapp import (
    list_chats as whatsapp_list_chats,
)
from whatsapp import (
    list_messages as whatsapp_list_messages,
)
from whatsapp import (
    mark_messages_read as whatsapp_mark_messages_read,
)
from whatsapp import (
    search_contacts as whatsapp_search_contacts,
)
from whatsapp import (
    send_audio_message as whatsapp_audio_voice_message,
)
from whatsapp import (
    send_file as whatsapp_send_file,
)
from whatsapp import (
    send_message as whatsapp_send_message,
)
from whatsapp import (
    send_reaction as whatsapp_send_reaction,
)

# Initialize FastMCP server. Env-var handling is deferred to the __main__ block
# so importing this module never parses env vars or exits the process.
mcp = FastMCP("whatsapp")

PreviewDimension = Annotated[
    int,
    Field(
        strict=True,
        ge=media_preview.MIN_MAX_DIMENSION,
        le=media_preview.MAX_MAX_DIMENSION,
        description="Longest preview edge in pixels; must be an integer from 1 to 2048.",
    ),
]


def _allowed_chats() -> frozenset[str] | None:
    """Allowlisted chat JIDs (with LID aliases), or None when unrestricted.

    Read on every call: the LID map grows as the bridge learns contacts, and a
    malformed WHATSAPP_ALLOWED_JIDS must fail the call rather than fall back to
    exposing every chat.
    """
    return access_policy.allowed_chat_jids(os.getenv(access_policy.ALLOWED_JIDS_ENV), whatsapp.WHATSMEOW_DB_PATH)


def _checked_chat(value: str, allowed: frozenset[str] | None) -> str:
    """Return the chat to act on, or raise ChatNotAllowedError.

    With an allowlist the canonical JID is returned, so the chat that was
    checked is exactly the chat the bridge is asked to touch.
    """
    if allowed is None:
        return value
    jid = access_policy.normalize_jid(value)
    if jid is None or jid not in allowed:
        raise access_policy.chat_not_allowed(value)
    return jid


def _send_prefix() -> str:
    return access_policy.resolve_send_prefix(os.getenv(access_policy.SEND_PREFIX_ENV))


def _dry_run_result(action: str, **request: Any) -> dict[str, Any] | None:
    """Stand-in result for an action on WhatsApp under WHATSAPP_DRY_RUN, else None.

    Called after every other check with every field the bridge would get, so
    the request shown (empty fields left out) is what would have reached it.
    A malformed value is a failure, not a send: when it is unclear whether the
    operator meant a dry run, sending is the one wrong answer.
    """
    try:
        dry_run = access_policy.resolve_dry_run(os.getenv(access_policy.DRY_RUN_ENV))
    except ValueError as exc:
        return {"success": False, "message": str(exc)}
    if not dry_run:
        return None
    return {
        "success": True,
        "dry_run": True,
        "message": f"Dry run ({access_policy.DRY_RUN_ENV}): {action} was not performed; nothing reached WhatsApp.",
        "request": {key: value for key, value in request.items() if value not in (None, "", [])},
    }


@mcp.tool()
def search_contacts(query: str) -> list[dict[str, Any]]:
    """Search WhatsApp contacts by name or phone number.

    Args:
        query: Search term to match against contact names or phone numbers
    """
    allowed = _allowed_chats()
    contacts = whatsapp_search_contacts(query)
    if allowed is not None:
        contacts = [contact for contact in contacts if access_policy.is_chat_allowed(contact.get("jid"), allowed)]
    return contacts


@mcp.tool()
def get_contact(
    identifier: str | None = None,
    phone_number: str | None = None,
    phone: str | None = None,
) -> dict[str, Any]:
    """Look up a WhatsApp contact by phone number, LID, or full JID.

    Automatically detects the identifier type and queries appropriately.

    Args:
        identifier: Phone number, LID, or full JID. Examples:
                    - "12025551234" (phone number)
                    - "35047067385985" (LID - numeric)
                    - "12025551234@s.whatsapp.net" (phone JID)
                    - "184125298348272@lid" (LID JID)
        phone_number: Backward-compatible alias for `identifier`.
        phone: Backward-compatible alias for `identifier` (matches README parameter name).

    Returns:
        Dictionary with jid, name, display_name, is_lid, and resolved status
    """
    if identifier is None:
        identifier = phone_number
    if identifier is None:
        identifier = phone
    if identifier is None:
        raise ValueError("Missing required argument: identifier (or phone_number / phone)")

    identifier = identifier.strip()
    if not identifier:
        raise ValueError("identifier must be non-empty")

    allowed = _allowed_chats()

    # Detect identifier type and normalize to JID.
    bare_numeric_digits: str | None = None
    if "@" in identifier:
        # Already a JID - use as-is
        jid = identifier
        is_lid = jid.endswith("@lid") or jid.split("@", 1)[-1] == "lid"
    else:
        digits = "".join(c for c in identifier if c.isdigit())
        if digits:
            # LIDs can overlap phone-number lengths, so bare numeric inputs try phone first.
            jid = f"{digits}@s.whatsapp.net"
            is_lid = False
            if identifier.isdigit():
                bare_numeric_digits = digits
        else:
            # Non-numeric and not a JID; try as-is.
            jid = identifier
            is_lid = False

    jid_user = jid.split("@", 1)[0]

    display_name: str | None = None
    resolved = False

    # Prefer chats table lookup via get_chat (works for both phone and LID contacts).
    candidates: list[tuple[str, bool]] = [(jid, is_lid)]
    if bare_numeric_digits:
        candidates.append((f"{bare_numeric_digits}@lid", True))

    chat = None
    for candidate_jid, candidate_is_lid in candidates:
        chat = whatsapp_get_chat(candidate_jid, include_last_message=False)
        if chat:
            jid = candidate_jid
            is_lid = candidate_is_lid
            jid_user = jid.split("@", 1)[0]
            break

    if chat and chat.get("name"):
        display_name = chat["name"]
        resolved = display_name not in (jid, jid_user)
    else:
        # Fallback: best-effort sender-name resolution (may use fuzzy LIKE lookup).
        display_name = whatsapp_get_sender_name(jid)
        resolved = display_name not in (jid, jid_user, identifier)

    if not access_policy.is_chat_allowed(jid, allowed):
        raise access_policy.chat_not_allowed(identifier)

    return {
        "identifier": identifier,
        "jid": jid,
        "phone_number": jid_user if not is_lid else None,
        "lid": jid_user if is_lid else None,
        "name": display_name if resolved else jid_user,
        "display_name": display_name,
        "is_lid": is_lid,
        "resolved": resolved,
    }


@mcp.tool()
def list_messages(
    after: str | None = None,
    before: str | None = None,
    sender_phone_number: str | None = None,
    chat_jid: str | None = None,
    query: str | None = None,
    limit: int = 50,
    page: int = 0,
    include_context: bool = True,
    context_before: int = 1,
    context_after: int = 1,
    sort_by: str = "newest",
) -> list[dict[str, Any]]:
    """Get WhatsApp messages matching specified criteria with optional context.

    Each message includes sender_display showing "Name (phone)" for easy identification.

    Args:
        after: ISO-8601 date string (e.g., "2026-01-01" or "2026-01-01T09:00:00")
        before: ISO-8601 date string (e.g., "2026-01-09" or "2026-01-09T18:00:00")
        sender_phone_number: Phone number to filter by sender (e.g., "12025551234")
        chat_jid: Chat JID to filter by (e.g., "12025551234@s.whatsapp.net" or group JID)
        query: Search term to filter messages by content
        limit: Max messages to return (default 50, max 500)
        page: Page number for pagination (default 0)
        include_context: Include surrounding messages for context (default True)
        context_before: Messages to include before each match (default 1)
        context_after: Messages to include after each match (default 1)
        sort_by: "newest" (default, most recent first) or "oldest" (chronological)
    """
    allowed = _allowed_chats()
    if chat_jid:
        chat_jid = _checked_chat(chat_jid, allowed)
    # Cap limit at 500 to prevent excessive queries
    limit = max(1, min(limit, 500))
    page = max(0, page)
    messages = whatsapp_list_messages(
        after=after,
        before=before,
        sender_phone_number=sender_phone_number,
        chat_jid=chat_jid,
        query=query,
        limit=limit,
        page=page,
        include_context=include_context,
        context_before=context_before,
        context_after=context_after,
        sort_by=sort_by,
        allowed_chat_jids=allowed,
    )
    return messages


@mcp.tool()
def list_chats(
    query: str | None = None,
    limit: int = 50,
    page: int = 0,
    include_last_message: bool = True,
    sort_by: str = "last_active",
) -> list[dict[str, Any]]:
    """Get WhatsApp chats matching specified criteria.

    Args:
        query: Search term to filter chats by name or JID
        limit: Max chats to return (default 50, max 200)
        page: Page number for pagination (default 0)
        include_last_message: Include the last message in each chat (default True)
        sort_by: "last_active" (default, most recent first) or "name" (alphabetical)

    Returns:
        Chat dictionaries with jid, name, is_group, last_message_time, last_message,
        last_sender, last_is_from_me, last_read_time and unread. `last_read_time` is
        how far the chat has been read on any device (null if never reported); `unread`
        is true when the last message is inbound and newer than that marker, so chats
        already read on the phone are not reported as unread. Numeric fallback names
        are resolved from local contacts when possible, even while the bridge is offline.
    """
    allowed = _allowed_chats()
    # Cap limit at 200 to prevent excessive queries
    limit = max(1, min(limit, 200))
    page = max(0, page)
    chats = whatsapp_list_chats(
        query=query,
        limit=limit,
        page=page,
        include_last_message=include_last_message,
        sort_by=sort_by,
        allowed_chat_jids=allowed,
    )
    return chats


@mcp.tool()
def get_chat(chat_jid: str, include_last_message: bool = True) -> dict[str, Any]:
    """Get WhatsApp chat metadata by JID.

    Args:
        chat_jid: The JID of the chat to retrieve
        include_last_message: Whether to include the last message (default True)

    Returns:
        Chat dictionary — same shape as list_chats, including last_read_time and unread.
    """
    chat_jid = _checked_chat(chat_jid, _allowed_chats())
    chat = whatsapp_get_chat(chat_jid, include_last_message)
    return chat


@mcp.tool()
def get_direct_chat_by_contact(sender_phone_number: str) -> dict[str, Any]:
    """Get WhatsApp chat metadata by sender phone number.

    Args:
        sender_phone_number: The phone number to search for
    """
    allowed = _allowed_chats()
    # Look up the canonical number that was checked, not the raw input: the
    # lookup matches the JID's user part, which "+7 999 …" would never equal.
    contact = _checked_chat(sender_phone_number, allowed)
    chat = whatsapp_get_direct_chat_by_contact(contact)
    # The lookup is a prefix match on the JID, so check the chat it found too.
    if chat and not access_policy.is_chat_allowed(chat.get("jid"), allowed):
        raise access_policy.chat_not_allowed(sender_phone_number)
    return chat


@mcp.tool()
def get_contact_chats(jid: str, limit: int = 20, page: int = 0) -> list[dict[str, Any]]:
    """Get all WhatsApp chats involving the contact.

    Args:
        jid: The contact's JID to search for
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
    """
    allowed = _allowed_chats()
    limit = max(1, min(limit, 200))
    page = max(0, page)
    chats = whatsapp_get_contact_chats(jid, limit, page, allowed_chat_jids=allowed)
    return chats


@mcp.tool()
def get_last_interaction(jid: str) -> dict[str, Any]:
    """Get most recent WhatsApp message involving the contact.

    Args:
        jid: The JID of the contact to search for

    Returns:
        Message dictionary with id, timestamp, sender, content, etc. or empty dict if not found.
    """
    message = whatsapp_get_last_interaction(jid, allowed_chat_jids=_allowed_chats())
    return message if message else {}


@mcp.tool()
def get_message_context(message_id: str, before: int = 5, after: int = 5) -> dict[str, Any]:
    """Get context around a specific WhatsApp message.

    Args:
        message_id: The ID of the message to get context for
        before: Number of messages to include before the target message (default 5)
        after: Number of messages to include after the target message (default 5)
    """
    allowed = _allowed_chats()
    context = whatsapp_get_message_context(message_id, before, after)
    # Context is drawn from the target's own chat, so checking the target covers it.
    if not access_policy.is_chat_allowed(context.message.chat_jid, allowed):
        raise access_policy.ChatNotAllowedError(
            f"Message {message_id!r} is not in a chat allowed by {access_policy.ALLOWED_JIDS_ENV}."
        )
    return {
        "message": msg_to_dict(context.message),
        "before": [msg_to_dict(message) for message in context.before],
        "after": [msg_to_dict(message) for message in context.after],
    }


@mcp.tool()
def send_message(
    recipient: str,
    message: str,
    quoted_message_id: str = "",
    quoted_sender_jid: str = "",
    quoted_content: str = "",
    mentions: list[str] | None = None,
) -> dict[str, Any]:
    """Send a WhatsApp message to a person or group. For group chats use the JID.

    The server may put an operator-configured label in front of the text; do
    not add one yourself.

    Args:
        recipient: The recipient - either a phone number with country code but no + or other symbols,
                 or a JID (e.g., "123456789@s.whatsapp.net" or a group JID like "123456789@g.us")
        message: The message text to send
        quoted_message_id: ID of the message to reply to (optional). When set, the sent
                           message will appear as a quoted reply in WhatsApp.
        quoted_sender_jid: Full JID of the author of the quoted message. Required for
                           group replies so WhatsApp renders the correct attribution.
        quoted_content: Text content of the quoted message, used for the reply preview.
                        Only plain text is supported; media previews are not included.
        mentions: Users to @-mention, as phone numbers with country code but no + (e.g.
                  ["420601234567"]) or JIDs. For each entry the message text must contain
                  a matching "@<number>" token (e.g. "hi @420601234567"), otherwise the
                  mention won't render on recipients' devices. Only meaningful in groups.

    Returns:
        A dictionary containing success status and a status message
    """
    # Validate input
    if not recipient:
        return {"success": False, "message": "Recipient must be provided"}

    try:
        recipient = _checked_chat(recipient, _allowed_chats())
    except (access_policy.ChatNotAllowedError, ValueError) as exc:
        return {"success": False, "message": str(exc)}

    prefix = _send_prefix()
    if prefix:
        # A label with nothing after it would go out as a message of its own.
        if not message or not message.strip():
            return {"success": False, "message": "Message must be provided"}
        message = access_policy.label_message(message, prefix)

    dry_run = _dry_run_result(
        "send_message",
        recipient=recipient,
        message=message,
        quoted_message_id=quoted_message_id,
        quoted_sender_jid=quoted_sender_jid,
        quoted_content=quoted_content,
        mentions=mentions,
    )
    if dry_run:
        return dry_run

    # Call the whatsapp_send_message function with the unified recipient parameter
    success, status_message = whatsapp_send_message(
        recipient, message, quoted_message_id, quoted_sender_jid, quoted_content, mentions
    )
    return {"success": success, "message": status_message}


@mcp.tool()
def send_reaction(
    recipient: str,
    message_id: str,
    emoji: str,
    from_me: bool = False,
    sender_jid: str = "",
) -> dict[str, Any]:
    """Send (or remove) a reaction to a WhatsApp message.

    Args:
        recipient: The chat JID the message belongs to (e.g., "12025551234@s.whatsapp.net"
                   or a group JID like "123456789@g.us")
        message_id: The ID of the message to react to
        emoji: The reaction emoji (e.g., "👍"). Pass an empty string to remove the reaction.
        from_me: Whether the original message was sent by the current user (default False)
        sender_jid: JID of the original message sender — required for group messages when
                    from_me is False so the bridge can build the correct WhatsApp key

    Returns:
        A dictionary containing success status and a status message
    """
    if recipient:
        try:
            recipient = _checked_chat(recipient, _allowed_chats())
        except (access_policy.ChatNotAllowedError, ValueError) as exc:
            return {"success": False, "message": str(exc)}
    dry_run = _dry_run_result(
        "send_reaction",
        recipient=recipient,
        message_id=message_id,
        emoji=emoji,
        from_me=from_me,
        sender_jid=sender_jid,
    )
    if dry_run:
        return dry_run
    success, status_message = whatsapp_send_reaction(recipient, message_id, emoji, from_me, sender_jid)
    return {"success": success, "message": status_message}


@mcp.tool()
def mark_messages_read(
    message_ids: list[str],
    chat_jid: str,
    sender_jid: str = "",
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Mark selected WhatsApp messages as read and send read receipts.

    This is an explicit external side effect. All message IDs must belong to the
    same chat and sender.

    Args:
        message_ids: IDs of the messages to mark as read
        chat_jid: JID of the chat containing the messages
        sender_jid: JID or bare phone number of the original sender; required for groups
        timestamp: Optional RFC 3339 read timestamp; defaults to the current time

    Returns:
        A dictionary containing success status and a status message
    """
    if chat_jid:
        try:
            chat_jid = _checked_chat(chat_jid, _allowed_chats())
        except (access_policy.ChatNotAllowedError, ValueError) as exc:
            return {"success": False, "message": str(exc)}
    dry_run = _dry_run_result(
        "mark_messages_read",
        chat_jid=chat_jid,
        message_ids=message_ids,
        sender_jid=sender_jid,
        timestamp=timestamp,
    )
    if dry_run:
        return dry_run
    success, status_message = whatsapp_mark_messages_read(message_ids, chat_jid, sender_jid, timestamp)
    return {"success": success, "message": status_message}


@mcp.tool()
def send_file(recipient: str, media_path: str, caption: str = "") -> dict[str, Any]:
    """Send a file (image, video, document) via WhatsApp, optionally with a caption.

    When `caption` is provided, the file and text arrive as a single
    attachment-with-caption message (one bubble in the WA UI), instead of
    needing a separate follow-up send_message call. For group chats use the JID.
    The server may put an operator-configured label in the caption.

    Args:
        recipient: Either a phone number with country code (no + or symbols),
                 or a JID (e.g., "123456789@s.whatsapp.net" or "123456789@g.us")
        media_path: Absolute path to the media file (image, video, document)
        caption: Optional text rendered with the file as a caption. Omit for a
                 bare attachment.

    Returns:
        A dictionary containing success status and a status message
    """
    if recipient:
        try:
            recipient = _checked_chat(recipient, _allowed_chats())
        except (access_policy.ChatNotAllowedError, ValueError) as exc:
            return {"success": False, "message": str(exc)}

    prefix = _send_prefix()
    if prefix:
        # The caption is the only text an attachment carries, so it holds the label.
        caption = access_policy.label_message(caption, prefix) if caption.strip() else prefix.strip()

    dry_run = _dry_run_result("send_file", recipient=recipient, media_path=media_path, caption=caption)
    if dry_run:
        return dry_run

    # Call the whatsapp_send_file function
    success, status_message = whatsapp_send_file(recipient, media_path, caption)
    return {"success": success, "message": status_message}


@mcp.tool()
def send_audio_message(recipient: str, media_path: str) -> dict[str, Any]:
    """Send any audio file as a WhatsApp audio message to the specified recipient. For group messages use the JID. If it errors due to ffmpeg not being installed, use send_file instead.

    Args:
        recipient: The recipient - either a phone number with country code but no + or other symbols,
                 or a JID (e.g., "123456789@s.whatsapp.net" or a group JID like "123456789@g.us")
        media_path: The absolute path to the audio file to send (will be converted to Opus .ogg if it's not a .ogg file)

    Returns:
        A dictionary containing success status and a status message
    """
    if recipient:
        try:
            recipient = _checked_chat(recipient, _allowed_chats())
        except (access_policy.ChatNotAllowedError, ValueError) as exc:
            return {"success": False, "message": str(exc)}

    if _send_prefix():
        # Voice notes have no caption, so the label could not travel with it.
        return {
            "success": False,
            "message": (
                f"Voice messages cannot carry the {access_policy.SEND_PREFIX_ENV} label; "
                "send a text message or a file with a caption instead."
            ),
        }

    dry_run = _dry_run_result("send_audio_message", recipient=recipient, media_path=media_path)
    if dry_run:
        return dry_run

    success, status_message = whatsapp_audio_voice_message(recipient, media_path)
    return {"success": success, "message": status_message}


@mcp.tool()
def download_media(message_id: str, chat_jid: str) -> dict[str, Any]:
    """Download media from a WhatsApp message and get the local file path.

    Args:
        message_id: The ID of the message containing the media
        chat_jid: The JID of the chat containing the message

    Returns:
        A dictionary containing success status, a status message, and the file path if successful
    """
    try:
        chat_jid = _checked_chat(chat_jid, _allowed_chats())
    except (access_policy.ChatNotAllowedError, ValueError) as exc:
        return {"success": False, "message": str(exc)}

    file_path = whatsapp_download_media(message_id, chat_jid)

    if file_path:
        return {"success": True, "message": "Media downloaded successfully", "file_path": file_path}
    else:
        return {"success": False, "message": "Failed to download media"}


@mcp.tool()
def view_media(
    message_id: str,
    chat_jid: str,
    max_dimension: PreviewDimension = media_preview.DEFAULT_MAX_DIMENSION,
) -> Any:
    """View the media of a WhatsApp message as an image.

    download_media only returns a local file path, which a client without
    filesystem access cannot open. This returns the picture itself instead.
    Videos return their first frame, which is enough to tell what was sent.
    Both are downscaled so a single photo cannot flood the context. Voice notes
    are not images — use transcribe_audio or read the transcript from the
    message content with list_messages.

    Args:
        message_id: The ID of the message containing the media
        chat_jid: The JID of the chat containing the message
        max_dimension: Longest edge of the returned image in pixels (default 1024)

    Returns:
        Image content on success, otherwise a dictionary explaining why not
    """
    try:
        media_preview.validate_max_dimension(max_dimension)
    except media_preview.PreviewError as exc:
        return {"success": False, "message": str(exc)}

    try:
        chat_jid = _checked_chat(chat_jid, _allowed_chats())
    except (access_policy.ChatNotAllowedError, ValueError) as exc:
        return {"success": False, "message": str(exc)}

    file_path = whatsapp_download_media(message_id, chat_jid)
    if not file_path:
        return {"success": False, "message": "Failed to download media"}

    with tempfile.TemporaryDirectory() as work_dir:
        try:
            data, image_format = media_preview.render_preview(file_path, max_dimension=max_dimension, work_dir=work_dir)
        except media_preview.PreviewError as exc:
            return {"success": False, "message": str(exc), "file_path": file_path}

    return Image(data=data, format=image_format)


@mcp.tool()
def transcribe_audio(message_id: str, chat_jid: str, force: bool = False) -> dict[str, Any]:
    """Transcribe a WhatsApp voice note and return its text.

    Runs whisper.cpp locally by default, or sends audio to the operator's
    configured OpenAI-compatible endpoint. The transcript is also written into
    the message's empty content field, so afterwards it is readable through list_messages by any
    client — including one with no filesystem access — without transcribing
    again.

    Call this for a voice note whose content field is still empty. Requires
    whisper.cpp, FFmpeg, and WHISPER_MODEL for the default provider; alternatively
    configure WHATSAPP_TRANSCRIPTION_PROVIDER=openai_compatible, URL and MODEL.

    Args:
        message_id: The ID of the message containing the voice note
        chat_jid: The JID of the chat containing the message
        force: Transcribe again even when a transcript is already stored

    Returns:
        A dictionary with success status and the transcript
    """
    try:
        chat_jid = _checked_chat(chat_jid, _allowed_chats())
    except (access_policy.ChatNotAllowedError, ValueError) as exc:
        return {"success": False, "message": str(exc)}

    if not force:
        existing = transcription.stored_transcript(MESSAGES_DB_PATH, message_id, chat_jid)
        if existing:
            return {"success": True, "message": "Transcript already stored", "transcript": existing}

    # WhatsApp expires media server-side after a few weeks, so the file has to
    # be on disk. This is a no-op when the bridge already downloaded it.
    file_path = whatsapp_download_media(message_id, chat_jid)
    if not file_path:
        return {
            "success": False,
            "message": (
                "Could not obtain the audio file. WhatsApp expires media after a while, "
                "so an old voice note may no longer be downloadable."
            ),
        }
    if not transcription.is_audio(file_path):
        return {
            "success": False,
            "message": "This message is not audio. Use download_media instead.",
            "file_path": file_path,
        }

    try:
        provider = transcription.provider_name()
        model = transcription.configured_model(provider)
        with tempfile.TemporaryDirectory() as work_dir:
            text = transcription.transcribe_file(file_path, work_dir, model=model, provider=provider)
    except transcription.TranscriptionError as exc:
        return {"success": False, "message": str(exc)}

    if not transcription.store_transcript(MESSAGES_DB_PATH, message_id, chat_jid, text, model, provider=provider):
        # The words are worth returning even when the row could not be updated,
        # but say so: without the row, list_messages will not show them.
        return {
            "success": True,
            "message": "Transcribed, but the transcript could not be stored on the message row",
            "transcript": text,
        }

    return {
        "success": True,
        "message": "Transcribed",
        "transcript": f"{transcription.label(model, provider)}{text}",
    }


def apply_enabled_tools(server: FastMCP, raw: str | None) -> frozenset[str] | None:
    """Unregister every tool that WHATSAPP_ENABLED_TOOLS does not list.

    Returns the enabled tool names, or None when the variable is unset and
    every tool stays available. Raises ValueError for unknown tool names.
    """
    available = [tool.name for tool in asyncio.run(server.list_tools())]
    enabled = access_policy.resolve_enabled_tools(raw, available)
    if enabled is not None:
        for name in available:
            if name not in enabled:
                server.remove_tool(name)
    return enabled


def allowlist_warnings(allowed: frozenset[str] | None) -> list[str]:
    """Startup warnings for allowlist entries that match no chat in messages.db.

    Such an entry is a contact who has not written yet or a chat the agent will
    never see, most often a number written in national format; only the
    operator can tell which. Nothing is reported while messages.db is unreadable.
    """
    if not allowed:
        return []
    existing = whatsapp.existing_chat_jids(access_policy.expand_lid_aliases(allowed, whatsapp.WHATSMEOW_DB_PATH))
    if existing is None:
        return []
    warnings = []
    for jid in access_policy.unmatched_allowlist_entries(allowed, whatsapp.WHATSMEOW_DB_PATH, existing):
        if jid.endswith(f"@{access_policy.USER_SERVER}"):
            hint = "check that the number starts with the country code"
        else:
            hint = "check the JID"
        warnings.append(
            f"Warning: {access_policy.ALLOWED_JIDS_ENV} entry {jid} matches no chat in messages.db; "
            f"if this chat has messages, {hint}."
        )
    return warnings


def describe_guardrails(
    allowed: frozenset[str] | None,
    prefix: str,
    enabled_tools: frozenset[str] | None,
    dry_run: bool = False,
) -> str | None:
    """One-line startup summary of the active guardrails, or None if none are set."""
    if allowed is None and not prefix and enabled_tools is None and not dry_run:
        return None
    parts = [
        f"{len(allowed)} allowlisted chat(s)" if allowed is not None else "all chats",
        "send prefix on" if prefix else "send prefix off",
        f"tools: {', '.join(sorted(enabled_tools))}" if enabled_tools is not None else "all tools",
    ]
    if dry_run:
        parts.append("DRY RUN: nothing is sent")
    return "WhatsApp MCP guardrails: " + "; ".join(parts)


def shutdown_handler(signum, frame):
    """Handle shutdown signals gracefully to prevent zombie processes."""
    sys.exit(0)


if __name__ == "__main__":
    # Capture before any await — os.getppid() is dynamic.
    parent_pid = os.getppid()
    # Register signal handlers for clean shutdown
    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    # Resolve the transport first: host/port are only used (and validated) for the
    # network transports, so a bad WHATSAPP_MCP_PORT can't break a stdio launch.
    # The localhost default keeps a remote server unreachable until explicitly opened up.
    try:
        transport = resolve_transport(os.getenv("WHATSAPP_MCP_TRANSPORT"))
        if transport != "stdio":
            mcp.settings.host = resolve_host(os.getenv("WHATSAPP_MCP_HOST"))
            mcp.settings.port = resolve_port(os.getenv("WHATSAPP_MCP_PORT"))
        # A misconfigured guardrail stops the server here instead of surfacing
        # on the agent's first tool call — or, worse, being silently ignored.
        allowed_chats = access_policy.parse_allowlist(os.getenv(access_policy.ALLOWED_JIDS_ENV))
        dry_run = access_policy.resolve_dry_run(os.getenv(access_policy.DRY_RUN_ENV))
        enabled_tools = apply_enabled_tools(mcp, os.getenv(access_policy.ENABLED_TOOLS_ENV))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    # Logged once every setting has been validated, so a refused start never
    # claims to be listening. stdout is reserved for the protocol on stdio; log
    # startup to stderr.
    if transport != "stdio":
        print(
            f"WhatsApp MCP server listening on {mcp.settings.host}:{mcp.settings.port} via {transport}",
            file=sys.stderr,
        )
    for warning in allowlist_warnings(allowed_chats):
        print(warning, file=sys.stderr)
    guardrails = describe_guardrails(allowed_chats, _send_prefix(), enabled_tools, dry_run)
    if guardrails:
        print(guardrails, file=sys.stderr)

    if transport == "stdio":
        install_stdio_parent_watchdog("WHATSAPP_PARENT_WATCHDOG_S", parent_pid=parent_pid)
    mcp.run(transport=transport)
