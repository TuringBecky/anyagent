# Security & Privacy Policy

## Threat Model & Local Boundaries

`btw-memory` is a single-machine local memory engine storing data under `.btw-memory/` (workspace-isolated) or `~/.btw-memory/` (user-level):

- Directory permissions default to `0700`; `state.db`, `config.toml`, API key files, and `logs/metrics.jsonl` default to `0600`.
- `btw-memory` does **not** listen on any TCP/UDP port and requires no background daemon.
- Operational logs (`logs/metrics.jsonl`) record counters, latencies, and error codes only — **never** conversation plaintext, memory values, binding tokens, or credentials.
- Common secret patterns (private key blocks, `sk-`/`ghp_`/`AIza` keys, Bearer tokens, inline `api_key=`/`password=` assignments) are filtered before storage and indexing.
- Private / non-persisted sessions (e.g., `pi --no-session` or `BTW_MEMORY_PRIVATE=1`) are dropped prior to database writes, indexing, logging, or review queueing.
- Background review **never** scrapes host CLI auth files. It calls an external LLM endpoint only when explicitly configured via `config.toml` + user-provided `api_key_env` or `api_key_file`.

Note: Extensions running under the same OS user account are not a security boundary against malicious local processes owned by the same OS user.

## Reporting a Vulnerability

Please open a private security advisory on GitHub rather than filing a public issue with exploit details.
