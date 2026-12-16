export type Span = {
  spanId: number;
  parentId: number | null;
  kind: string;
  status: string;
  startMs: number;
  durationMs: number;
  attributes: Record<string, string | number | boolean>;
};

export type TraceSummary = {
  runId: string;
  traceId: string;
  startedAt: string;
  durationMs: number;
  status: string;
  errorCode: string | null;
  droppedSpans: number;
  usage: { model?: string; modelCalls?: number; toolCalls?: number; retries?: number;
           inputTokens?: number; outputTokens?: number };
  sse: { events: number; batches: number; writeMs: number };
  approval: { approved: number; rejected: number };
};

export const states: Record<string, string> = {
  completed: "已完成", failed: "失败", waiting: "等待审批", cancelled: "已取消",
  success: "成功", rejected: "已拒绝", unknown: "结果未知", running: "执行中",
};

export function duration(ms: number) {
  if (ms >= 1000) return (ms / 1000).toFixed(2) + " s";
  return ms < 1 ? "<1 ms" : Math.round(ms) + " ms";
}

export function describeSpan({ kind, attributes: a }: Span): string {
  switch (kind) {
    case "planner": return a.replan ? "重新规划" : a.mode === "direct" ? "直接执行" : "任务规划";
    case "memory": return a.cacheHit ? "记忆缓存命中" : "记忆检索";
    case "verifier": return a.passed === false ? "验证未通过" : "结果验证";
    case "model": return (a.purpose === "model" ? "模型调用" : String(a.purpose)) + " · 第 " + a.attempt + " 次";
    case "tool": return String(a.name);
    case "tool_attempt": return "调用尝试 " + a.attempt;
    default: return kind;
  }
}

export function spanDetails({ kind, attributes: a, status }: Span) {
  if (a.errorCode) return String(a.errorCode);
  if (status !== "success") return states[status] ?? status;
  if (kind === "memory") return a.candidates + " 条候选";
  if (kind === "tool") return a.readOnly ? "只读" : "写入";
  if (kind === "planner") return a.steps + " 步";
  if (kind === "model") return [
    typeof a.firstTokenMs === "number" && "首个分片 " + duration(a.firstTokenMs),
    typeof a.inputTokens === "number" && "输入 " + a.inputTokens + " · 输出 " + a.outputTokens,
  ].filter(Boolean).join(" · ");
  if (kind === "verifier") return a.evidenceCount + " 条工具证据";
  return "";
}
