# Multi-User Group Chat Privacy & Botmux Guide

When a bot workspace runs inside a multi-user IM group (such as Feishu/Lark via Botmux), multiple people — and potentially other bots — share one OS user and one working directory. `btw-memory` enforces four strict boundaries so personal data never leaks across users:

## 1. Visibility Matrix

| Session Type | Opening Snapshot | `memory(scope=...)` Writes | `session_search` Visibility |
| :--- | :--- | :--- | :--- |
| **Local CLI** (`chat_type=local`) | `user:<owner>` + `project` (+ `context` if specified) | `user:<owner>`, `project`, `context` | Own private + context + group + shared sessions in this project |
| **P2P DM** (`chat_type=p2p`) | `user:<sender>` + `project` | `user:<sender>`, `project`, `context` | Only `<sender>`'s own P2P + context + group + shared sessions |
| **Multi-User Group (mapped to `context_id`)** | **`project` + `context:<context_id>` + `chat:<chat_id>`** (no `user:*`) | `context`, `chat`, `user:<human_sender>` (`project` auto-blocked in `auto`/`true` mode) | **Only `context_id = current_context_id`, `chat_id = current_chat_id`, or `shared`** — never other contexts or P2P DMs |
| **Multi-User Group (unmapped)** | **`project` + `chat:<chat_id>` only** (no `user:*`) | `chat`, `user:<human_sender>` (`project` allowed when only 1 group exists; auto-blocked once `>=2` groups exist in `auto` mode) | **Only `chat_id = current_chat_id` or `shared`** — never any user's P2P DM or local sessions |
| **Muted Group (`mute_channel`)** | Short muted status notice only (zero historical memories injected) | Blocked (`CHANNEL_MUTED`), zero turn/FTS archiving | Only `unmute_channel` by verified owner/admin resumes archiving |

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

Preferences you state in your P2P DM with the bot seamlessly apply when you open `pi` or `agy` locally in the bot workspace, while remaining completely invisible inside multi-user group chats. When running `btw-memory setup --apply` on a fresh workspace, `owner_emails` is automatically seeded from `git config user.email` if available.

## 4. Conversational Policy Control (`memory_policy`)

Instead of manually editing `config.toml`, an authorized owner or admin can manage channel policies directly in chat (or via `btw-memory policy`):

- **Bind / unbind multi-channel shared contexts**: Tell the agent *"Bind this chat to project Alpha"* — the agent first calls `memory_policy(action="list_contexts")` to reuse any existing context ID/aliases, then calls `bind_context`, immediately unlocking `context_facts` and cross-channel `session_search` on the same turn.
- **Zero-trace channel muting**: Tell the agent *"Keep this chat muted / pause memory here"* (`mute_channel`) or *"Resume memory"* (`unmute_channel`).
- **Dynamic privacy deny-list**: Tell the agent *"Never record anything mentioning codename X"* (`add_deny` / `remove_deny`), or set `[privacy] preset = "workplace"` in `config.toml`.
- **Fail-closed authorization**: In remote chats (group / P2P), mutating policy actions verify the live human speaker against `[identity] owner_open_ids`, `owner_emails`, and dynamic admins (`btw-memory policy add-admin --actor feishu:ou_...`). Non-owners, bots (`sender type="app"`), and unconfigured workspaces are rejected at the engine level.
