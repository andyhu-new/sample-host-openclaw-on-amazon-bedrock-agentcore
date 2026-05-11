"""Shared utilities for the Router Lambda — used by all channel handlers."""

import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from urllib import request as urllib_request
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# --- Configuration ---
AGENTCORE_RUNTIME_ARN = os.environ["AGENTCORE_RUNTIME_ARN"]
AGENTCORE_QUALIFIER = os.environ["AGENTCORE_QUALIFIER"]
IDENTITY_TABLE_NAME = os.environ["IDENTITY_TABLE_NAME"]
TELEGRAM_TOKEN_SECRET_ID = os.environ.get("TELEGRAM_TOKEN_SECRET_ID", "")
SLACK_TOKEN_SECRET_ID = os.environ.get("SLACK_TOKEN_SECRET_ID", "")
FEISHU_TOKEN_SECRET_ID = os.environ.get("FEISHU_TOKEN_SECRET_ID", "")
FEISHU_API_DOMAIN = os.environ.get("FEISHU_API_DOMAIN", "https://open.feishu.cn")
WEBUI_TOKEN_SECRET_ID = os.environ.get("WEBUI_TOKEN_SECRET_ID", "")
WEBHOOK_SECRET_ID = os.environ.get("WEBHOOK_SECRET_ID", "")
LAMBDA_FUNCTION_NAME = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "")
AWS_REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
REGISTRATION_OPEN = os.environ.get("REGISTRATION_OPEN", "false").lower() == "true"
LAMBDA_TIMEOUT_SECONDS = int(os.environ.get("LAMBDA_TIMEOUT_SECONDS", "600"))

# --- Clients ---
dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
identity_table = dynamodb.Table(IDENTITY_TABLE_NAME)
agentcore_client = boto3.client(
    "bedrock-agentcore",
    region_name=AWS_REGION,
    config=Config(
        read_timeout=max(LAMBDA_TIMEOUT_SECONDS - 15, 60),
        connect_timeout=10,
        retries={"max_attempts": 0},
    ),
)
lambda_client = boto3.client("lambda", region_name=AWS_REGION)
secrets_client = boto3.client("secretsmanager", region_name=AWS_REGION)
s3_client = boto3.client("s3", region_name=AWS_REGION)

USER_FILES_BUCKET = os.environ.get("USER_FILES_BUCKET", "")

# --- Secret cache (15-min TTL, survives warm invocations) ---
_SECRET_CACHE_TTL_SECONDS = 900
_token_cache = {}

BIND_CODE_TTL_SECONDS = 600

