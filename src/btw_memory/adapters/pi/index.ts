/**
 * Pi 1.7.0 adapter for btw-memory (Botmux & standalone Pi CLI compatible).
 *
 * - session_start / session_tree: binds session -> canonical project, freezes opening snapshot
 * - before_agent_start: appends frozen snapshot & resident rules (composes safely with Botmux)
 * - memory & session_search tools: native Pi tools backed by btw-memory with live branch evidence sync
 * - agent_end + agent_settled: captures stopReason, archives current branch text delta asynchronously
 */
import { execFile, execFileSync } from "node:child_process";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { StringEnum, Type } from "@earendil-works/pi-ai";

const BTW_MEMORY_BIN: string = process.env.BTW_MEMORY_BIN || process.env.AGENT_MEMORY_BIN || __BTW_MEMORY_BIN__;
const BTW_MEMORY_HOME: string = process.env.BTW_MEMORY_HOME || process.env.AGENT_MEMORY_HOME || __BTW_MEMORY_HOME__;
const PINNED_WORKSPACE: string = __PINNED_WORKSPACE__;

interface NormalizedMsg {
  entry: string;
  parent: string | null;
  turn_key: string | null;
  role: "user" | "assistant";
  text: string;
  ts_ms: number;
}

interface SessionState {
  sessionId: string;
  isPrivate: boolean;
  snapshotLoaded: boolean;
  snapshot: string;
  chatType: "local" | "p2p" | "group";
  chatId: string;
  senderOpenId: string;
  senderEmail: string;
  observedSenders: Set<string>;
  archivedEntries: Set<string>;
}

function memctlEnv(): NodeJS.ProcessEnv {
  const env = { ...process.env };
  if (BTW_MEMORY_HOME) env.BTW_MEMORY_HOME = BTW_MEMORY_HOME;
  return env;
}

function callMemctlSync(args: string[], inputObj: unknown, timeoutMs = 8000): any {
  const stdout = execFileSync(BTW_MEMORY_BIN, args, {
    input: JSON.stringify(inputObj),
    encoding: "utf8",
    timeout: timeoutMs,
    env: memctlEnv(),
    maxBuffer: 4 * 1024 * 1024,
  });
  return JSON.parse(stdout);
}

function callMemctlAsync(args: string[], inputObj: unknown, timeoutMs = 10000): Promise<any> {
  return new Promise((resolve) => {
    const child = execFile(
      BTW_MEMORY_BIN,
      args,
      {
        encoding: "utf8",
        timeout: timeoutMs,
        env: memctlEnv(),
        maxBuffer: 4 * 1024 * 1024,
      },
      (err, stdout) => {
        if (err && !stdout) {
          resolve({ ok: false, error: { code: "BRIDGE_ERROR", message: String(err.message || err) } });
          return;
        }
        try {
          resolve(JSON.parse(stdout));
        } catch (parseErr: any) {
          resolve({ ok: false, error: { code: "PARSE_ERROR", message: String(parseErr?.message || parseErr) } });
        }
      },
    );
    try {
      child.stdin?.end(JSON.stringify(inputObj));
    } catch {
      // ignore broken pipe
    }
  });
}

function extractTextContent(content: unknown): string {
  if (typeof content === "string") return content.trim();
  if (!Array.isArray(content)) return "";
  const parts: string[] = [];
  for (const block of content) {
    if (block && typeof block === "object" && (block as any).type === "text" && typeof (block as any).text === "string") {
      parts.push((block as any).text);
    }
  }
  return parts.join("\n").trim();
}

