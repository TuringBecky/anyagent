# Multi-User Group Chat Privacy & Botmux Guide

When a bot workspace runs inside a multi-user IM group (such as Feishu/Lark via Botmux), multiple people — and potentially other bots — share one OS user and one working directory. `btw-memory` enforces four strict boundaries so personal data never leaks across users:

## 1. Visibility Matrix

| Session Type | Opening Snapshot | `memory(scope=...)` Writes | `session_search` Visibility |
| :--- | :--- | :--- | :--- |
| **Local CLI** (`chat_type=local`) | `user:<owner>` + `project` | `user:<owner>`, `project` | Own private + group + shared sessions in this project |
| **P2P DM** (`chat_type=p2p`) | `user:<sender>` + `project` | `user:<sender>`, `project` | Only `<sender>`'s own P2P + group + shared sessions |
| **Multi-User Group** (`chat_type=group`) | **`project` + `chat:<chat_id>` only** (no `user:*` injected by default) | `project`, `chat:<chat_id>`, or `user:<authentic_human_sender>` | **Only `chat_id = current_chat_id` or `shared`** — never any user's P2P DM or local sessions |

## 2. Authentic Speaker Attribution

`btw-memory` parses Botmux XML envelopes (`<user_message>`, `<sender type="user|app" open_id="..." name="..." email="..." />`, `<chatId>`, `<mentions>`) inside the trusted adapter/engine layer:
- XML wrapper noise is stripped before indexing into FTS5.
- Every archived user message records its authentic `sender_id`, `sender_name`, and `sender_type`.
- Messages from other bots (`sender type="app"`) are **rejected** as evidence for `memory(action="put")` (`NO_EVIDENCE`), preventing bot chatter from polluting human preferences or project conventions.

## 3. Unifying Owner Identity Across Local CLI & P2P DM

In `.btw-memory/config.toml`, configure `[identity]`:

```toml
[identity]
local_actor_id = "owner"
owner_open_ids = ["on_your_id"]
owner_emails = ["you@example.com"]
group_inject_user_memory = false
```

Preferences you state in your P2P DM with the bot seamlessly apply when you open `pi` or `agy` locally in the bot workspace, while remaining completely invisible inside multi-user group chats.
