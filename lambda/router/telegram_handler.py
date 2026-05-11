"""Telegram webhook handler."""

import json
import logging
import re
import threading
import time
from urllib import request as urllib_request
from urllib.parse import quote

from shared import (
    ALLOWED_IMAGE_TYPES, MAX_IMAGE_BYTES,
    _get_telegram_token, _get_webhook_secret,
    _upload_image_to_s3, _build_structured_message,
    _extract_text_from_content_blocks, _extract_screenshots, _fetch_s3_image,
    _is_bind_command, _is_link_command,
    resolve_user, get_or_create_session, create_bind_code, redeem_bind_code,
    invoke_agent_runtime,
)

logger = logging.getLogger()


# ---------------------------------------------------------------------------
# Webhook validation
# ---------------------------------------------------------------------------

def validate_telegram_webhook(headers):
    """Validate X-Telegram-Bot-Api-Secret-Token. Fail-closed if not configured."""
    webhook_secret = _get_webhook_secret()
    if not webhook_secret:
        logger.error("WEBHOOK_SECRET_ID not configured — rejecting request (fail-closed)")
        return False
    token = headers.get("x-telegram-bot-api-secret-token", "")
    if not token:
        logger.warning("Telegram webhook missing X-Telegram-Bot-Api-Secret-Token header")
        return False
    if not hmac_compare(token, webhook_secret):
        logger.warning("Telegram webhook secret token mismatch")
        return False
    return True


def hmac_compare(a, b):
    import hmac as _hmac
    return _hmac.compare_digest(a, b)


# ---------------------------------------------------------------------------
# Message senders
# ---------------------------------------------------------------------------

def _markdown_to_telegram_html(text):
    """Convert common Markdown to Telegram-compatible HTML."""
    if not text:
        return text

    placeholders = []

    def _placeholder(content):
        idx = len(placeholders)
        placeholders.append(content)
        return f"\x00PH{idx}\x00"

    # 1. Fenced code blocks
    text = re.sub(
        r"```\w*\n?(.*?)```",
        lambda m: _placeholder(
            "<pre>{}</pre>".format(
                m.group(1).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            )
        ),
        text, flags=re.DOTALL,
    )

    # 2. Markdown tables → monospace <pre>
    def _convert_table(m):
        lines = m.group(0).strip().split("\n")
        rows = []
        for line in lines:
            stripped = line.strip().strip("|").strip()
            if stripped and not re.match(r"^[\s|:-]+$", stripped):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                rows.append(cells)
        if not rows:
            return m.group(0)
        col_count = max(len(r) for r in rows)
        widths = [0] * col_count
        for row in rows:
            for i, cell in enumerate(row):
                if i < col_count:
                    plain = re.sub(r"\*\*(.+?)\*\*", r"\1", cell)
                    widths[i] = max(widths[i], len(plain))
        formatted = []
        for ri, row in enumerate(rows):
            parts = []
            for i in range(col_count):
                cell = row[i] if i < len(row) else ""
                plain = re.sub(r"\*\*(.+?)\*\*", r"\1", cell)
                pad = widths[i] - len(plain) + len(cell)
                parts.append(cell.ljust(pad))
            formatted.append("  ".join(parts))
            if ri == 0:
                formatted.append("  ".join("─" * w for w in widths))
        table_text = "\n".join(formatted)
        table_text = table_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        table_text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", table_text)
        return _placeholder(f"<pre>{table_text}</pre>")

    text = re.sub(r"(?:^\|.+\|[ \t]*$\n?){2,}", _convert_table, text, flags=re.MULTILINE)

    # 3. Inline code
    text = re.sub(
        r"`([^`\n]+)`",
        lambda m: _placeholder(
            "<code>{}</code>".format(
                m.group(1).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            )
        ),
        text,
    )

    # 4. HTML-escape remaining text
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    # 5. Markdown → HTML
    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)

    def _safe_link(m):
        link_text, link_url = m.group(1), m.group(2)
        if re.match(r'^(https?://|tg://|mailto:)', link_url):
            return f'<a href="{link_url}">{link_text}</a>'
        return m.group(0)

    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _safe_link, text)
    text = re.sub(r"^&gt;\s?(.+)$", r"<blockquote>\1</blockquote>", text, flags=re.MULTILINE)
    text = text.replace("</blockquote>\n<blockquote>", "\n")
    text = re.sub(r"^[-=*]{3,}\s*$", "———", text, flags=re.MULTILINE)

    # 6. Re-insert placeholders
    for idx, content in enumerate(placeholders):
        text = text.replace(f"\x00PH{idx}\x00", content)

    return text


