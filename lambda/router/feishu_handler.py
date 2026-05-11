"""Feishu webhook handler."""

import hashlib
import json
import logging
import re
import threading
import time
from urllib import request as urllib_request

from shared import (
    ALLOWED_IMAGE_TYPES, FEISHU_API_DOMAIN,
    _get_feishu_credentials, _get_feishu_tenant_token,
    _upload_image_to_s3, _build_structured_message,
    _extract_text_from_content_blocks,
    _is_bind_command, _is_link_command,
    resolve_user, get_or_create_session, create_bind_code, redeem_bind_code,
    invoke_agent_runtime,
)

logger = logging.getLogger()


# ---------------------------------------------------------------------------
# Webhook validation & decryption
# ---------------------------------------------------------------------------

def validate_feishu_webhook(headers, body_bytes):
    """Validate X-Lark-Signature SHA-256. Fail-closed if encrypt_key not configured."""
    _, _, _, encrypt_key = _get_feishu_credentials()
    if not encrypt_key:
        logger.error("Feishu encrypt_key not configured — rejecting request (fail-closed)")
        return False

    timestamp = headers.get("x-lark-request-timestamp", "")
    nonce = headers.get("x-lark-request-nonce", "")
    signature = headers.get("x-lark-signature", "")
    if not timestamp or not nonce or not signature:
        logger.warning("Feishu webhook missing signature headers")
        return False

    body_b = body_bytes if isinstance(body_bytes, bytes) else body_bytes.encode("utf-8")
    content = f"{timestamp}{nonce}{encrypt_key}".encode() + body_b
    expected = hashlib.sha256(content).hexdigest()

    if not _hmac_compare(expected, signature):
        logger.warning("Feishu webhook signature mismatch")
        return False
    return True


def _hmac_compare(a, b):
    import hmac
    return hmac.compare_digest(a, b)


def _aes_cbc_decrypt(key, iv, data):
    """AES-256-CBC decryption via system OpenSSL (libcrypto)."""
    import ctypes
    import ctypes.util

    libcrypto_name = ctypes.util.find_library("crypto")
    if not libcrypto_name:
        for path in ("/usr/lib64/libcrypto.so", "/usr/lib/libcrypto.so"):
            try:
                libcrypto = ctypes.CDLL(path)
                break
            except OSError:
                continue
        else:
            raise RuntimeError("libcrypto not found")
    else:
        libcrypto = ctypes.CDLL(libcrypto_name)

    libcrypto.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    libcrypto.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    libcrypto.EVP_DecryptInit_ex.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p,
    ]
    libcrypto.EVP_DecryptInit_ex.restype = ctypes.c_int
    libcrypto.EVP_DecryptUpdate.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int,
    ]
    libcrypto.EVP_DecryptUpdate.restype = ctypes.c_int
    libcrypto.EVP_DecryptFinal_ex.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int),
    ]
    libcrypto.EVP_DecryptFinal_ex.restype = ctypes.c_int
    libcrypto.EVP_aes_256_cbc.restype = ctypes.c_void_p
    libcrypto.EVP_aes_256_cbc.argtypes = []

    ctx = libcrypto.EVP_CIPHER_CTX_new()
    if not ctx:
        raise RuntimeError("EVP_CIPHER_CTX_new failed")
    try:
        cipher_type = libcrypto.EVP_aes_256_cbc()
        if libcrypto.EVP_DecryptInit_ex(ctx, cipher_type, None, key, iv) != 1:
            raise RuntimeError("EVP_DecryptInit_ex failed")
        out_buf = ctypes.create_string_buffer(len(data) + 16)
        out_len = ctypes.c_int(0)
        if libcrypto.EVP_DecryptUpdate(ctx, out_buf, ctypes.byref(out_len), data, len(data)) != 1:
            raise RuntimeError("EVP_DecryptUpdate failed")
        total = out_len.value
        final_buf = ctypes.create_string_buffer(16)
        final_len = ctypes.c_int(0)
        if libcrypto.EVP_DecryptFinal_ex(ctx, final_buf, ctypes.byref(final_len)) != 1:
            raise RuntimeError("EVP_DecryptFinal_ex failed — bad padding or wrong key")
        return out_buf.raw[:total] + final_buf.raw[:final_len.value]
    finally:
        libcrypto.EVP_CIPHER_CTX_free(ctx)


