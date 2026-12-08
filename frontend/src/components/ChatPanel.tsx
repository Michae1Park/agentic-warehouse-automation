import { useEffect, useRef, useState } from "react";
import { API_URL, onEvent } from "../api";
import Icon from "./Icon";
import TraceDrawer from "./TraceDrawer";

type ToolCall = { id: string; function: { name: string; arguments: string } };
type Message = {
  id: number;
  role: "user" | "assistant" | "tool";
  content: string;
  tool_calls?: ToolCall[];
  name?: string;
  tool_call_id?: string;
  run_id?: number | null;
};
type Approval = { id: number; tool: string; arguments: Record<string, unknown> };

const SUGGESTIONS = [
  "Prepare order #1045 and move it to dispatch",
  "Cycle count aisle B",
  "Prepare order #1044",
  "Are there any open exceptions?",
];

function newId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

function toolArgs(raw: string) {
  try {
    return Object.values(JSON.parse(raw || "{}")).join(", ");
  } catch {
    return raw;
  }
}

function conversationId() {
  try {
    const existing = localStorage.getItem("conversation_id");
    if (existing) return existing;
    const created = newId();
    localStorage.setItem("conversation_id", created);
    return created;
  } catch {
    return newId();
  }
}

function renderInline(text: string) {
  return text.split(/(\*\*[^*]+\*\*)/g).map((part, i) =>
    part.startsWith("**") ? <strong key={i}>{part.slice(2, -2)}</strong> : part,
  );
}

function cells(line: string) {
  return line.trim().replace(/^\||\|$/g, "").split("|").map((cell) => cell.trim());
}

function renderBlocks(text: string) {
  const lines = text.split("\n");
  const blocks: JSX.Element[] = [];
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].trim().startsWith("|")) {
      const rows: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) rows.push(lines[i++]);
      i--;
      const body = rows.filter((row) => !/^\s*\|[\s|:-]+\|\s*$/.test(row));
      const [header, ...data] = body.map(cells);
      blocks.push(
        <table key={i} className="msg-table">
          <thead>
            <tr>{header?.map((cell, c) => <th key={c}>{renderInline(cell)}</th>)}</tr>
          </thead>
          <tbody>
            {data.map((row, r) => (
              <tr key={r}>{row.map((cell, c) => <td key={c}>{renderInline(cell)}</td>)}</tr>
            ))}
          </tbody>
        </table>,
      );
    } else {
      blocks.push(<div key={i}>{lines[i] ? renderInline(lines[i]) : " "}</div>);
    }
  }
  return blocks;
}

