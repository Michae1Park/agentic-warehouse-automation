import { useEffect, useState } from "react";
import { API_URL } from "../api";

type Span = {
  id: number;
  parent_id: number | null;
  kind: string;
  name: string;
  status: string;
  offset_ms: number;
  duration_ms: number | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  attributes: Record<string, unknown>;
};
type Step = { task_id: number; seq: number; action: string; status: string; attempts: number; offset_ms: number; duration_ms: number | null };
type Trace = {
  run: Record<string, any>;
  spans: Span[];
  steps: Step[];
  gpu_cost_usd: number;
};
type Row = { key: string; depth: number; kind: string; label: string; detail: string; status: string; start: number; duration: number };

function rows(trace: Trace): Row[] {
  const children = new Map<number | null, Span[]>();
  trace.spans.forEach((span) => children.set(span.parent_id, [...(children.get(span.parent_id) ?? []), span]));
  const stepsByTask = new Map<number, Step[]>();
  trace.steps.forEach((step) => stepsByTask.set(step.task_id, [...(stepsByTask.get(step.task_id) ?? []), step]));
  const shown = new Set<number>();
  const out: Row[] = [];
  const visit = (span: Span, depth: number) => {
    const tokens = span.prompt_tokens != null ? `${span.prompt_tokens} in / ${span.completion_tokens} out` : "";
    const note = String(span.attributes.blocked ?? span.attributes.decision ?? span.attributes.error ?? "");
    out.push({
      key: `s${span.id}`, depth, kind: span.kind, label: span.name, status: span.status,
      detail: [tokens, note, span.attributes.injection_filtered ? "injection filtered" : ""].filter(Boolean).join(" · "),
      start: span.offset_ms, duration: span.duration_ms ?? 0,
    });
    (children.get(span.id) ?? []).forEach((child) => visit(child, depth + 1));
    if (span.name === "dispatch_task")
      ((span.attributes.task_ids as number[]) ?? []).forEach((taskId) => {
        if (shown.has(taskId)) return;
        shown.add(taskId);
        (stepsByTask.get(taskId) ?? []).forEach((step) =>
          out.push({
            key: `t${taskId}-${step.seq}`, depth: depth + 1, kind: "robot", label: `task ${taskId} · ${step.action}`,
            detail: step.attempts > 1 ? `${step.attempts} attempts` : "", status: step.status === "failed" ? "error" : "ok",
            start: step.offset_ms, duration: step.duration_ms ?? 0,
          }),
        );
      });
  };
  (children.get(null) ?? []).forEach((span) => visit(span, 0));
  return out;
}

export default function TraceDrawer({ runId, onClose }: { runId: number; onClose: () => void }) {
  const [trace, setTrace] = useState<Trace>();
  const [reason, setReason] = useState("");
  const [flagged, setFlagged] = useState<string | null>(null);

  useEffect(() => {
    fetch(`${API_URL}/api/agent/runs/${runId}/trace`)
      .then((res) => res.json())
      .then((data: Trace) => {
        setTrace(data);
        setFlagged(data.run.flagged);
      })
      .catch(() => undefined);
  }, [runId]);

  const flag = async () => {
    if (!reason.trim()) return;
    await fetch(`${API_URL}/api/agent/runs/${runId}/flag`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ reason }),
    });
    setFlagged(reason);
  };

  const list = trace ? rows(trace) : [];
  const total = Math.max(1, ...list.map((row) => row.start + row.duration));
  const run = trace?.run;

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <aside className="drawer" onClick={(e) => e.stopPropagation()}>
        <header className="drawer-head">
          <span>Run {runId} trace</span>
          <button className="ghost" onClick={onClose}>Close</button>
        </header>
        {run && (
          <div className="trace-stats">
            <div><b>{run.stop_reason ?? "running"}</b><span>stop reason</span></div>
            <div><b>{run.llm_calls} / {run.tool_calls}</b><span>LLM / tool calls</span></div>
            <div><b>{(run.prompt_tokens + run.completion_tokens).toLocaleString()}</b><span>tokens</span></div>
            <div><b>{(run.llm_ms / 1000).toFixed(1)}s</b><span>LLM time</span></div>
            <div><b>${trace!.gpu_cost_usd.toFixed(4)}</b><span>GPU cost (est.)</span></div>
            {run.resumed_from && <div><b>#{run.resumed_from}</b><span>resumed after restart</span></div>}
          </div>
        )}
        <div className="waterfall">
          {list.map((row) => (
            <div key={row.key} className={`span-row ${row.kind} ${row.status}`}>
              <div className="span-label" style={{ paddingLeft: row.depth * 14 }} title={row.detail}>
                <span className="span-kind">{row.kind}</span> {row.label}
                {row.detail && <span className="muted"> · {row.detail}</span>}
              </div>
              <div className="span-track">
                <div
                  className="span-bar"
                  style={{ left: `${(row.start / total) * 100}%`, width: `max(2px, ${(row.duration / total) * 100}%)` }}
                />
              </div>
              <div className="span-ms">{row.duration >= 1000 ? `${(row.duration / 1000).toFixed(1)}s` : `${row.duration}ms`}</div>
            </div>
          ))}
        </div>
        <footer className="drawer-foot">
          {flagged ? (
            <span className="muted">Flagged as an eval case: {flagged}</span>
          ) : (
            <>
              <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="What went wrong?" />
              <button className="ghost" onClick={flag} disabled={!reason.trim()}>Flag as eval case</button>
            </>
          )}
        </footer>
      </aside>
    </div>
  );
}
