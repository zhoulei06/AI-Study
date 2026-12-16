import { useEffect, useRef, useState } from "react";
import { historyRequest } from "../lib/conversationApi";
import { describeSpan, duration, spanDetails, states, type Span, type TraceSummary } from "../lib/trace";
import "./TracePanel.css";

type Trace = TraceSummary & { spans: Span[] };

export function TracePanel({ threadId }: { threadId: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const [list, setList] = useState<TraceSummary[]>([]);
  const [run, setRun] = useState("");
  const [detail, setDetail] = useState<Trace | null>(null);
  const [message, setMessage] = useState("");
  const path = "/" + encodeURIComponent(threadId);

  useEffect(() => {
    if (!open) return;
    let stale = false;
    historyRequest<TraceSummary[]>(path + "/traces").then(items => {
      if (stale) return;
      setList(items);
      if (items.length) setRun(items[0].runId);
      else setMessage("暂无记录。每轮运行结束后会保存执行链路。");
    }).catch(() => { if (!stale) setMessage("无法加载运行列表，请稍后重新打开。"); });
    return () => { stale = true; };
  }, [open, path]);

  useEffect(() => {
    if (!open || !run) return;
    let stale = false;
    historyRequest<Trace>(path + "/runs/" + encodeURIComponent(run) + "/trace").then(data => {
      if (stale) return;
      setDetail(data);
      setMessage("");
    }).catch(() => { if (!stale) setMessage("无法加载本轮执行链路。"); });
    return () => { stale = true; };
  }, [open, path, run]);

  function select(id: string) {
    setDetail(null);
    setMessage("加载中…");
    setRun(id);
  }

  return <>
    <button type="button" className="trace-open" onClick={() => {
      setList([]);
      select("");
      setOpen(true);
      dialog.current?.showModal();
    }}>执行链路</button>
    <dialog className="trace-panel" ref={dialog} aria-labelledby="trace-title" onClose={() => setOpen(false)}>
      <div className="trace-title">
        <h2 id="trace-title">执行链路</h2>
        <button type="button" onClick={() => dialog.current?.close()}>关闭</button>
      </div>
      {list.length > 0 && <select aria-label="最近 20 轮运行" value={run} onChange={e => select(e.target.value)}>
        {list.map(t => <option key={t.runId} value={t.runId}>
          {new Date(t.startedAt).toLocaleString()} · {states[t.status]} · {duration(t.durationMs)} · {t.runId.slice(0, 8)}
        </option>)}
      </select>}
      {message && <p role="status">{message}</p>}
      {open && detail && <Timeline trace={detail} />}
    </dialog>
  </>;
}

function Timeline({ trace }: { trace: Trace }) {
  const { usage, approval, sse } = trace;
  const percent = (ms: number) => 100 * ms / Math.max(trace.durationMs, 1) + "%";
  return <>
    {trace.errorCode && <p className="trace-warning">{trace.errorCode}</p>}
    {usage.model && <p>{usage.model} · 模型 {usage.modelCalls} 次 · 工具 {usage.toolCalls} 次 · 重试 {usage.retries} 次
      <br />Token 输入 {usage.inputTokens} · 输出 {usage.outputTokens}</p>}
    <p>SSE 事件 {sse.events} 条 · 提交 {sse.batches} 批 · 写入 {duration(sse.writeMs)}</p>
    {(approval.approved + approval.rejected > 0) && <p>审批通过 {approval.approved} 项 · 拒绝 {approval.rejected} 项</p>}
    <ol className="trace-list">
      {trace.spans.map(s => <li key={s.spanId}
        className={s.status !== "success" || s.attributes.passed === false ? "trace-warning" : ""}>
        <div>
          {s.parentId && "↳ "}{describeSpan(s)}
          <small>{spanDetails(s)}</small>
        </div>
        <div className="trace-track" title={"开始于 " + duration(s.startMs)}>
          <i style={{ left: percent(s.startMs), width: percent(s.durationMs) }} />
        </div>
        <span>{duration(s.durationMs)}</span>
      </li>)}
    </ol>
    {trace.droppedSpans > 0 && <p>已省略 {trace.droppedSpans} 个节点。</p>}
    <small>Trace ID · {trace.traceId}<br />Run ID · {trace.runId}</small>
  </>;
}
