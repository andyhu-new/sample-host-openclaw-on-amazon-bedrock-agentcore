"""Router Lambda — entry point for Telegram, Slack, Feishu webhooks and Web UI.

Path routing:
  POST /webhook/telegram          — Telegram Bot API webhook
  POST /webhook/slack             — Slack Events API webhook
  POST /webhook/feishu            — Feishu Events API webhook
  POST /chat/web                  — Web UI chat (async, returns requestId immediately)
  GET  /chat/web/status/{id}      — Poll for async chat result
  GET  /webui                     — Web UI HTML page
  GET  /health                    — Health check
"""

import json
import logging
import os
import re
import uuid

from botocore.exceptions import ClientError

from shared import (
    _get_secret, WEBUI_TOKEN_SECRET_ID,
    identity_table, lambda_client, LAMBDA_FUNCTION_NAME,
    get_or_create_session, invoke_agent_runtime, _extract_text_from_content_blocks,
)
from telegram_handler import validate_telegram_webhook, handle_telegram
from slack_handler import validate_slack_webhook, handle_slack
from feishu_handler import validate_feishu_webhook, handle_feishu

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_CORS_ALLOWED_ORIGINS = {
    o.strip()
    for o in os.environ.get(
        "WEBUI_CORS_ORIGINS",
        "https://localhost:5173,{YOUR_WEB_UI_DOMAIN}",
    ).split(",")
    if o.strip()
}

# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------

