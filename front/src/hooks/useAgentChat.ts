import { HttpAgent, type AGUIEvent } from "@ag-ui/client";
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import { agentUrl, historyRequest } from "../lib/conversationApi";
import { readError, formatError, errorMessage, checkedFetch } from "../lib/errors";
import { runEvents, runFetch } from "../lib/runStream";
import { readPlan } from "../lib/plans";
import type { ChatEntry, ConversationDetail, McpConfirm, PendingConfirm } from "../types/chat";

const EXAMPLES = [
  "帮我查询北京和上海的天气，对比后给出出行建议",
  "现在几点了？北京天气怎么样？再帮我算 23*17",
  "记一条笔记，标题是 Loop，正文是 Agent 会反复调用工具",
  "删除笔记 n3",
  "读取 notes://catalog，告诉我有哪些标题",
];

type UseAgentChatOptions = {
  onHistoryUpdated: () => Promise<unknown>;
  inputRef: RefObject<HTMLTextAreaElement | null>;
};

export function useAgentChat({ onHistoryUpdated, inputRef }: UseAgentChatOptions) {
  const [agent, setAgent] = useState(() => new HttpAgent({ url: agentUrl, fetch: runFetch }));
  const [entries, setEntries] = useState<ChatEntry[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [confirm, setConfirm] = useState<PendingConfirm | null>(null);
  const [mcpConfirm, setMcpConfirm] = useState<McpConfirm | null>(null);
  const [snapshotSeq, setSnapshotSeq] = useState(0);
  const [remoteRunning, setRemoteRunning] = useState(false);
  const [status, setStatus] = useState("idle");
  const [runId, setRunId] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const inFlight = useRef(false);
  const currentAgent = useRef(agent);
  const activeGeneration = useRef<string | null>(null);

  const applyDetail = useCallback((detail: ConversationDetail) => {
    const restored = new HttpAgent({ url: agentUrl, fetch: runFetch, threadId: detail.id, initialMessages: detail.messages });
    currentAgent.current = restored;
    setAgent(restored);
    setEntries(detail.entries);
    setConfirm(detail.confirm);
    setMcpConfirm(detail.mcpConfirm ?? null);
    setSnapshotSeq(detail.eventSeq ?? 0);
    setRemoteRunning(detail.status === "running");
    setStatus(detail.status);
    setRunId(detail.runId ?? null);
    setCancelling(detail.status === "running" && !!detail.cancelRequested);
    const structured = readError(detail.errorInfo);
    setError(structured ? formatError(structured) : detail.error ? "上次运行失败，请重新发起请求或联系维护人员。" : "");
  }, []);

  const restoreConversation = useCallback((detail: ConversationDetail) => {
    applyDetail(detail);
    setDraft("");
  }, [applyDetail]);

  // Live AG-UI delivery and replay from a persisted snapshot share the same UI updates.
  const applyEvent = useCallback((event: AGUIEvent, generationId: string) => {
    switch (event.type) {
      case "RUN_STARTED": {
        setRunId(event.runId);
        setStatus("running");
        break;
      }
      case "TEXT_MESSAGE_START": {
        setEntries((prev) => prev.some((item) => item.id === event.messageId)
          ? prev.map((item) => item.kind === "assistant" && item.id === event.messageId
            ? { ...item, streaming: true, status: "generating", activeGenerationId: generationId } : item)
          : [...prev, { kind: "assistant", id: event.messageId, text: "", streaming: true,
            status: "generating", activeGenerationId: generationId }]);
        break;
      }
      case "TEXT_MESSAGE_END": {
        setEntries((prev) => prev.map((item) => item.kind === "assistant" && item.id === event.messageId
          ? { ...item, streaming: false } : item));
        break;
      }
      case "TEXT_MESSAGE_CONTENT": {
        setEntries((prev) => prev.map((item) => item.kind === "assistant" && item.id === event.messageId
          ? { ...item, text: item.text + event.delta } : item));
        break;
      }
      case "STEP_STARTED": {
        setEntries((prev) => [...prev, { kind: "step", id: crypto.randomUUID(), name: event.stepName, running: true }]);
        break;
      }
      case "STEP_FINISHED": {
        if (event.stepName === "MCP 询问确认") setMcpConfirm(null);
        setEntries((prev) => {
          const index = lastRunningStep(prev, event.stepName);
          return index < 0 ? prev : prev.map((item, i) => i === index && item.kind === "step"
            ? { ...item, running: false } : item);
        });
        break;
      }
      case "REASONING_MESSAGE_CONTENT": {
        if (!event.delta) return;
        setEntries((prev) => {
          const exists = prev.some((item) => item.kind === "reasoning" && item.id === event.messageId);
          if (!exists) return [...prev, { kind: "reasoning", id: event.messageId, text: event.delta, streaming: true }];
          return prev.map((item) => item.kind === "reasoning" && item.id === event.messageId
            ? { ...item, text: item.text + event.delta } : item);
        });
        break;
      }
      case "REASONING_MESSAGE_END": {
        setEntries((prev) => prev.map((item) => item.kind === "reasoning" && item.id === event.messageId
          ? { ...item, streaming: false } : item));
        break;
      }
      case "TOOL_CALL_START": {
        setEntries((prev) => prev.some((item) => item.id === event.toolCallId)
          ? prev.map((item) => item.kind === "tool" && item.id === event.toolCallId ? { ...item, args: "" } : item) :
          [...prev, { kind: "tool", id: event.toolCallId, name: event.toolCallName, args: "", result: "" }]);
        break;
      }
      case "TOOL_CALL_ARGS": {
        setEntries((prev) => prev.map((item) => item.kind === "tool" && item.id === event.toolCallId
          ? { ...item, args: item.args + event.delta } : item));
        break;
      }
      case "TOOL_CALL_RESULT": {
        setEntries((prev) => prev.map((item) => item.kind === "tool" && item.id === event.toolCallId
          ? { ...item, result: asText(event.content) } : item));
        break;
      }
      case "ACTIVITY_SNAPSHOT": {
        if (event.activityType === "plan") {
          const plan = readPlan(event.content);
          if (plan) setEntries((prev) => prev.some((item) => item.id === event.messageId)
            ? prev.map((item) => item.id === event.messageId ? { kind: "plan", id: event.messageId, plan } : item)
            : [...prev, { kind: "plan", id: event.messageId, plan }]);
          return;
        }
        if (event.activityType === "mcp-confirm") {
          const record = event.content;
          if (record && typeof record === "object" && "id" in record && "message" in record &&
            typeof record.id === "string" && typeof record.message === "string") {
            setMcpConfirm({ id: record.id, message: record.message });
          }
          return;
        }
        if (event.activityType !== "card") return;
        const card = asCard(event.content);
        if (card) setEntries((prev) => [...prev, { kind: "card", id: event.messageId, ...card }]);
        break;
      }
      case "RUN_FINISHED": {
        if (event.outcome?.type === "interrupt") {
          const item = event.outcome.interrupts[0];
          if (item?.toolCallId) {
            const ids = item.metadata?.toolCallIds;
            setConfirm({ interruptId: item.id, toolCallId: item.toolCallId,
              toolCallIds: Array.isArray(ids) && ids.every(id => typeof id === "string") ? ids : undefined,
              message: item.message ?? "需要确认这次调用" });
            return;
          }
        }
        setConfirm(null);
        break;
      }
      case "RUN_ERROR": {
        const error = readError(event.metadata?.error);
        setError(error ? formatError(error) : "运行失败，请重新加载会话。");
        break;
      }
    }
  }, []);

  useEffect(() => {
    if (!remoteRunning || busy || !runId) return;
    const controller = new AbortController();
    const { signal } = controller;
    const stale = () => signal.aborted || currentAgent.current !== agent;
    async function follow(generationId: string) {
      let interrupted = false;
      try {
        for await (const event of runEvents({
          url: agentUrl, threadId: agent.threadId, runId: generationId, after: snapshotSeq, signal,
        })) {
          if (stale()) return;
          applyEvent(event, generationId);
        }
      } catch {
        if (stale()) return;
        interrupted = true;
      }
      // A final snapshot also restores the SDK message list for the next turn.
      if (stale()) return;
      try {
        const detail = await historyRequest<ConversationDetail>(`/${encodeURIComponent(agent.threadId)}`);
        if (stale()) return;
        if (interrupted && detail.runId === generationId && detail.status === "running") {
          setError("事件流重连失败，请重新加载会话。");
          return;
        }
        applyDetail(detail);
        await onHistoryUpdated();
      } catch {
        if (!stale()) setError("会话同步失败，请重新加载会话。");
      }
    }
    void follow(runId);
    return () => controller.abort();
  }, [agent, applyDetail, applyEvent, busy, onHistoryUpdated, remoteRunning, runId, snapshotSeq]);

  const execute = useCallback(async (
    parameters?: Parameters<HttpAgent["runAgent"]>[0],
  ) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setRunId(null);
    setCancelling(false);
    const generationId = crypto.randomUUID();
    activeGeneration.current = generationId;
    let requestError = "";
    try {
      await agent.runAgent({ ...parameters, runId: generationId }, {
        onEvent({ event }) {
          if (activeGeneration.current === generationId && currentAgent.current === agent) {
            applyEvent(event as AGUIEvent, generationId);
          }
        },
      });
    } catch (cause) {
      if (!(cause instanceof Error) || cause.name !== "AbortError") {
        requestError = errorMessage(cause);
        setError(requestError);
      }
    } finally {
      setMcpConfirm(null);
      setEntries((prev) => settleEntries(prev));
      inputRef.current?.focus();
      try {
        const detail = await historyRequest<ConversationDetail>(`/${encodeURIComponent(agent.threadId)}`);
        if (currentAgent.current === agent) applyDetail(detail);
        if (requestError && detail.runId !== generationId) setError(requestError);
        await onHistoryUpdated();
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : "会话列表刷新失败");
      } finally {
        inFlight.current = false;
        if (activeGeneration.current === generationId) activeGeneration.current = null;
        setBusy(false);
      }
    }
  }, [agent, applyDetail, applyEvent, inputRef, onHistoryUpdated]);

  const send = useCallback(async (text: string, activeId: string | null, loading: boolean) => {
    const content = text.trim();
    if (!content || inFlight.current || busy || confirm || loading || remoteRunning || !activeId) return;
    const id = crypto.randomUUID();
    setEntries((prev) => [...prev, { kind: "user", id, text: content }]);
    setDraft("");
    setError("");
    setBusy(true);
    agent.addMessage({ id, role: "user", content });
    await execute();
  }, [agent, busy, confirm, execute, remoteRunning]);

  const answer = useCallback(async (approved: boolean, loading: boolean) => {
    if (!confirm || inFlight.current || busy || loading || remoteRunning) return;
    const current = confirm;
    setConfirm(null);
    setBusy(true);
    setError("");
    await execute({
      resume: (current.toolCallIds ?? [current.toolCallId]).map(toolCallId => ({
        interruptId: current.interruptId,
        status: approved ? "resolved" as const : "cancelled" as const,
        payload: { approved, toolCallId },
      })),
    });
  }, [busy, confirm, execute, remoteRunning]);

  const resume = useCallback(async (loading: boolean) => {
    if (inFlight.current || busy || loading || remoteRunning || !runId ||
      (status !== "cancelled" && status !== "interrupted")) return;
    setBusy(true);
    setError("");
    await execute({ forwardedProps: { action: "continue", resumeOf: runId } });
  }, [busy, execute, remoteRunning, runId, status]);

  const stop = useCallback(async () => {
    if (cancelling || !runId || (!busy && !remoteRunning)) return;
    setCancelling(true);
    setError("");
    try {
      const detail = await historyRequest<ConversationDetail>(
        `/${encodeURIComponent(agent.threadId)}/cancel`, "POST", { runId },
      );
      // Let the subscription deliver pending deltas and the terminal state.
      if (currentAgent.current === agent && !busy && detail.status !== "running") applyDetail(detail);
    } catch (cause) {
      if (currentAgent.current !== agent) return;
      setCancelling(false);
      setError(cause instanceof Error ? cause.message : "取消失败，请刷新后重试");
    }
  }, [agent, applyDetail, busy, cancelling, remoteRunning, runId]);

  const answerMcp = useCallback(async (action: "accept" | "decline") => {
    if (!mcpConfirm) return;
    const current = mcpConfirm;
    setMcpConfirm(null);
    try {
      await checkedFetch(`${agentUrl}/elicit`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ id: current.id, action }),
      });
    } catch (cause) {
      setError(errorMessage(cause, "确认失败，请重新加载会话。"));
    }
  }, [mcpConfirm]);

  return {
    agent, entries, setEntries, draft, setDraft, busy, setBusy, error, setError,
    confirm, mcpConfirm, remoteRunning, setRemoteRunning, restoreConversation,
    status, cancelling, canCancel: !!runId && (busy || remoteRunning),
    canContinue: !!runId && (status === "cancelled" || status === "interrupted"),
    send, answer, answerMcp, stop, resume, examples: EXAMPLES,
  };
}