# --- Image constants ---
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_IMAGE_BYTES = 3_750_000
CONTENT_TYPE_TO_EXT = {"image/jpeg": "jpeg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}

# --- Screenshot marker ---
SCREENSHOT_MARKER_RE = re.compile(r"\[SCREENSHOT:([^\]]+)\]")


# ---------------------------------------------------------------------------
# Secret helpers
# ---------------------------------------------------------------------------

def _get_secret(secret_id):
    """Fetch a secret value, cached with a 15-minute TTL."""
    cached = _token_cache.get(secret_id)
    if cached:
        value, fetched_at = cached
        if time.time() - fetched_at < _SECRET_CACHE_TTL_SECONDS:
            return value
    if not secret_id:
        return ""
    try:
        resp = secrets_client.get_secret_value(SecretId=secret_id)
        value = resp["SecretString"]
        _token_cache[secret_id] = (value, time.time())
        return value
    except Exception as e:
        logger.warning("Failed to fetch secret %s: %s", secret_id, e)
        return ""


def _get_webhook_secret():
    return _get_secret(WEBHOOK_SECRET_ID)


def _get_telegram_token():
    return _get_secret(TELEGRAM_TOKEN_SECRET_ID)


def _get_slack_tokens():
    """Return (bot_token, signing_secret) from Slack secret (JSON or plain string)."""
    raw = _get_secret(SLACK_TOKEN_SECRET_ID)
    if not raw:
        return "", ""
    try:
        data = json.loads(raw)
        return data.get("botToken", ""), data.get("signingSecret", "")
    except (json.JSONDecodeError, TypeError):
        return raw, ""


def _get_feishu_credentials():
    """Return (app_id, app_secret, verification_token, encrypt_key) from Feishu secret."""
    raw = _get_secret(FEISHU_TOKEN_SECRET_ID)
    if not raw:
        return "", "", "", ""
    try:
        data = json.loads(raw)
        return (
            data.get("appId", ""),
            data.get("appSecret", ""),
            data.get("verificationToken", ""),
            data.get("encryptKey", ""),
        )
    except (json.JSONDecodeError, TypeError):
        return "", "", "", ""


# Feishu tenant_access_token cache (2h TTL, refresh 5 min early)
_feishu_token_cache = {"token": "", "expires_at": 0}


def _get_feishu_tenant_token():
    """Get or refresh Feishu tenant_access_token."""
    if _feishu_token_cache["token"] and time.time() < _feishu_token_cache["expires_at"] - 300:
        return _feishu_token_cache["token"]

    app_id, app_secret, _, _ = _get_feishu_credentials()
    if not app_id or not app_secret:
        logger.error("Feishu app_id/app_secret not configured")
        return ""

    url = f"{FEISHU_API_DOMAIN}/open-apis/auth/v3/tenant_access_token/internal"
    data = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode()
    req = urllib_request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        resp = urllib_request.urlopen(req, timeout=10)
        result = json.loads(resp.read())
        if result.get("code") == 0:
            token = result["tenant_access_token"]
            expire = result.get("expire", 7200)
            _feishu_token_cache["token"] = token
            _feishu_token_cache["expires_at"] = time.time() + expire
            return token
        logger.error("Feishu token error: code=%s msg=%s", result.get("code"), result.get("msg", ""))
    except Exception as e:
        logger.error("Failed to get Feishu tenant_access_token: %s", e)
    return ""


# ---------------------------------------------------------------------------
# DynamoDB identity helpers
# ---------------------------------------------------------------------------

def is_user_allowed(channel, channel_user_id):
    """Check if a new user is permitted to register."""
    if REGISTRATION_OPEN:
        return True
    channel_key = f"{channel}:{channel_user_id}"
    try:
        resp = identity_table.get_item(Key={"PK": f"ALLOW#{channel_key}", "SK": "ALLOW"})
        if "Item" in resp:
            return True
    except ClientError as e:
        logger.error("Allowlist check failed: %s", e)
    return False


def resolve_user(channel, channel_user_id, display_name=""):
    """Look up or create a user for the given channel identity.

    Returns (user_id, is_new). Returns (None, False) if user is not allowed.
    """
    channel_key = f"{channel}:{channel_user_id}"
    pk = f"CHANNEL#{channel_key}"

    try:
        resp = identity_table.get_item(Key={"PK": pk, "SK": "PROFILE"})
        if "Item" in resp:
            return resp["Item"]["userId"], False
    except ClientError as e:
        logger.error("DynamoDB get_item failed: %s", e)

    if not is_user_allowed(channel, channel_user_id):
        logger.warning("User %s not on allowlist — rejecting registration", channel_key)
        return None, False

    user_id = f"user_{uuid.uuid4().hex[:16]}"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    try:
        identity_table.put_item(
            Item={"PK": f"USER#{user_id}", "SK": "PROFILE", "userId": user_id,
                  "createdAt": now_iso, "displayName": display_name or channel_user_id},
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            logger.error("Failed to create user profile: %s", e)

    try:
        identity_table.put_item(
            Item={"PK": pk, "SK": "PROFILE", "userId": user_id, "channel": channel,
                  "channelUserId": channel_user_id, "displayName": display_name or channel_user_id,
                  "boundAt": now_iso},
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            resp = identity_table.get_item(Key={"PK": pk, "SK": "PROFILE"})
            if "Item" in resp:
                return resp["Item"]["userId"], False
        logger.error("Failed to create channel mapping: %s", e)

    try:
        identity_table.put_item(
            Item={"PK": f"USER#{user_id}", "SK": f"CHANNEL#{channel_key}",
                  "channel": channel, "channelUserId": channel_user_id, "boundAt": now_iso}
        )
    except ClientError:
        pass

    logger.info("New user created: %s for %s", user_id, channel_key)
    return user_id, True


def get_or_create_session(user_id):
    """Get or create a session ID for the user (>= 33 chars required by AgentCore)."""
    pk = f"USER#{user_id}"
    try:
        resp = identity_table.get_item(Key={"PK": pk, "SK": "SESSION"})
        if "Item" in resp:
            identity_table.update_item(
                Key={"PK": pk, "SK": "SESSION"},
                UpdateExpression="SET lastActivity = :now",
                ExpressionAttributeValues={":now": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
            )
            return resp["Item"]["sessionId"]
    except ClientError as e:
        logger.error("DynamoDB session lookup failed: %s", e)

    session_id = f"ses_{user_id}_{uuid.uuid4().hex[:12]}"
    if len(session_id) < 33:
        session_id += "_" + uuid.uuid4().hex[:33 - len(session_id)]
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        identity_table.put_item(
            Item={"PK": pk, "SK": "SESSION", "sessionId": session_id,
                  "createdAt": now_iso, "lastActivity": now_iso}
        )
    except ClientError as e:
        logger.error("Failed to create session: %s", e)

    logger.info("New session created: %s for %s", session_id, user_id)
    return session_id


def create_bind_code(user_id):
    """Generate an 8-char bind code and store it in DynamoDB with TTL."""
    code = uuid.uuid4().hex[:8].upper()
    ttl = int(time.time()) + BIND_CODE_TTL_SECONDS
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    identity_table.put_item(
        Item={"PK": f"BIND#{code}", "SK": "BIND", "userId": user_id,
              "createdAt": now_iso, "ttl": ttl}
    )
    return code


def redeem_bind_code(code, channel, channel_user_id, display_name=""):
    """Redeem a bind code to link a new channel identity to an existing user.

    Returns (user_id, success).
    """
    code = code.strip().upper()
    try:
        resp = identity_table.get_item(Key={"PK": f"BIND#{code}", "SK": "BIND"})
        item = resp.get("Item")
        if not item or item.get("ttl", 0) < int(time.time()):
            return None, False

        user_id = item["userId"]
        channel_key = f"{channel}:{channel_user_id}"
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        identity_table.put_item(
            Item={"PK": f"CHANNEL#{channel_key}", "SK": "PROFILE", "userId": user_id,
                  "channel": channel, "channelUserId": channel_user_id,
                  "displayName": display_name or channel_user_id, "boundAt": now_iso}
        )
        identity_table.put_item(
            Item={"PK": f"USER#{user_id}", "SK": f"CHANNEL#{channel_key}",
                  "channel": channel, "channelUserId": channel_user_id, "boundAt": now_iso}
        )
        identity_table.delete_item(Key={"PK": f"BIND#{code}", "SK": "BIND"})
        logger.info("Bind code %s redeemed: %s -> %s", code, channel_key, user_id)
        return user_id, True
    except ClientError as e:
        logger.error("Bind code redemption failed: %s", e)
        return None, False


# ---------------------------------------------------------------------------
# AgentCore invocation
# ---------------------------------------------------------------------------

def invoke_agent_runtime(session_id, user_id, actor_id, channel, message):
    """Invoke the AgentCore Runtime with a per-user session."""
    payload = json.dumps({
        "action": "chat", "userId": user_id, "actorId": actor_id,
        "channel": channel, "message": message,
    }).encode()

    try:
        logger.info("Invoking AgentCore: arn=%s qualifier=%s session=%s",
                    AGENTCORE_RUNTIME_ARN, AGENTCORE_QUALIFIER, session_id)
        resp = agentcore_client.invoke_agent_runtime(
            agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
            qualifier=AGENTCORE_QUALIFIER,
            runtimeSessionId=session_id,
            runtimeUserId=actor_id,
            payload=payload,
            contentType="application/json",
            accept="application/json",
        )
        logger.info("AgentCore response status: %s", resp.get("statusCode"))
        MAX_RESPONSE_BYTES = 500_000
        body = resp.get("response")
        if body:
            if hasattr(body, "read"):
                body_bytes = body.read(MAX_RESPONSE_BYTES + 1)
                body_text = body_bytes.decode("utf-8", errors="replace")
                if len(body_bytes) > MAX_RESPONSE_BYTES:
                    logger.warning("AgentCore response truncated at %d bytes", MAX_RESPONSE_BYTES)
                    body_text = body_text[:MAX_RESPONSE_BYTES]
            else:
                body_text = str(body)[:MAX_RESPONSE_BYTES]
            logger.info("AgentCore response (len=%d, first 200 chars): %s", len(body_text), body_text[:200])
            try:
                return json.loads(body_text)
            except json.JSONDecodeError:
                return {"response": body_text}
        logger.warning("AgentCore returned no response body")
        return {"response": "No response from agent."}
    except Exception as e:
        logger.error("AgentCore invocation failed: %s", e, exc_info=True)
        return {"response": "Sorry, I'm having trouble right now. Please try again later."}


# ---------------------------------------------------------------------------
# Content extraction
# ---------------------------------------------------------------------------

def _extract_text_from_content_blocks(text):
    """Extract plain text from content blocks (handles nested subagent responses)."""
    if not text or not isinstance(text, str):
        return text
    result = text
    decoder = json.JSONDecoder(strict=False)
    for _ in range(10):
        prev = result
        rebuilt = []
        i = 0
        while i < len(result):
            pos = result.find("[{", i)
            if pos == -1:
                rebuilt.append(result[i:])
                break
            rebuilt.append(result[i:pos])
            try:
                blocks, end = decoder.raw_decode(result, pos)
                if isinstance(blocks, list) and blocks:
                    parts = [b.get("text", "") for b in blocks
                             if isinstance(b, dict) and b.get("type") == "text"]
                    if parts:
                        rebuilt.append("".join(parts))
                        i = end
                        continue
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            rebuilt.append("[")
            i = pos + 1
        result = "".join(rebuilt)
        if result == prev:
            break
    return result


# ---------------------------------------------------------------------------
# Image upload helpers
# ---------------------------------------------------------------------------

def _upload_image_to_s3(image_bytes, namespace, content_type):
    """Upload image bytes to S3, return S3 key or None."""
    if not USER_FILES_BUCKET:
        logger.warning("USER_FILES_BUCKET not configured — cannot upload image")
        return None
    if content_type not in ALLOWED_IMAGE_TYPES:
        logger.warning("Rejected image with unsupported content type: %s", content_type)
        return None
    if len(image_bytes) > MAX_IMAGE_BYTES:
        logger.warning("Rejected image: %d bytes exceeds limit", len(image_bytes))
        return None

    ext = CONTENT_TYPE_TO_EXT.get(content_type, "bin")
    s3_key = f"{namespace}/_uploads/img_{int(time.time())}_{uuid.uuid4().hex[:8]}.{ext}"
    try:
        s3_client.put_object(Bucket=USER_FILES_BUCKET, Key=s3_key,
                             Body=image_bytes, ContentType=content_type)
        logger.info("Uploaded image to s3://%s/%s (%d bytes)", USER_FILES_BUCKET, s3_key, len(image_bytes))
        return s3_key
    except Exception as e:
        logger.error("S3 image upload failed: %s", e)
        return None


def _build_structured_message(text, s3_key, content_type):
    return {"text": text or "", "images": [{"s3Key": s3_key, "contentType": content_type}]}


def _extract_screenshots(text):
    """Extract [SCREENSHOT:key] markers. Returns (clean_text, [s3_keys])."""
    keys = SCREENSHOT_MARKER_RE.findall(text)
    clean = SCREENSHOT_MARKER_RE.sub("", text).strip()
    return clean, keys


def _fetch_s3_image(s3_key, namespace):
    """Fetch image bytes from S3 (validates key is within user namespace)."""
    if ".." in s3_key:
        logger.error("Rejected S3 key with path traversal: %s", s3_key)
        return None
    if not s3_key.startswith(f"{namespace}/_screenshots/"):
        logger.error("Rejected S3 key outside user namespace: %s", s3_key)
        return None
    try:
        bucket = os.environ["S3_USER_FILES_BUCKET"]
        resp = s3_client.get_object(Bucket=bucket, Key=s3_key)
        return resp["Body"].read()
    except Exception as e:
        logger.error("Failed to fetch screenshot from S3 key %s: %s", s3_key, e)
        return None


# ---------------------------------------------------------------------------
# Shared command helpers
# ---------------------------------------------------------------------------

def _is_bind_command(text):
    """Check if message is a bind-code command (e.g. 'link ABCD1234')."""
    if not text:
        return False, ""
    parts = text.strip().split()
    if len(parts) == 2 and parts[0].lower() in ("link", "bind"):
        code = parts[1].strip().upper()
        if len(code) == 8 and code.isalnum():
            return True, code
    return False, ""


def _is_link_command(text):
    """Check if message is a 'link accounts' command."""
    if not text:
        return False
    return text.strip().lower() in ("link accounts", "link account", "link")
