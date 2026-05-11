"""Slack webhook handler."""

import hashlib
import hmac
import json
import logging
import threading
import time
from urllib import request as urllib_request

from shared import (
    ALLOWED_IMAGE_TYPES, MAX_IMAGE_BYTES,
    _get_slack_tokens,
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

def validate_slack_webhook(headers, body):
    """Validate X-Slack-Signature HMAC-SHA256. Fail-closed if not configured."""
    _, signing_secret = _get_slack_tokens()
    if not signing_secret:
        logger.error("Slack signing secret not configured — rejecting request (fail-closed)")
        return False

    timestamp = headers.get("x-slack-request-timestamp", "")
    signature = headers.get("x-slack-signature", "")
    if not timestamp or not signature:
        logger.warning("Slack webhook missing timestamp or signature headers")
        return False

    try:
        if abs(time.time() - int(timestamp)) > 300:
            logger.warning("Slack webhook timestamp too old (replay attack prevention)")
            return False
    except (ValueError, TypeError):
        logger.warning("Slack webhook invalid timestamp: %s", timestamp)
        return False

    sig_basestring = f"v0:{timestamp}:{body}"
    expected = "v0=" + hmac.new(
        signing_secret.encode("utf-8"),
        sig_basestring.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        logger.warning("Slack webhook signature mismatch")
        return False
    return True


# ---------------------------------------------------------------------------
# Message senders
# ---------------------------------------------------------------------------

def send_slack_message(channel_id, text, bot_token):
    """Send a message via Slack Web API."""
    if not bot_token:
        logger.error("No Slack bot token available")
        return
    url = "https://slack.com/api/chat.postMessage"
    data = json.dumps({"channel": channel_id, "text": text}).encode()
    req = urllib_request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {bot_token}"},
    )
    try:
        urllib_request.urlopen(req, timeout=10)
    except Exception as e:
        logger.error("Failed to send Slack message to %s: %s", channel_id, e)


def _slack_progress_notify(channel_id, bot_token, stop_event, notify_after_s=30):
    """Send a one-time progress message if request takes longer than notify_after_s."""
    if not stop_event.wait(timeout=notify_after_s):
        send_slack_message(
            channel_id,
            "\u23f3 Working on your request \u2014 this may take a few minutes. "
            "I'll send the full response when it's ready.",
            bot_token,
        )


def _send_slack_file(channel_id, image_bytes, bot_token):
    """Upload a screenshot to Slack using the v2 file upload API. Returns True on success."""
    import urllib.parse
    try:
        params = urllib.parse.urlencode({"filename": "screenshot.png", "length": len(image_bytes)})
        req = urllib_request.Request(
            f"https://slack.com/api/files.getUploadURLExternal?{params}",
            headers={"Authorization": f"Bearer {bot_token}"},
        )
        resp = json.loads(urllib_request.urlopen(req, timeout=10).read())
        if not resp.get("ok"):
            logger.error("Slack getUploadURLExternal failed: %s", resp.get("error"))
            return False

        upload_url = resp["upload_url"]
        file_id = resp["file_id"]

        urllib_request.urlopen(
            urllib_request.Request(upload_url, data=image_bytes, method="POST"), timeout=30
        )

        complete_data = json.dumps({"files": [{"id": file_id}], "channel_id": channel_id}).encode()
        complete_req = urllib_request.Request(
            "https://slack.com/api/files.completeUploadExternal",
            data=complete_data,
            headers={"Authorization": f"Bearer {bot_token}", "Content-Type": "application/json"},
        )
        complete_resp = json.loads(urllib_request.urlopen(complete_req, timeout=10).read())
        return complete_resp.get("ok", False)
    except Exception as e:
        logger.error("Failed to send Slack file: %s", e)
        return False


# ---------------------------------------------------------------------------
# Image download
# ---------------------------------------------------------------------------

def _download_slack_file(file_info, bot_token):
    """Download an image file from Slack. Returns (bytes, content_type, filename)."""
    mimetype = file_info.get("mimetype", "")
    if mimetype not in ALLOWED_IMAGE_TYPES:
        return None, None, None

    file_size = file_info.get("size", 0)
    if file_size > MAX_IMAGE_BYTES:
        logger.warning("Slack file too large: %d bytes", file_size)
        return None, None, None

    download_url = file_info.get("url_private_download") or file_info.get("url_private")
    if not download_url:
        logger.warning("Slack file has no download URL")
        return None, None, None

    try:
        req = urllib_request.Request(download_url, headers={"Authorization": f"Bearer {bot_token}"})
        resp = urllib_request.urlopen(req, timeout=15)
        image_bytes = resp.read()
        return image_bytes, mimetype, file_info.get("name", "image")
    except Exception as e:
        logger.error("Slack file download failed: %s", e)
        return None, None, None


# ---------------------------------------------------------------------------
# Webhook handler
# ---------------------------------------------------------------------------

def handle_slack(body, headers=None):
    """Process a Slack Events API webhook."""
    event_data = json.loads(body) if isinstance(body, str) else body

    if event_data.get("type") == "url_verification":
        return {"statusCode": 200, "body": json.dumps({"challenge": event_data["challenge"]})}

    if headers and headers.get("x-slack-retry-num"):
        logger.info("Slack: ignoring retry %s", headers.get("x-slack-retry-num"))
        return {"statusCode": 200, "body": "ok"}

    event = event_data.get("event", {})
    if event.get("type") != "message" or event.get("subtype") not in (None, "file_share"):
        return {"statusCode": 200, "body": "ok"}

    text = event.get("text", "")
    slack_user_id = event.get("user", "")
    channel_id = event.get("channel", "")

    image_files = [
        f for f in (event.get("files") or [])
        if f.get("mimetype", "") in ALLOWED_IMAGE_TYPES
    ]
    has_image = bool(image_files)

    if not slack_user_id or not channel_id or (not text and not has_image):
        return {"statusCode": 200, "body": "ok"}

    if len(slack_user_id) > 128:
        logger.warning("Slack channel_user_id too long (%d chars), rejecting", len(slack_user_id))
        return {"statusCode": 400, "body": "Invalid user ID"}

    if event.get("bot_id"):
        return {"statusCode": 200, "body": "ok"}

    bot_token, _ = _get_slack_tokens()
    actor_id = f"slack:{slack_user_id}"

    is_bind, code = _is_bind_command(text)
    if is_bind:
        _, success = redeem_bind_code(code, "slack", slack_user_id)
        msg = "Accounts linked successfully! Your sessions are now unified." if success \
            else "Invalid or expired link code. Please try again."
        send_slack_message(channel_id, msg, bot_token)
        return {"statusCode": 200, "body": "ok"}

    resolved_user_id, _ = resolve_user("slack", slack_user_id)
    if resolved_user_id is None:
        send_slack_message(
            channel_id,
            f"Sorry, this bot is private and requires an invitation.\n\n"
            f"Your ID: `slack:{slack_user_id}`\n\n"
            f"Send this ID to the bot admin to request access.",
            bot_token,
        )
        return {"statusCode": 200, "body": "ok"}

    if _is_link_command(text):
        code = create_bind_code(resolved_user_id)
        send_slack_message(
            channel_id,
            f"Your link code is: `{code}`\n\nEnter this code on another channel within 10 minutes "
            f"by typing: `link {code}`",
            bot_token,
        )
        return {"statusCode": 200, "body": "ok"}

    agent_message = text
    if has_image:
        namespace = actor_id.replace(":", "_")
        image_bytes, content_type, _ = _download_slack_file(image_files[0], bot_token)
        if image_bytes:
            s3_key = _upload_image_to_s3(image_bytes, namespace, content_type)
            if s3_key:
                agent_message = _build_structured_message(text, s3_key, content_type)
            else:
                send_slack_message(channel_id, "Sorry, I couldn't process that image. Please try again.", bot_token)
                return {"statusCode": 200, "body": "ok"}
        else:
            send_slack_message(channel_id, "Sorry, I couldn't download that image. Please try again.", bot_token)
            return {"statusCode": 200, "body": "ok"}

    session_id = get_or_create_session(resolved_user_id)
    logger.info("Slack: user=%s actor=%s session=%s msg_len=%d has_image=%s",
                resolved_user_id, actor_id, session_id, len(text), has_image)

    stop_notify = threading.Event()
    notify_thread = threading.Thread(
        target=_slack_progress_notify, args=(channel_id, bot_token, stop_notify), daemon=True
    )
    notify_thread.start()
    try:
        result = invoke_agent_runtime(session_id, resolved_user_id, actor_id, "slack", agent_message)
    finally:
        stop_notify.set()
        notify_thread.join(timeout=2)

    response_text = _extract_text_from_content_blocks(
        result.get("response", "Sorry, I couldn't process your message.")
    )

    # Deliver screenshots if present
    namespace = actor_id.replace(":", "_")
    response_text, screenshot_keys = _extract_screenshots(response_text)
    for s3_key in screenshot_keys:
        img = _fetch_s3_image(s3_key, namespace)
        if img:
            _send_slack_file(channel_id, img, bot_token)

    send_slack_message(channel_id, response_text, bot_token)
    return {"statusCode": 200, "body": "ok"}