def send_telegram_message(chat_id, text, token):
    """Send a message via Telegram Bot API (Markdown→HTML, fallback to plain text)."""
    if not token:
        logger.error("No Telegram token available")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    html_text = _markdown_to_telegram_html(text)
    data = json.dumps({"chat_id": chat_id, "text": html_text, "parse_mode": "HTML"}).encode()
    req = urllib_request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        urllib_request.urlopen(req, timeout=10)
        return
    except Exception as e:
        logger.warning("Telegram HTML send failed (retrying as plain text): %s", e)

    data = json.dumps({"chat_id": chat_id, "text": text}).encode()
    req = urllib_request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        urllib_request.urlopen(req, timeout=10)
    except Exception as e:
        logger.error("Failed to send Telegram message to %s: %s", chat_id, e)


def send_telegram_typing(chat_id, token):
    if not token:
        return
    url = f"https://api.telegram.org/bot{token}/sendChatAction"
    data = json.dumps({"chat_id": chat_id, "action": "typing"}).encode()
    req = urllib_request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        urllib_request.urlopen(req, timeout=5)
    except Exception:
        pass


def _periodic_typing(chat_id, token, stop_event, interval=4, notify_after_s=30):
    """Send typing indicator every interval seconds; send progress message after notify_after_s."""
    notified = False
    elapsed = 0
    while not stop_event.wait(timeout=interval):
        elapsed += interval
        send_telegram_typing(chat_id, token)
        if not notified and elapsed >= notify_after_s:
            send_telegram_message(
                chat_id,
                "\u23f3 Working on your request \u2014 this may take a few minutes. "
                "I'll send the full response when it's ready.",
                token,
            )
            notified = True


