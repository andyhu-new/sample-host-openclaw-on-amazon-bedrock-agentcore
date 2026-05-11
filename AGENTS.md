# OpenClaw & Control UI — Research Notes

## What is OpenClaw?

OpenClaw is an open-source personal AI assistant (321k+ GitHub stars) that you self-host on your own devices. It connects to messaging platforms you already use and runs a local **Gateway** as the control plane.

- **GitHub**: https://github.com/openclaw/openclaw
- **Docs**: https://docs.openclaw.ai
- **Install**: `npm install -g openclaw@latest && openclaw onboard --install-daemon`
- **Runtime requirement**: Node ≥ 22

### Key characteristics

- **Local-first**: The Gateway runs on your machine (default port `18789`), bound to loopback. Remote access via Tailscale Serve/Funnel or SSH tunnels.
- **Multi-channel**: Supports 20+ messaging platforms — WhatsApp, Telegram, Slack, Discord, Signal, iMessage/BlueBubbles, IRC, Microsoft Teams, Matrix, Feishu, LINE, Mattermost, Nextcloud Talk, Nostr, Synology Chat, Tlon, Twitch, Zalo, WebChat, and more.
- **Multi-agent routing**: Route different channels/accounts to isolated agents with separate workspaces and sessions.
- **Skills platform**: Bundled, managed, and workspace skills. ClawHub is the community skill registry.
- **Voice**: Wake words on macOS/iOS, continuous voice on Android.
- **Live Canvas**: Agent-driven visual workspace (A2UI).
- **Companion apps**: macOS menu bar app, iOS node, Android node.

### Architecture

```
Channels (WhatsApp/Telegram/Slack/…)
               │
               ▼
┌───────────────────────────────┐
│            Gateway            │
│       (control plane)         │
│     ws://127.0.0.1:18789      │
└──────────────┬────────────────┘
               │
               ├─ Pi agent (RPC)
               ├─ CLI (openclaw …)
               ├─ WebChat UI
               ├─ macOS app
               └─ iOS / Android nodes
```

### Session & workspace model

- Workspace root: `~/.openclaw/workspace` (configurable via `agents.defaults.workspace`)
- Injected prompt files: `AGENTS.md`, `SOUL.md`, `TOOLS.md`
- Skills live at: `~/.openclaw/workspace/skills/<skill>/SKILL.md`
- Sessions: `main` for direct chats; group sessions are isolated. Activation modes, queue modes, reply-back configurable.

### Security defaults

- DM pairing policy (`dmPolicy="pairing"`) by default — unknown senders get a pairing code, message is not processed until approved.
- Exec tool: all host exec requests denied by default; must explicitly allowlist commands.
- Group/channel safety: set `agents.defaults.sandbox.mode: "non-main"` to sandbox non-main sessions in Docker.

---

## OpenClaw Control UI

**URL**: `http://localhost:18789/` (same port as the Gateway)  
**Docs**: https://docs.openclaw.ai/web/control-ui  
**KiloClaw docs**: https://kilo.ai/docs/kiloclaw/control-ui

The Control UI is a browser-based dashboard built with **Vite + Lit**. It connects to the Gateway via WebSocket and provides real-time control over the agent.

### Features

| Tab | Purpose |
|---|---|
| **Chat** | Send messages, stream responses with live tool-call output, view history, abort runs |
| **Channels** | View connected platform status, scan QR codes for login, edit per-channel config |
| **Sessions** | List active sessions with thinking and verbose overrides |
| **Cron Jobs** | Create, edit, enable/disable, run, and view history of scheduled tasks |
| **Skills** | View status, enable/disable, install, manage API keys for skills |
| **Nodes** | List paired devices and their capabilities |
| **Exec Approvals** | Edit gateway or node command allowlists |
| **Config** | View and edit `openclaw.json` with schema-based form rendering + raw JSON editor |
| **Logs** | Live tail of gateway logs with filtering and export |
| **Debug** | Status, health, model snapshots, event log, manual RPC calls |
| **Update** | Run package updates and restart the gateway |

### Authentication

Auth is handled via token or password on the WebSocket handshake. Remote connections require one-time device pairing — the pairing request appears in the Control UI or on the KiloClaw Dashboard.

### Exec Approvals (important for this project)

The Exec Approvals system controls which commands the agent can run on the host. Default policy is **deny all**.

| Policy | Behavior |
|---|---|
| `deny` | Block all host exec requests (default) |
| `allowlist` | Allow only commands matching the allowlist |
| `full` | Allow everything |

The `ask` setting controls prompting behavior:
- `off` — never prompt
- `on-miss` — prompt only when allowlist doesn't match (default)
- `always` — prompt on every command

Allowlists are **per agent**, stored in `~/.openclaw/exec-approvals.json`. Patterns are case-insensitive globs resolving to binary paths.

When a command requires approval, the gateway broadcasts to connected operator clients. You can: allow once, allow always (adds to allowlist), or deny. Approval prompts can also be forwarded to chat channels and resolved with `/approve`.

### Enabling Control UI in this project (AgentCore context)

In `agentcore-contract.js`, the `controlUi` config must be enabled with `allowedOrigins: ["*"]` for the WebSocket origin check to pass. The `ws` Node.js client must use the `origin` **option** (not `headers.Origin`) when connecting. Without both, connections fail with: `Auth failed: origin not allowed`.

Relevant `openclaw.json` config:
```json
{
  "controlUi": {
    "enabled": true,
    "allowedOrigins": ["*"]
  }
}
```

---

## Relevance to This Project

This repo (`sample-host-openclaw-on-amazon-bedrock-agentcore`) runs OpenClaw inside AWS Bedrock AgentCore Runtime containers. Key integration points:

- The bridge container (`bridge/agentcore-contract.js`) acts as the AgentCore HTTP contract server on port 8080, while OpenClaw Gateway runs on port 18789 inside the same container.
- The `agentcore-proxy.js` adapts OpenAI-style API calls to Bedrock ConverseStream.
- The Control UI is accessible if `controlUi` is enabled in the OpenClaw config — useful for debugging sessions running inside AgentCore microVMs (requires port forwarding or tunneling to reach port 18789).
- The TODO list for this project includes a task to enable `controlUi` in `bridge/agentcore-contract.js` as part of building a raw OpenClaw web UI demo.