function ApprovalCard({ approval }: { approval: Approval }) {
  const decide = (approve: boolean) =>
    fetch(`${API_URL}/api/agent/approvals/${approval.id}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ approve }),
    });
  return (
    <div className="approval">
      <div>
        <b>Approval needed</b>
        <span>
          The agent wants to call <code>{approval.tool}</code>({toolArgs(JSON.stringify(approval.arguments))})
        </span>
      </div>
      <div className="approval-actions">
        <button className="ghost" onClick={() => decide(false)}>Deny</button>
        <button className="approve" onClick={() => decide(true)}>Approve</button>
      </div>
    </div>
  );
}

const HARNESS = "[HARNESS REPLAN]";
const BLOCKER_TEXT: Record<string, string> = {
  short_stock: "is short on stock",
  task_paused: "is paused",
  manual_only: "needs a manual pick",
  priority_contention: "is waiting on a higher-priority order",
  robot_fault: "hit a robot fault",
  queue_blocked: "is waiting for the robot",
};

function replanNote(content: string): string | null {
  const trigger = content.split("\n")[0].replace(`${HARNESS} Trigger: `, "");
  if (trigger.startsWith("stock or task changed") || / tool calls without subgoal progress/.test(trigger)) return null;
  const items = [...trigger.matchAll(/(\d+) ([a-z_]+)(?: \(([^)]*)\))?/g)].map(([, id, code, detail]) => {
    const missing = detail?.match(/(SKU-\d+) not found at (\S+?);/);
    const reason = missing ? `${missing[1]} not found at ${missing[2]}` : "";
    return `order ${id} ${BLOCKER_TEXT[code] ?? code.replace(/_/g, " ")}${reason ? ` (${reason})` : ""}`;
  });
  const covered = content.match(/Paused orders: (.*)/)?.[1];
  const note = items.length ? items.join(", ") : trigger.replace(/_/g, " ");
  return `Re-planning: ${note}${covered?.includes("free stock covers it") ? ", free stock covers it" : ""}`;
}

function failedCallIds(messages: Message[]) {
  return new Set(
    messages
      .filter((m) => m.role === "tool" && m.tool_call_id && m.content.trimStart().startsWith('{"error"'))
      .map((m) => m.tool_call_id!),
  );
}

function withoutFailedCalls(messages: Message[]) {
  const failed = failedCallIds(messages);
  return messages
    .map((m) => (m.tool_calls?.length ? { ...m, tool_calls: m.tool_calls.filter((c) => !failed.has(c.id)) } : m))
    .filter((m) => m.role !== "assistant" || m.content || m.tool_calls === undefined || m.tool_calls.length > 0);
}

function visibleMessages(all: Message[]) {
  const messages = withoutFailedCalls(all);
  let lastText = "";
  return messages.filter((m) => {
    if (m.role === "user" && m.content.startsWith(HARNESS)) return replanNote(m.content) !== null;
    if (m.role !== "assistant" || !m.content || m.tool_calls?.length) return true;
    const repeat = m.content.trim() === lastText;
    lastText = m.content.trim();
    return !repeat;
  });
}

function MessageView({ message, onTrace }: { message: Message; onTrace?: (runId: number) => void }) {
  if (message.role === "tool") return null;
  if (message.role === "user" && message.content.startsWith("[SYSTEM EVENT]"))
    return <div className="msg event">{message.content.replace("[SYSTEM EVENT]", "").trim()}</div>;
  if (message.role === "user" && message.content.startsWith(HARNESS))
    return (
      <details className="msg event replan">
        <summary>{replanNote(message.content)}</summary>
        <pre>{message.content}</pre>
      </details>
    );
  if (message.role === "user") return <div className="msg user">{renderBlocks(message.content)}</div>;
  const calls = message.tool_calls ?? [];
  return (
    <div className="msg assistant">
      <span className="avatar">
        <Icon name="cube" size={16} />
      </span>
      <div className="msg-body">
        {message.content && <div className="msg-text">{renderBlocks(message.content)}</div>}
        {calls.length > 0 && (
          <div className="tools">
            {calls.map((call) => (
              <code key={call.id} className="tool-chip" title={call.function.arguments}>
                {call.function.name}
                <span>({toolArgs(call.function.arguments)})</span>
              </code>
            ))}
          </div>
        )}
        {onTrace && message.run_id && (
          <button className="trace-link" onClick={() => onTrace(message.run_id!)}>
            View trace
          </button>
        )}
      </div>
    </div>
  );
}

function finalOfRun(messages: Message[], index: number) {
  const message = messages[index];
  if (message.role !== "assistant" || message.tool_calls?.length || !message.run_id) return false;
  return !messages.slice(index + 1).some((m) => m.run_id === message.run_id && m.role === "assistant");
}

export default function ChatPanel() {
  const [conversation, setConversation] = useState(conversationId);
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [traceRun, setTraceRun] = useState<number | null>(null);
  const logRef = useRef<HTMLDivElement>(null);
  const base = `${API_URL}/api/agent/conversations/${conversation}/messages`;

  useEffect(() => {
    const load = () =>
      fetch(base)
        .then((res) => res.json())
        .then((data) => setMessages(Array.isArray(data) ? data : []))
        .catch(() => undefined);
    const loadApprovals = () =>
      fetch(`${API_URL}/api/agent/approvals?conversation_id=${conversation}`)
        .then((res) => res.json())
        .then((data) => setApprovals(Array.isArray(data) ? data : []))
        .catch(() => undefined);
    load();
    loadApprovals();
    return onEvent((event) => {
      if (event.entity_id !== conversation) return;
      if (event.entity === "agent_messages") load();
      if (event.entity === "agent_approvals") loadApprovals();
    });
  }, [base, conversation]);

  useEffect(() => {
    logRef.current?.scrollTo({ top: logRef.current.scrollHeight, behavior: "smooth" });
  }, [messages, busy]);

  const send = async (content: string) => {
    if (!content.trim() || busy) return;
    setInput("");
    setBusy(true);
    try {
      await fetch(base, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ content }),
      });
    } finally {
      setBusy(false);
    }
  };

  const reset = () => {
    const fresh = newId();
    try {
      localStorage.setItem("conversation_id", fresh);
    } catch {}
    setConversation(fresh);
  };

  const empty = messages.length === 0;

  return (
    <section className="chat">
      <header className="chat-head">
        <span>Operations Agent</span>
        <button className="ghost" onClick={reset} title="New conversation">
          <Icon name="plus" size={16} /> New chat
        </button>
      </header>
      <div className="chat-log" ref={logRef}>
        <div className="chat-column">
          {empty && (
            <div className="greeting">
              <h1>
                <span className="gradient">Hello, manager</span>
                <br />
                What should the warehouse do?
              </h1>
              <div className="suggestions">
                {SUGGESTIONS.map((s) => (
                  <button key={s} onClick={() => send(s)}>
                    {s}
                  </button>
                ))}
              </div>
            </div>
          )}
          {visibleMessages(messages).map((m) => (
            <MessageView key={m.id} message={m} onTrace={finalOfRun(messages, messages.findIndex((x) => x.id === m.id)) ? setTraceRun : undefined} />
          ))}
          {approvals.map((a) => (
            <ApprovalCard key={a.id} approval={a} />
          ))}
          {busy && (
            <div className="msg assistant">
              <span className="avatar thinking">
                <Icon name="cube" size={16} />
              </span>
              <div className="msg-body muted">Thinking…</div>
            </div>
          )}
        </div>
      </div>
      <form
        className="composer"
        onSubmit={(e) => {
          e.preventDefault();
          send(input);
        }}
      >
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask the warehouse agent"
          disabled={busy}
        />
        <button className="send" disabled={busy || !input.trim()} title="Send">
          <Icon name="send" />
        </button>
      </form>
      {traceRun !== null && <TraceDrawer runId={traceRun} onClose={() => setTraceRun(null)} />}
    </section>
  );
}