def _send_telegram_photo(chat_id, image_bytes, caption, token):
    """Send a photo to Telegram via multipart form data. Returns True on success."""
    boundary = "----FormBoundary" + str(int(time.time()))
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}"
    ]
    if caption:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}"
        )
    text_body = "\r\n".join(parts) + "\r\n"
    photo_header = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
        f"filename=\"screenshot.png\"\r\nContent-Type: image/png\r\n\r\n"
    )
    body = text_body.encode() + photo_header.encode() + image_bytes + f"\r\n--{boundary}--\r\n".encode()
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    req = urllib_request.Request(
        url, data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        urllib_request.urlopen(req, timeout=15)
        return True
    except Exception as e:
        logger.error("Failed to send Telegram photo: %s", e)
        return False


# ---------------------------------------------------------------------------
# Image download
# ---------------------------------------------------------------------------

def _download_telegram_image(message, token):
    """Download best-resolution photo or image document. Returns (bytes, content_type, filename)."""
    file_id = None
    content_type = "image/jpeg"

    photos = message.get("photo")
    if photos and isinstance(photos, list):
        file_id = photos[-1].get("file_id")

    if not file_id:
        doc = message.get("document", {})
        mime = doc.get("mime_type", "")
        if mime in ALLOWED_IMAGE_TYPES:
            file_id = doc.get("file_id")
            content_type = mime

    if not file_id:
        return None, None, None

    try:
        safe_file_id = quote(str(file_id), safe="")
        url = f"https://api.telegram.org/bot{token}/getFile?file_id={safe_file_id}"
        resp = urllib_request.urlopen(urllib_request.Request(url), timeout=15)
        data = json.loads(resp.read().decode("utf-8"))
        file_path = data.get("result", {}).get("file_path", "")
        if not file_path:
            logger.warning("Telegram getFile returned no file_path for file_id=%s", file_id)
            return None, None, None

        file_size = data.get("result", {}).get("file_size", 0)
        if file_size > MAX_IMAGE_BYTES:
            logger.warning("Telegram file too large: %d bytes", file_size)
            return None, None, None

        download_url = f"https://api.telegram.org/file/bot{token}/{file_path}"
        resp = urllib_request.urlopen(urllib_request.Request(download_url), timeout=15)
        image_bytes = resp.read()
        filename = file_path.split("/")[-1] if "/" in file_path else file_path
        return image_bytes, content_type, filename
    except Exception as e:
        logger.error("Telegram image download failed: %s", e)
        return None, None, None


# ---------------------------------------------------------------------------
# Webhook handler
# ---------------------------------------------------------------------------

def handle_telegram(body):
    """Process a Telegram webhook update."""
    update = json.loads(body) if isinstance(body, str) else body
    message = update.get("message", {})
    text = message.get("text", "") or message.get("caption", "")
    chat_id = message.get("chat", {}).get("id")
    user = message.get("from", {})
    user_id_tg = str(user.get("id", ""))
    display_name = user.get("first_name", "") or user.get("username", "")

    has_image = bool(
        message.get("photo")
        or (message.get("document", {}).get("mime_type", "") in ALLOWED_IMAGE_TYPES)
    )

    if not chat_id or not user_id_tg or (not text and not has_image):
        logger.info("Telegram: ignoring non-text/non-image or missing-user message")
        return

    if len(user_id_tg) > 128:
        logger.warning("Telegram channel_user_id too long (%d chars), rejecting", len(user_id_tg))
        return

    token = _get_telegram_token()
    actor_id = f"telegram:{user_id_tg}"

    is_bind, code = _is_bind_command(text)
    if is_bind:
        _, success = redeem_bind_code(code, "telegram", user_id_tg, display_name)
        msg = "Accounts linked successfully! Your sessions are now unified." if success \
            else "Invalid or expired link code. Please try again."
        send_telegram_message(chat_id, msg, token)
        return

    resolved_user_id, _ = resolve_user("telegram", user_id_tg, display_name)
    if resolved_user_id is None:
        send_telegram_message(
            chat_id,
            f"Sorry, this bot is private and requires an invitation.\n\n"
            f"Your ID: `telegram:{user_id_tg}`\n\n"
            f"Send this ID to the bot admin to request access.",
            token,
        )
        return

    if _is_link_command(text):
        code = create_bind_code(resolved_user_id)
        send_telegram_message(
            chat_id,
            f"Your link code is: `{code}`\n\nEnter this code on another channel within 10 minutes "
            f"by typing: `link {code}`",
            token,
        )
        return

    send_telegram_typing(chat_id, token)

    agent_message = text
    if has_image:
        namespace = actor_id.replace(":", "_")
        image_bytes, content_type, _ = _download_telegram_image(message, token)
        if image_bytes:
            s3_key = _upload_image_to_s3(image_bytes, namespace, content_type)
            if s3_key:
                agent_message = _build_structured_message(text, s3_key, content_type)
            else:
                send_telegram_message(chat_id, "Sorry, I couldn't process that image. Please try again.", token)
                return
        else:
            send_telegram_message(chat_id, "Sorry, I couldn't download that image. Please try again.", token)
            return

    session_id = get_or_create_session(resolved_user_id)
    image_count = 0 if isinstance(agent_message, str) else len(agent_message.get("images", []))
    logger.info("Telegram: user=%s actor=%s session=%s text_len=%d images=%d",
                resolved_user_id, actor_id, session_id, len(text), image_count)

    stop_typing = threading.Event()
    typing_thread = threading.Thread(
        target=_periodic_typing, args=(chat_id, token, stop_typing), daemon=True
    )
    typing_thread.start()
    try:
        result = invoke_agent_runtime(session_id, resolved_user_id, actor_id, "telegram", agent_message)
    finally:
        stop_typing.set()
        typing_thread.join(timeout=2)

    response_text = _extract_text_from_content_blocks(
        result.get("response", "Sorry, I couldn't process your message.")
    )

    # Deliver screenshots if present
    namespace = actor_id.replace(":", "_")
    response_text, screenshot_keys = _extract_screenshots(response_text)
    for s3_key in screenshot_keys:
        img = _fetch_s3_image(s3_key, namespace)
        if img:
            _send_telegram_photo(chat_id, img, None, token)

    logger.info("Response to send (len=%d): %s", len(response_text), response_text[:2000])
    if response_text:
        for i in range(0, len(response_text), 4096):
            send_telegram_message(chat_id, response_text[i:i + 4096], token)
    logger.info("Telegram response sent to chat_id=%s", chat_id)