_WEBUI_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>OpenClaw Web UI</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:system-ui,sans-serif;height:100vh;display:flex;flex-direction:column;background:#f5f5f5}
#setup{display:flex;flex-direction:column;align-items:center;justify-content:center;height:100vh;gap:12px}
#setup input{padding:8px 12px;width:320px;border:1px solid #ccc;border-radius:6px;font-size:14px}
#setup button{padding:8px 24px;background:#0066cc;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:14px}
#chat{display:none;flex-direction:column;height:100vh}
#messages{flex:1;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:12px}
.msg{max-width:80%;padding:10px 14px;border-radius:12px;white-space:pre-wrap;word-break:break-word;font-size:14px;line-height:1.5}
.user{align-self:flex-end;background:#0066cc;color:#fff}
.bot{align-self:flex-start;background:#fff;border:1px solid #e0e0e0}
.thinking{color:#999;font-style:italic}
#bar{display:flex;gap:8px;padding:12px;background:#fff;border-top:1px solid #e0e0e0}
#bar textarea{flex:1;padding:8px 12px;border:1px solid #ccc;border-radius:6px;resize:none;font-size:14px;font-family:inherit}
#bar button{padding:8px 20px;background:#0066cc;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:14px}
#bar button:disabled{background:#ccc;cursor:not-allowed}
</style></head><body>
<div id="setup">
  <h2>OpenClaw Web UI</h2>
  <input id="tok" type="password" placeholder="Enter access token"/>
  <button onclick="go()">Connect</button>
</div>
<div id="chat">
  <div id="messages"></div>
  <div id="bar">
    <textarea id="inp" rows="2" placeholder="Message... (Enter=send, Shift+Enter=newline)"></textarea>
    <button id="btn" onclick="send()">Send</button>
  </div>
</div>
<script>
let tok=localStorage.getItem('oc_tok')||'';
let sid=localStorage.getItem('oc_sid')||crypto.randomUUID();
localStorage.setItem('oc_sid',sid);
if(tok)go();
function go(){
  tok=document.getElementById('tok')?.value||tok;
  if(!tok)return;
  localStorage.setItem('oc_tok',tok);
  document.getElementById('setup').style.display='none';
  document.getElementById('chat').style.display='flex';
  document.getElementById('inp').focus();
}
function add(text,cls){
  const el=document.createElement('div');
  el.className='msg '+cls;el.textContent=text;
  document.getElementById('messages').appendChild(el);
  el.scrollIntoView();return el;
}
document.getElementById('inp').addEventListener('keydown',e=>{
  if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send();}
});
async function send(){
  const inp=document.getElementById('inp'),btn=document.getElementById('btn');
  const text=inp.value.trim();if(!text)return;
  inp.value='';btn.disabled=true;
  add(text,'user');
  const t=add('Thinking\u2026','bot thinking');
  try{
    const r=await fetch('/chat/web',{method:'POST',
      headers:{'Content-Type':'application/json','Authorization':'Bearer '+tok},
      body:JSON.stringify({message:text,sessionId:sid})});
    if(r.status===401){t.textContent='Invalid token. Refresh to re-enter.';return;}
    const d=await r.json();
    t.className='msg bot';t.textContent=d.response||'No response.';
  }catch(e){t.textContent='Error: '+e.message;}
  finally{btn.disabled=false;inp.focus();}
}
</script></body></html>"""


def _cors_headers(request_origin=""):
    allowed = request_origin if request_origin in _CORS_ALLOWED_ORIGINS else next(iter(_CORS_ALLOWED_ORIGINS), "")
    return {
        "Access-Control-Allow-Origin": allowed,
        "Access-Control-Allow-Headers": "Content-Type,Authorization",
    }


def _resolve_web_user(web_user_id):
    """Look up or create a web UI user (bypasses allowlist — bearer token is the auth)."""
    import time
    channel_key = f"web:{web_user_id}"
    pk = f"CHANNEL#{channel_key}"
    try:
        resp = identity_table.get_item(Key={"PK": pk, "SK": "PROFILE"})
        if "Item" in resp:
            return resp["Item"]["userId"]
    except ClientError as e:
        logger.error("Web user lookup failed: %s", e)

    user_id = f"user_{uuid.uuid4().hex[:16]}"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        identity_table.put_item(
            Item={"PK": f"USER#{user_id}", "SK": "PROFILE", "userId": user_id,
                  "createdAt": now_iso, "displayName": web_user_id},
            ConditionExpression="attribute_not_exists(PK)",
        )
        identity_table.put_item(
            Item={"PK": pk, "SK": "PROFILE", "userId": user_id, "channel": "web",
                  "channelUserId": web_user_id, "displayName": web_user_id, "boundAt": now_iso},
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            resp = identity_table.get_item(Key={"PK": pk, "SK": "PROFILE"})
            if "Item" in resp:
                return resp["Item"]["userId"]
        logger.error("Failed to create web user: %s", e)
    return user_id


def handle_webui_page(origin=""):
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8", **_cors_headers(origin)},
        "body": _WEBUI_HTML,
    }


def handle_webui_chat(body, headers):
    """Handle POST /chat/web — async chat: validates token, stores pending record, self-invokes."""
    import hmac as _hmac
    import time

    origin = headers.get("origin", "")
    cors = _cors_headers(origin)

    auth = headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return {"statusCode": 401, "headers": cors, "body": json.dumps({"error": "Unauthorized"})}

    provided = auth[7:]
    expected = _get_secret(WEBUI_TOKEN_SECRET_ID)
    if not expected or not _hmac.compare_digest(provided, expected):
        logger.warning("Web UI: invalid bearer token")
        return {"statusCode": 401, "headers": cors, "body": json.dumps({"error": "Unauthorized"})}

    try:
        data = json.loads(body) if isinstance(body, str) else body
    except (json.JSONDecodeError, TypeError):
        return {"statusCode": 400, "headers": cors, "body": json.dumps({"error": "Invalid JSON"})}

    message = (data.get("message") or "").strip()
    if not message:
        return {"statusCode": 400, "headers": cors, "body": json.dumps({"error": "Missing message"})}

    request_id = str(uuid.uuid4())
    identity_table.put_item(Item={
        "PK": f"WEBREQ#{request_id}", "SK": "STATUS",
        "status": "pending",
        "ttl": int(time.time()) + 600,
    })

    _self_invoke_async("web", body, {}, extra={"_request_id": request_id})

    return {
        "statusCode": 202,
        "headers": {"Content-Type": "application/json", **cors},
        "body": json.dumps({"requestId": request_id, "status": "pending"}),
    }


def _handle_web_async(body, request_id):
    """Process web UI chat in async Lambda invocation and store result in DynamoDB."""
    import time
    try:
        data = json.loads(body) if isinstance(body, str) else body
    except (json.JSONDecodeError, TypeError):
        data = {}
    message = (data.get("message") or "").strip()
    web_user_id = (data.get("sessionId") or str(uuid.uuid4()))[:128]
    actor_id = f"web:{web_user_id}"
    resolved_user_id = _resolve_web_user(web_user_id)
    session_id = get_or_create_session(resolved_user_id)
    logger.info("Web async: user=%s session=%s request_id=%s", resolved_user_id, session_id, request_id)
    try:
        result = invoke_agent_runtime(session_id, resolved_user_id, actor_id, "web", message)
        response_text = _extract_text_from_content_blocks(
            result.get("response", "Sorry, I couldn't process your message.")
        )
        status = "done"
    except Exception as e:
        logger.error("Web async invoke failed: %s", e, exc_info=True)
        response_text = "Sorry, an error occurred processing your message."
        status = "error"
    identity_table.update_item(
        Key={"PK": f"WEBREQ#{request_id}", "SK": "STATUS"},
        UpdateExpression="SET #s = :s, #r = :r, #t = :t",
        ExpressionAttributeNames={"#s": "status", "#r": "response", "#t": "ttl"},
        ExpressionAttributeValues={":s": status, ":r": response_text, ":t": int(time.time()) + 600},
    )


def handle_webui_status(request_id, origin=""):
    """Handle GET /chat/web/status/{requestId} — return pending/done/error status."""
    cors = _cors_headers(origin)
    if not request_id or len(request_id) > 64:
        return {"statusCode": 400, "headers": cors, "body": json.dumps({"error": "Invalid requestId"})}
    item = identity_table.get_item(Key={"PK": f"WEBREQ#{request_id}", "SK": "STATUS"}).get("Item")
    if not item:
        return {"statusCode": 404, "headers": cors, "body": json.dumps({"error": "Not found"})}
    payload = {"status": item["status"]}
    if item["status"] in ("done", "error"):
        payload["response"] = item.get("response", "")
    return {"statusCode": 200, "headers": {"Content-Type": "application/json", **cors},
            "body": json.dumps(payload)}


# ---------------------------------------------------------------------------
# Lambda handler
# ---------------------------------------------------------------------------

def handler(event, context):
    """Lambda handler (API Gateway HTTP API) with async self-invocation for long processing."""
    if event.get("_async_dispatch"):
        channel = event.get("_channel")
        body = event.get("_body")
        headers = event.get("_headers", {})
        if channel == "telegram":
            handle_telegram(body)
        elif channel == "slack":
            handle_slack(body, headers)
        elif channel == "feishu":
            handle_feishu(body, headers)
        elif channel == "web":
            _handle_web_async(body, event.get("_request_id"))
        return {"statusCode": 200, "body": "ok"}

    request_context = event.get("requestContext", {})
    http_info = request_context.get("http", {})
    # Support both REST API (v1) and HTTP API (v2) event formats
    method = request_context.get("httpMethod") or http_info.get("method", "")
    path = event.get("path") or http_info.get("path", event.get("rawPath", ""))
    source_ip = (request_context.get("identity") or {}).get("sourceIp") or http_info.get("sourceIp", "unknown")

    headers = event.get("headers", {})

    if method == "GET" and path == "/health":
        return {"statusCode": 200, "body": json.dumps({"status": "ok", "service": "openclaw-router"})}

    if method == "GET" and path == "/webui":
        return handle_webui_page(headers.get("origin", ""))

    if method == "GET" and "/chat/web/status/" in path:
        request_id = path.split("/chat/web/status/")[-1].strip("/")
        return handle_webui_status(request_id, headers.get("origin", ""))

    if method == "OPTIONS":
        return {"statusCode": 204, "headers": {**_cors_headers(headers.get("origin", "")), "Access-Control-Allow-Methods": "GET,POST,OPTIONS"}}

    if method != "POST":
        return {"statusCode": 405, "body": "Method not allowed"}

    body = event.get("body", "")
    if event.get("isBase64Encoded"):
        import base64
        body = base64.b64decode(body).decode("utf-8")

    if path.endswith("/chat/web"):
        return handle_webui_chat(body, headers)

    if path.endswith("/webhook/telegram"):
        if not validate_telegram_webhook(headers):
            logger.warning("Telegram webhook validation failed from %s", source_ip)
            return {"statusCode": 401, "body": "Unauthorized"}
        _self_invoke_async("telegram", body, headers)
        return {"statusCode": 200, "body": "ok"}

    if path.endswith("/webhook/slack"):
        try:
            event_data = json.loads(body) if isinstance(body, str) else body
            if event_data.get("type") == "url_verification":
                if os.environ.get("SLACK_VERIFIED") == "true":
                    logger.warning("Slack url_verification rejected — already verified")
                    return {"statusCode": 403, "body": "Already verified"}
                challenge = str(event_data.get("challenge", ""))
                if not re.match(r'^[a-zA-Z0-9_\-\.]{1,100}$', challenge):
                    return {"statusCode": 400, "body": "Invalid challenge format"}
                return {
                    "statusCode": 200,
                    "headers": {"Content-Type": "application/json"},
                    "body": json.dumps({"challenge": challenge}),
                }
        except (json.JSONDecodeError, TypeError):
            pass

        if not validate_slack_webhook(headers, body):
            logger.warning("Slack webhook validation failed from %s", source_ip)
            return {"statusCode": 401, "body": "Unauthorized"}

        if headers.get("x-slack-retry-num"):
            return {"statusCode": 200, "body": "ok"}

        _self_invoke_async("slack", body, headers)
        return {"statusCode": 200, "body": "ok"}

    if path.endswith("/webhook/feishu"):
        try:
            event_data = json.loads(body) if isinstance(body, str) else body
            if event_data.get("type") == "url_verification":
                challenge = str(event_data.get("challenge", ""))
                if not re.match(r'^[a-zA-Z0-9_\-\.]{1,200}$', challenge):
                    return {"statusCode": 400, "body": "Invalid challenge format"}
                return {
                    "statusCode": 200,
                    "headers": {"Content-Type": "application/json"},
                    "body": json.dumps({"challenge": challenge}),
                }
        except (json.JSONDecodeError, TypeError):
            pass

        body_bytes = body.encode("utf-8") if isinstance(body, str) else body
        if not validate_feishu_webhook(headers, body_bytes):
            logger.warning("Feishu webhook validation failed from %s", source_ip)
            return {"statusCode": 401, "body": "Unauthorized"}

        _self_invoke_async("feishu", body, headers)
        return {"statusCode": 200, "body": "ok"}

    return {"statusCode": 404, "body": "Not found"}


def _self_invoke_async(channel, body, headers, extra=None):
    """Invoke this Lambda asynchronously to process the webhook in the background."""
    try:
        payload = {
            "_async_dispatch": True,
            "_channel": channel,
            "_body": body,
            "_headers": {k: v for k, v in (headers or {}).items()
                         if k.startswith(("x-slack-", "x-lark-"))},
        }
        if extra:
            payload.update(extra)
        lambda_client.invoke(
            FunctionName=LAMBDA_FUNCTION_NAME,
            InvocationType="Event",
            Payload=json.dumps(payload).encode(),
        )
    except Exception as e:
        logger.error("Self-invoke failed: %s", e, exc_info=True)
