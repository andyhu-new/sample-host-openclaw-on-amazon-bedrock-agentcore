# Web Channel

The router Lambda includes a built-in web UI channel that lets users chat with the agent directly from a browser — no Telegram or Slack account required.

## Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/webui` | Serves the single-page chat UI (HTML) |
| `POST` | `/chat/web` | Submit a message; returns `requestId` immediately (async) |
| `GET` | `/chat/web/status/{requestId}` | Poll for the result of a submitted message |

## Authentication

Access is protected by a **bearer token** stored in AWS Secrets Manager (secret ID: `WEBUI_TOKEN_SECRET_ID` env var). The browser UI prompts for this token on first load and stores it in `localStorage`. Every `POST /chat/web` request must include:

```
Authorization: Bearer <token>
```

The Lambda compares the provided token using `hmac.compare_digest` to prevent timing attacks. A `401` is returned on mismatch.

## CORS

Allowed origins are configured via the `WEBUI_CORS_ORIGINS` Lambda environment variable (comma-separated). Default:

```
https://localhost:5173,{YOUR_WEB_UI_DOMAIN}
```

All `/chat/web` and `/webui` responses include `Access-Control-Allow-Origin` set to the matched origin. `OPTIONS` preflight requests are handled with a `204`.

## Message Flow

The web channel uses an **async request/response** pattern to work within Lambda's 30-second API Gateway timeout:

```
Browser                    Router Lambda              DynamoDB
  │                              │                        │
  │  POST /chat/web              │                        │
  │─────────────────────────────>│                        │
  │                              │  put_item WEBREQ#id    │
  │                              │  status=pending        │
  │                              │───────────────────────>│
  │                              │                        │
  │                              │  self-invoke async     │
  │                              │──────────────────────> Lambda (async)
  │  202 { requestId }           │                        │
  │<─────────────────────────────│                        │
  │                              │                        │
  │  GET /chat/web/status/{id}   │  (async Lambda running)│
  │─────────────────────────────>│                        │
  │  { status: "pending" }       │                        │
  │<─────────────────────────────│                        │
  │                              │                        │
  │  GET /chat/web/status/{id}   │  update_item status=done
  │─────────────────────────────>│<───────────────────────│
  │  { status: "done",           │                        │
  │    response: "..." }         │                        │
  │<─────────────────────────────│                        │
```

1. `POST /chat/web` validates the token, writes a `WEBREQ#{requestId}` record to DynamoDB with `status=pending`, then self-invokes the Lambda asynchronously (`InvocationType=Event`) and immediately returns `202` with the `requestId`.
2. The async Lambda invocation calls `_handle_web_async`, which resolves/creates the user identity, gets or creates an AgentCore session, invokes the agent, and writes the result back to DynamoDB (`status=done` or `status=error`).
3. The browser polls `GET /chat/web/status/{requestId}` until `status` is `done` or `error`, then displays the response.

DynamoDB records have a 10-minute TTL (`ttl = now + 600`).

## User Identity

Web users are identified by a **`sessionId`** UUID that the browser generates and persists in `localStorage`. This maps to a `web:{sessionId}` channel key in DynamoDB.

On first message, `_resolve_web_user` creates two DynamoDB records:
- `USER#{userId} / PROFILE` — the canonical user record
- `CHANNEL#web:{sessionId} / PROFILE` — the channel-to-user mapping

Unlike Telegram/Slack, web users **bypass the allowlist** — the bearer token is the sole access control mechanism.

## Web UI

The UI is a self-contained HTML page served inline from the Lambda (no S3 or CDN required). It:

- Prompts for the bearer token on first load, stores it in `localStorage`
- Generates a persistent `sessionId` UUID in `localStorage` (maintains conversation continuity across page reloads)
- Sends messages via `POST /chat/web` and polls for the response
- Shows a "Thinking…" indicator while waiting
- Supports `Enter` to send, `Shift+Enter` for newlines

## CDK / Infrastructure Notes

To expose the web channel, the API Gateway routes must include:

```
GET  /webui
POST /chat/web
GET  /chat/web/status/{requestId}
OPTIONS /chat/web   (CORS preflight)
```

The `WEBUI_CORS_ORIGINS` and `WEBUI_TOKEN_SECRET_ID` environment variables must be set on the Router Lambda. The Lambda execution role needs `secretsmanager:GetSecretValue` for the token secret.