function detectChatMetaFromText(text: string): {
  chatType?: "p2p" | "group";
  chatId?: string;
  senderOpenId?: string;
  senderEmail?: string;
} {
  const chatIdMatch = text.match(/<chatId>\s*([^<\s]+)\s*<\/chatId>/);
  const chatId = chatIdMatch?.[1]?.trim();
  const senderMatch = text.match(/<sender\b([^>]*)\/>/);
  let senderOpenId: string | undefined;
  let senderEmail: string | undefined;
  let senderType = "user";
  if (senderMatch) {
    const attrs = senderMatch[1] || "";
    senderType = attrs.match(/\btype="([^"]*)"/)?.[1] || "user";
    senderOpenId = attrs.match(/\bopen_id="([^"]*)"/)?.[1] || undefined;
    senderEmail = attrs.match(/\bemail="([^"]*)"/)?.[1] || undefined;
  }
  const isGroup =
    /<mentions>/.test(text) ||
    /群聊会话中/.test(text) ||
    /placement="chat"/.test(text);
  const out: { chatType?: "p2p" | "group"; chatId?: string; senderOpenId?: string; senderEmail?: string } = {};
  if (chatId) out.chatId = chatId;
  if (senderType === "user" && senderOpenId) out.senderOpenId = senderOpenId;
  if (senderType === "user" && senderEmail) out.senderEmail = senderEmail;
  if (isGroup) {
    out.chatType = "group";
  } else if (senderOpenId) {
    out.chatType = "p2p";
  }
  return out;
}

function extractBranchMessages(ctx: ExtensionContext): {
  messages: NormalizedMsg[];
  latestUserTurnKey: string;
  detectedChatType: "local" | "p2p" | "group";
  detectedChatId: string;
  detectedSenderOpenId: string;
  detectedSenderEmail: string;
  distinctSenders: Set<string>;
} {
  const branch = ctx.sessionManager.getBranch();
  const messages: NormalizedMsg[] = [];
  let curTurnKey = "";
  let detectedChatType: "local" | "p2p" | "group" = "local";
  let detectedChatId = "";
  let detectedSenderOpenId = "";
  let detectedSenderEmail = "";
  const distinctSenders = new Set<string>();

  for (const entry of branch) {
    if (!entry || entry.type !== "message") continue;
    const msg = (entry as any).message;
    if (!msg || typeof msg !== "object") continue;
    const role = msg.role;
    if (role !== "user" && role !== "assistant") continue;

    // Only keep visible text blocks; exclude thinking, images, toolCall, toolResult
    const text = extractTextContent(msg.content);
    if (!text) continue;

    const entryId = String((entry as any).id || "");
    if (!entryId) continue;
    const parentId = (entry as any).parentId ? String((entry as any).parentId) : null;
    const tsMs = (entry as any).timestamp ? Date.parse(String((entry as any).timestamp)) || Date.now() : Date.now();

    if (role === "user") {
      curTurnKey = entryId;
      const meta = detectChatMetaFromText(text);
      if (meta.chatId && !detectedChatId) detectedChatId = meta.chatId;
      if (meta.senderOpenId) {
        distinctSenders.add(meta.senderOpenId);
        detectedSenderOpenId = meta.senderOpenId;
      }
      if (meta.senderEmail) detectedSenderEmail = meta.senderEmail;
      if (meta.chatType === "group" || distinctSenders.size > 1) {
        detectedChatType = "group";
      } else if (meta.chatType === "p2p" && detectedChatType === "local") {
        detectedChatType = "p2p";
      }
    }

    messages.push({
      entry: entryId,
      parent: parentId,
      turn_key: curTurnKey || null,
      role,
      text,
      ts_ms: tsMs,
    });
  }

  return {
    messages,
    latestUserTurnKey: curTurnKey,
    detectedChatType,
    detectedChatId,
    detectedSenderOpenId,
    detectedSenderEmail,
    distinctSenders,
  };
}

function isPrivateSession(ctx: ExtensionContext): boolean {
  const pFlag = (process.env.BTW_MEMORY_PRIVATE || process.env.AGENT_MEMORY_PRIVATE || "").toLowerCase();
  if (pFlag === "1" || pFlag === "true") {
    return true;
  }
  const sessionFile = ctx.sessionManager.getSessionFile();
  return !sessionFile;
}