def _decrypt_feishu_event(encrypted_body):
    """Decrypt AES-256-CBC encrypted Feishu event body. Returns decrypted JSON string or None."""
    import base64

    _, _, _, encrypt_key = _get_feishu_credentials()
    if not encrypt_key:
        logger.error("Feishu encrypt_key not set — cannot decrypt")
        return None

    try:
        data = json.loads(encrypted_body) if isinstance(encrypted_body, str) else encrypted_body
        cipher_text = base64.b64decode(data["encrypt"])
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.error("Feishu decrypt: bad input — %s", e)
        return None

    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    iv = cipher_text[:16]
    encrypted = cipher_text[16:]

    try:
        decrypted = _aes_cbc_decrypt(key, iv, encrypted)
    except RuntimeError as e:
        logger.error("Feishu decrypt failed: %s", e)
        return None

    return decrypted.decode("utf-8")


# ---------------------------------------------------------------------------
# Message senders
# ---------------------------------------------------------------------------

def send_feishu_message(chat_id, text):
    """Send a message via Feishu Bot API."""
    token = _get_feishu_tenant_token()
    if not token:
        logger.error("No Feishu tenant_access_token available")
        return

    url = f"{FEISHU_API_DOMAIN}/open-apis/im/v1/messages?receive_id_type=chat_id"
    MAX_FEISHU_TEXT_LEN = 20000
    chunks = ([text[i:i + MAX_FEISHU_TEXT_LEN] for i in range(0, len(text), MAX_FEISHU_TEXT_LEN)]
              if len(text) > MAX_FEISHU_TEXT_LEN else [text])

    for chunk in chunks:
        data = json.dumps({
            "receive_id": chat_id,
            "msg_type": "text",
            "content": json.dumps({"text": chunk}),
        }).encode()
        req = urllib_request.Request(url, data=data, headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
        })
        try:
            urllib_request.urlopen(req, timeout=10)
        except Exception as e:
            logger.error("Failed to send Feishu message to %s: %s", chat_id, e)


def _feishu_progress_notify(chat_id, stop_event, notify_after_s=30):
    if not stop_event.wait(timeout=notify_after_s):
        send_feishu_message(chat_id, "\u23f3 正在处理你的请求，可能需要几分钟。完成后会发送完整回复。")


# ---------------------------------------------------------------------------
# Image download
# ---------------------------------------------------------------------------

def _download_feishu_image(content_str, msg_type):
    """Download image from Feishu API using image_key. Returns (bytes, content_type, filename)."""
    if msg_type != "image":
        return None, None, None

    try:
        content = json.loads(content_str) if isinstance(content_str, str) else content_str
        image_key = content.get("image_key", "")
    except (json.JSONDecodeError, TypeError):
        return None, None, None

    if not image_key:
        return None, None, None

    token = _get_feishu_tenant_token()
    if not token:
        return None, None, None

    url = f"{FEISHU_API_DOMAIN}/open-apis/im/v1/images/{image_key}"
    req = urllib_request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        resp = urllib_request.urlopen(req, timeout=30)
        content_type = resp.headers.get("Content-Type", "image/jpeg")
        image_bytes = resp.read(4 * 1024 * 1024)
        if content_type not in ALLOWED_IMAGE_TYPES:
            logger.warning("Feishu image type %s not in allowed list", content_type)
            return None, None, None
        ext = content_type.split("/")[-1].split(";")[0]
        return image_bytes, content_type, f"feishu_{image_key}.{ext}"
    except Exception as e:
        logger.error("Failed to download Feishu image %s: %s", image_key, e)
        return None, None, None


# ---------------------------------------------------------------------------
# Webhook handler
# ---------------------------------------------------------------------------