function settleEntries(entries: ChatEntry[]) {
  return entries.map((item): ChatEntry | null => {
    if (item.kind === "assistant") return { ...item, streaming: false };
    if (item.kind === "step") return { ...item, running: false };
    if (item.kind === "reasoning") return item.text.trim() ? { ...item, streaming: false } : null;
    return item;
  }).filter((item): item is ChatEntry => item !== null);
}

function lastRunningStep(entries: ChatEntry[], name: string) {
  for (let index = entries.length - 1; index >= 0; index -= 1) {
    const item = entries[index];
    if (item.kind === "step" && item.name === name && item.running) return index;
  }
  return -1;
}

function asCard(content: unknown): { title: string; subtitle: string; fields: { label: string; value: string }[] } | null {
  if (!content || typeof content !== "object") return null;
  const record = content as Record<string, unknown>;
  if (typeof record.title !== "string" || !record.title) return null;
  const fields = Array.isArray(record.fields) ? record.fields.flatMap((field) => {
    if (!field || typeof field !== "object") return [];
    const item = field as Record<string, unknown>;
    if (typeof item.label !== "string" || typeof item.value !== "string") return [];
    return [{ label: item.label, value: item.value }];
  }) : [];
  return { title: record.title, subtitle: typeof record.subtitle === "string" ? record.subtitle : "", fields };
}

function asText(content: unknown) {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content.map((part) => typeof part === "object" && part && "text" in part ? String(part.text) : "")
    .filter(Boolean).join("\n");
}