function resolveWorkspace(ctx: ExtensionContext): string {
  return PINNED_WORKSPACE || ctx.cwd || process.cwd();
}

function lastAssistantStopReason(event: any): string | undefined {
  const messages = event?.messages;
  if (!Array.isArray(messages)) return undefined;
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m && typeof m === "object" && m.role === "assistant") {
      return typeof m.stopReason === "string" ? m.stopReason : undefined;
    }
  }
  return undefined;
}

export default function registerAgentMemoryExtension(pi: ExtensionAPI) {
  const frozenSnapshots = new Map<string, SessionState>();
  let activeState: SessionState | null = null;
  let lastStopReason: string | undefined;

  function ensureBound(ctx: ExtensionContext, reason: string): SessionState {
    const priv = isPrivateSession(ctx);
    const sid = ctx.sessionManager.getSessionId() || "in-memory";

    if (priv) {
      const privState: SessionState = {
        sessionId: sid,
        isPrivate: true,
        snapshotLoaded: true,
        snapshot: "",
        chatType: "local",
        chatId: "",
        senderOpenId: "",
        senderEmail: "",
        observedSenders: new Set(),
        archivedEntries: new Set(),
      };
      activeState = privState;
      return privState;
    }

    const existing = frozenSnapshots.get(sid);
    if (existing && reason !== "reload") {
      activeState = existing;
      return existing;
    }

    const branchInfo = extractBranchMessages(ctx);
    const workspace = resolveWorkspace(ctx);
    const state: SessionState = {
      sessionId: sid,
      isPrivate: false,
      snapshotLoaded: false,
      snapshot: "",
      chatType: branchInfo.detectedChatType,
      chatId: branchInfo.detectedChatId,
      senderOpenId: branchInfo.detectedSenderOpenId,
      senderEmail: branchInfo.detectedSenderEmail,
      observedSenders: new Set(branchInfo.distinctSenders),
      archivedEntries: new Set(branchInfo.messages.map((m) => m.entry)),
    };

    // Seed ancestor messages on fork/resume without counting old turns as new
    if ((reason === "fork" || reason === "resume") && branchInfo.messages.length > 0) {
      void callMemctlAsync(["bridge", "ingest"], {
        v: 1,
        event: "turn_settled",
        host: "pi",
        session: sid,
        workspace,
        turn_key: "",
        outcome: "complete",
        private: false,
        chat_type: state.chatType,
        chat_id: state.chatId,
        is_fork_seed: true,
        messages: branchInfo.messages,
      });
    }

    frozenSnapshots.set(sid, state);
    activeState = state;
    return state;
  }

  function loadFrozenSnapshotOnce(st: SessionState, ctx: ExtensionContext, firstPrompt: string, systemPrompt: string): void {
    if (st.snapshotLoaded || st.isPrivate) return;
    st.snapshotLoaded = true;

    const meta = detectChatMetaFromText(firstPrompt);
    const sysGroupHint = /群聊会话中|当前为群聊|group_chat/.test(systemPrompt);
    if (meta.chatId && !st.chatId) st.chatId = meta.chatId;
    if (meta.senderOpenId) {
      st.observedSenders.add(meta.senderOpenId);
      st.senderOpenId = meta.senderOpenId;
    }
    if (meta.senderEmail) st.senderEmail = meta.senderEmail;
    if (meta.chatType === "group" || sysGroupHint || st.observedSenders.size > 1) {
      st.chatType = "group";
    } else if (meta.chatType === "p2p" && st.chatType === "local") {
      st.chatType = "p2p";
    }

    try {
      const res = callMemctlSync(["bridge", "open"], {
        host: "pi",
        session: st.sessionId,
        workspace: resolveWorkspace(ctx),
        chat_type: st.chatType,
        chat_id: st.chatId,
        sender_open_id: st.chatType === "group" ? "" : st.senderOpenId,
        sender_email: st.chatType === "group" ? "" : st.senderEmail,
        private: false,
        memory_tool_name: "memory",
        search_tool_name: "session_search",
        policy_tool_name: "memory_policy",
        memory_tool_enabled: true,
      });
      if (res?.ok && typeof res?.data?.snapshot === "string") {
        st.snapshot = res.data.snapshot;
      }
    } catch {
      // Degrade gracefully: never block Pi turn
    }
  }

  pi.on("session_start", (event, ctx) => {
    try {
      ensureBound(ctx, event?.reason || "startup");
    } catch {
      // non-fatal
    }
  });

  pi.on("session_tree", (_event, ctx) => {
    try {
      const st = ensureBound(ctx, "tree");
      // Reset archived set to entries currently on the active branch so new turns archive cleanly
      const branchInfo = extractBranchMessages(ctx);
      st.archivedEntries = new Set(branchInfo.messages.map((m) => m.entry));
    } catch {
      // non-fatal
    }
  });

  pi.on("before_agent_start", (event, ctx) => {
    try {
      const st = activeState || ensureBound(ctx, "startup");
      if (st.isPrivate) return undefined;
      const current = typeof event.systemPrompt === "string" ? event.systemPrompt : "";
      const promptText = event.messageType === "user" && typeof event.prompt === "string" ? event.prompt : "";
      // Freeze snapshot lazily on first prompt so Botmux group vs P2P chat type is accurately detected
      loadFrozenSnapshotOnce(st, ctx, promptText, current);
      if (!st.snapshot) return undefined;
      if (
        current.includes("[btw-memory 规则]") ||
        current.includes("[btw-memory 状态]") ||
        current.includes("[agent-memory 规则]")
      )
        return undefined;
      return {
        systemPrompt: current ? `${current}\n\n${st.snapshot}` : st.snapshot,
      };
    } catch {
      return undefined;
    }
  });

  pi.on("agent_end", (event) => {
    const sr = lastAssistantStopReason(event);
    if (sr !== undefined) lastStopReason = sr;
  });

  pi.on("agent_settled", async (event, ctx) => {
    const stopReason = lastStopReason;
    lastStopReason = undefined;
    try {
      const st = activeState || ensureBound(ctx, "startup");
      if (st.isPrivate) return;

      const outcome = !event?.aborted && stopReason !== "error" ? "complete" : "incomplete";
      const branchInfo = extractBranchMessages(ctx);
      if (branchInfo.detectedChatType === "group") st.chatType = "group";
      else if (branchInfo.detectedChatType === "p2p" && st.chatType === "local") st.chatType = "p2p";
      if (branchInfo.detectedChatId && !st.chatId) st.chatId = branchInfo.detectedChatId;

      const delta = branchInfo.messages.filter((m) => !st.archivedEntries.has(m.entry));
      if (delta.length === 0) return;

      // Mark optimistically before ingest; DB deduplicates on (sid, entry) and (sid, turn_key)
      for (const m of delta) st.archivedEntries.add(m.entry);

      const turnKey =
        [...delta].reverse().find((m) => m.role === "user")?.entry || branchInfo.latestUserTurnKey || "";

      await callMemctlAsync(["bridge", "ingest"], {
        v: 1,
        event: "turn_settled",
        host: "pi",
        session: st.sessionId,
        workspace: resolveWorkspace(ctx),
        turn_key: turnKey,
        outcome,
        private: false,
        chat_type: st.chatType,
        chat_id: st.chatId,
        messages: delta,
      });
    } catch {
      // never disrupt host reply
    }
  });

  pi.registerTool({
    name: "memory",
    label: "Memory",
    description:
      "Save, list, update, forget, or inspect revision history of verified long-term user preferences or shared conventions. " +
      "Never save temporary one-off requests, guesses, or credentials. Always cite evidence.quote from current conversation on put.",
    parameters: Type.Object({
      action: StringEnum(["put", "list", "forget", "history"] as const, { description: "Operation to perform." }),
      scope: StringEnum(["user", "project", "context", "chat"] as const, {
        description:
          "user for personal preferences, project for workspace conventions, context for multi-channel shared context, chat for single-group rules.",
      }),
      key: Type.Optional(Type.String({ description: "Stable lowercase dotted key, e.g. package.manager" })),
      value: Type.Optional(Type.String({ description: "Concise factual statement (required for put)." })),
      expected_rev: Type.Optional(
        Type.Integer({ description: "0 to create a new key; current rev from snapshot or list to update/forget." }),
      ),
      limit: Type.Optional(Type.Integer({ description: "Max revision rows to return for action='history'." })),
      evidence: Type.Optional(
        Type.Object({
          quote: Type.Optional(Type.String({ description: "Exact substring from user message supporting this fact." })),
          entry: Type.Optional(Type.String({ description: "Optional entry ID." })),
        }),
      ),
    }),
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const st = activeState || ensureBound(ctx, "startup");
      if (st.isPrivate) {
        return {
          isError: true,
          content: [
            {
              type: "text",
              text: JSON.stringify({
                ok: false,
                error: { code: "PRIVATE_SESSION", message: "memory is disabled in non-persisted/private sessions" },
              }),
            },
          ],
        };
      }

      const branchInfo = extractBranchMessages(ctx);
      if (branchInfo.detectedChatType === "group") st.chatType = "group";
      else if (branchInfo.detectedChatType === "p2p" && st.chatType === "local") st.chatType = "p2p";
      if (branchInfo.detectedChatId && !st.chatId) st.chatId = branchInfo.detectedChatId;

      const res = await callMemctlAsync(["bridge", "tool"], {
        tool: "memory",
        args: params,
        context: {
          host: "pi",
          session: st.sessionId,
          workspace: resolveWorkspace(ctx),
          chat_type: st.chatType,
          chat_id: st.chatId,
          sender_open_id: st.chatType === "group" ? "" : (branchInfo.detectedSenderOpenId || st.senderOpenId),
          sender_email: st.chatType === "group" ? "" : (branchInfo.detectedSenderEmail || st.senderEmail),
          private: false,
          turn_key: branchInfo.latestUserTurnKey,
          live_messages: branchInfo.messages.slice(-20),
        },
      });

      return {
        isError: !res?.ok,
        content: [{ type: "text", text: JSON.stringify(res) }],
      };
    },
  });

  pi.registerTool({
    name: "session_search",
    label: "Session Search",
    description:
      "Search archived conversation history within the current project (FTS5 full-text query or around_entry window). " +
      "Use when the user asks about prior conversations, decisions, or reasons.",
    parameters: Type.Object({
      query: Type.Optional(Type.String({ description: "Literal keyword query (Chinese or English)." })),
      limit: Type.Optional(Type.Integer({ description: "Max hits (default 5, max 5)." })),
      context_id: Type.Optional(Type.String({ description: "Optional logical context filter (local/P2P sessions only)." })),
      host: Type.Optional(Type.String({ description: "Host name for around_entry mode (e.g. pi, agy, ext:meeting)." })),
      session: Type.Optional(Type.String({ description: "Session ID for around_entry mode." })),
      around_entry: Type.Optional(Type.String({ description: "Entry ID to fetch context around." })),
      window: Type.Optional(Type.Integer({ description: "Messages before/after anchor (default 2, max 5)." })),
    }),
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const st = activeState || ensureBound(ctx, "startup");
      const branchInfo = extractBranchMessages(ctx);
      if (branchInfo.detectedChatType === "group") st.chatType = "group";
      else if (branchInfo.detectedChatType === "p2p" && st.chatType === "local") st.chatType = "p2p";
      if (branchInfo.detectedChatId && !st.chatId) st.chatId = branchInfo.detectedChatId;

      const res = await callMemctlAsync(["bridge", "tool"], {
        tool: "session_search",
        args: params,
        context: {
          host: "pi",
          session: st.sessionId,
          workspace: resolveWorkspace(ctx),
          chat_type: st.chatType,
          chat_id: st.chatId,
          sender_open_id: st.chatType === "group" ? "" : (branchInfo.detectedSenderOpenId || st.senderOpenId),
          sender_email: st.chatType === "group" ? "" : (branchInfo.detectedSenderEmail || st.senderEmail),
          private: false,
        },
      });

      return {
        isError: !res?.ok,
        content: [{ type: "text", text: JSON.stringify(res) }],
      };
    },
  });

  pi.registerTool({
    name: "memory_policy",
    label: "Memory Policy",
    description:
      "Manage channel-to-context bindings, channel memory muting, and dynamic privacy deny rules conversationally. " +
      "Always call action='list_contexts' before bind_context to reuse existing context IDs. " +
      "Mutating actions in remote chats require verified owner/admin human evidence.",
    parameters: Type.Object({
      action: StringEnum(
        [
          "list_contexts",
          "bind_context",
          "unbind_context",
          "mute_channel",
          "unmute_channel",
          "add_deny",
          "remove_deny",
          "list_policies",
        ] as const,
        { description: "Policy action to perform." },
      ),
      query: Type.Optional(Type.String({ description: "Optional search filter for list_contexts." })),
      context_id: Type.Optional(Type.String({ description: "Logical context ID for bind_context (lowercase a-z0-9._-)." })),
      display_name: Type.Optional(Type.String({ description: "Human-friendly display name for the logical context." })),
      aliases: Type.Optional(Type.Array(Type.String(), { description: "Optional aliases for disambiguation across channels." })),
      chat_id: Type.Optional(Type.String({ description: "Optional target channel ID (local/P2P admin only)." })),
      kind: Type.Optional(StringEnum(["deny_keyword", "deny_pattern"] as const, { description: "Rule kind for add_deny/remove_deny." })),
      value: Type.Optional(Type.String({ description: "Keyword or regex pattern for add_deny/remove_deny." })),
      evidence: Type.Optional(
        Type.Object({
          quote: Type.Optional(Type.String({ description: "Exact substring from the admin user message requesting this change." })),
          entry: Type.Optional(Type.String({ description: "Optional entry ID." })),
        }),
      ),
    }),
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const st = activeState || ensureBound(ctx, "startup");
      if (st.isPrivate) {
        return {
          isError: true,
          content: [
            {
              type: "text",
              text: JSON.stringify({
                ok: false,
                error: { code: "PRIVATE_SESSION", message: "memory_policy is disabled in non-persisted/private sessions" },
              }),
            },
          ],
        };
      }

      const branchInfo = extractBranchMessages(ctx);
      if (branchInfo.detectedChatType === "group") st.chatType = "group";
      else if (branchInfo.detectedChatType === "p2p" && st.chatType === "local") st.chatType = "p2p";
      if (branchInfo.detectedChatId && !st.chatId) st.chatId = branchInfo.detectedChatId;

      const res = await callMemctlAsync(["bridge", "tool"], {
        tool: "memory_policy",
        args: params,
        context: {
          host: "pi",
          session: st.sessionId,
          workspace: resolveWorkspace(ctx),
          chat_type: st.chatType,
          chat_id: st.chatId,
          sender_open_id: st.chatType === "group" ? "" : (branchInfo.detectedSenderOpenId || st.senderOpenId),
          sender_email: st.chatType === "group" ? "" : (branchInfo.detectedSenderEmail || st.senderEmail),
          private: false,
          turn_key: branchInfo.latestUserTurnKey,
          live_messages: branchInfo.messages.slice(-20),
        },
      });

      return {
        isError: !res?.ok,
        content: [{ type: "text", text: JSON.stringify(res) }],
      };
    },
  });
}