def handle_feishu(body, headers=None):
    """Process a Feishu Events API webhook."""
    event_data = json.loads(body) if isinstance(body, str) else body

    if "encrypt" in event_data and "header" not in event_data:
        decrypted = _decrypt_feishu_event(event_data)
        if not decrypted:
            logger.error("Feishu: failed to decrypt event")
            return {"statusCode": 200, "body": "ok"}
        event_data = json.loads(decrypted)
        logger.info("Feishu: decrypted event successfully")

    if event_data.get("type") == "url_verification":
        challenge = str(event_data.get("challenge", ""))
        if not re.match(r'^[a-zA-Z0-9_\-\.]{1,200}$', challenge):
            return {"statusCode": 400, "body": "Invalid challenge format"}
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"challenge": challenge}),
        }

    header = event_data.get("header", {})
    event = event_data.get("event", {})
    event_type = header.get("event_type", "")

    if event_type != "im.message.receive_v1":
        logger.info("Feishu: ignoring event type: %s", event_type)
        return {"statusCode": 200, "body": "ok"}

    sender = event.get("sender", {})
    if sender.get("sender_type") != "user":
        return {"statusCode": 200, "body": "ok"}

    sender_id = sender.get("sender_id", {}).get("open_id", "")
    message = event.get("message", {})
    chat_id = message.get("chat_id", "")
    msg_type = message.get("message_type", "")
    content_str = message.get("content", "{}")

    try:
        content = json.loads(content_str)
    except json.JSONDecodeError:
        content = {}

    if msg_type == "text":
        text = content.get("text", "")
    elif msg_type == "image":
        text = ""
    else:
        text = content.get("text", str(content))

    chat_type = message.get("chat_type", "p2p")
    if chat_type == "group":
        for mention in message.get("mentions", []):
            mention_key = mention.get("key", "")
            if mention_key:
                text = text.replace(mention_key, "").strip()

    has_image = msg_type == "image"
    if not sender_id or not chat_id or (not text and not has_image):
        return {"statusCode": 200, "body": "ok"}

    if len(sender_id) > 128:
        logger.warning("Feishu sender_id too long (%d chars), rejecting", len(sender_id))
        return {"statusCode": 400, "body": "Invalid sender ID"}

    actor_id = f"feishu:{sender_id}"

    is_bind, code = _is_bind_command(text)
    if is_bind:
        _, success = redeem_bind_code(code, "feishu", sender_id)
        msg = "Accounts linked successfully! Your sessions are now unified." if success \
            else "Invalid or expired link code. Please try again."
        send_feishu_message(chat_id, msg)
        return {"statusCode": 200, "body": "ok"}

    resolved_user_id, _ = resolve_user("feishu", sender_id)
    if resolved_user_id is None:
        send_feishu_message(
            chat_id,
            f"Sorry, this bot is private and requires an invitation.\n\n"
            f"Your ID: feishu:{sender_id}\n\n"
            f"Send this ID to the bot admin to request access.",
        )
        return {"statusCode": 200, "body": "ok"}

    if _is_link_command(text):
        bind_code = create_bind_code(resolved_user_id)
        send_feishu_message(
            chat_id,
            f"Your link code is: {bind_code}\n\nEnter this code on another channel within 10 minutes "
            f"by typing: link {bind_code}",
        )
        return {"statusCode": 200, "body": "ok"}

    agent_message = text or "hi"
    if has_image:
        namespace = actor_id.replace(":", "_")
        image_bytes, content_type, _ = _download_feishu_image(content_str, msg_type)
        if image_bytes:
            s3_key = _upload_image_to_s3(image_bytes, namespace, content_type)
            if s3_key:
                agent_message = _build_structured_message(text or "What is this image?", s3_key, content_type)
            else:
                send_feishu_message(chat_id, "Sorry, I couldn't process that image. Please try again.")
                return {"statusCode": 200, "body": "ok"}
        else:
            send_feishu_message(chat_id, "Sorry, I couldn't download that image. Please try again.")
            return {"statusCode": 200, "body": "ok"}

    session_id = get_or_create_session(resolved_user_id)
    logger.info("Feishu: user=%s actor=%s session=%s msg_len=%d has_image=%s chat_type=%s",
                resolved_user_id, actor_id, session_id, len(text), has_image, chat_type)

    stop_notify = threading.Event()
    notify_thread = threading.Thread(
        target=_feishu_progress_notify, args=(chat_id, stop_notify), daemon=True
    )
    notify_thread.start()
    try:
        result = invoke_agent_runtime(session_id, resolved_user_id, actor_id, "feishu", agent_message)
    finally:
        stop_notify.set()
        notify_thread.join(timeout=2)

    response_text = _extract_text_from_content_blocks(
        result.get("response", "Sorry, I couldn't process your message.")
    )
    send_feishu_message(chat_id, response_text)
    return {"statusCode": 200, "body": "ok"}
