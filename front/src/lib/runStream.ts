import type { AGUIEvent } from "@ag-ui/client";
import { checkedFetch } from "./errors.ts";

type Subscription = {
  url: string;
  threadId: string;
  runId: string;
  after: number;
  signal: AbortSignal;
  initial?: Response;
};

function wait(ms: number, signal: AbortSignal) {
  signal.throwIfAborted();
  return new Promise<void>((resolve, reject) => {
    const abort = () => { clearTimeout(timer); reject(signal.reason); };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", abort);
      resolve();
    }, ms);
    signal.addEventListener("abort", abort, { once: true });
  });
}

// Only an empty line commits an SSE frame. Discard a truncated last frame so
// its ID is requested again, even if its JSON happened to be complete.
async function* frames(response: Response, signal: AbortSignal) {
  if (!response.body) throw new Error("缺少事件流");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  const close = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener("abort", close, { once: true });
  let buffer = "";
  try {
    while (true) {
      const timeout = setTimeout(close, 40000);
      const next = await reader.read().finally(() => clearTimeout(timeout));
      signal.throwIfAborted();
      if (next.done) return;
      buffer += next.value;
      let delimiter: RegExpExecArray | null;
      while ((delimiter = /\r?\n\r?\n/.exec(buffer))) {
        const lines = buffer.slice(0, delimiter.index).split(/\r?\n/);
        buffer = buffer.slice(delimiter.index + delimiter[0].length);
        const data = lines.filter(line => line.startsWith("data:")).map(line => line.slice(5)).join("\n");
        if (!data) continue;
        const id = lines.find(line => line.startsWith("id:"))?.slice(3).trim();
        const event: AGUIEvent = JSON.parse(data);
        if (typeof event?.type !== "string") throw new Error("事件格式错误");
        yield { id, event };
      }
    }
  } finally {
    signal.removeEventListener("abort", close);
    close();
    reader.releaseLock();
  }
}

export async function* runEvents({ url, threadId, runId, after, signal, initial }: Subscription) {
  const endpoint = `${url.replace(/\/$/, "")}/conversations/${encodeURIComponent(threadId)}/runs/${encodeURIComponent(runId)}/events`;
  let failures = 0;
  let cursor = after;
  while (true) {
    signal.throwIfAborted();
    let response = initial;
    initial = undefined;
    try {
      if (!response) {
        const timeout = new AbortController();
        const timer = setTimeout(() => timeout.abort(), 10000);
        response = await fetch(`${endpoint}?after=${cursor}`, {
          headers: { Accept: "text/event-stream" },
          signal: AbortSignal.any([signal, timeout.signal]),
          cache: "no-store",
        }).finally(() => clearTimeout(timer));
      }
      if (!response.ok) throw new Error("无法恢复事件流");
      for await (const { id, event } of frames(response, signal)) {
        signal.throwIfAborted();
        if (!id && event.type === "RUN_ERROR") {
          // Queue overflow is a transport disconnect. The worker is still alive.
          if (event.code === "STREAM_INTERRUPTED") break;
          yield event;
          return;
        }
        const prefix = runId + ":";
        if (!id?.startsWith(prefix) || !/^\d+$/.test(id.slice(prefix.length))) {
          throw new Error("事件游标不匹配");
        }
        const seq = Number(id.slice(prefix.length));
        if (seq <= cursor) continue;
        if (!Number.isSafeInteger(seq) || seq !== cursor + 1) break;
        if ((event.type === "RUN_STARTED" || event.type === "RUN_FINISHED") &&
            (event.runId !== runId || event.threadId !== threadId)) throw new Error("运行已变化");
        cursor = seq;
        failures = 0;
        yield event;
        if (event.type === "RUN_FINISHED" || event.type === "RUN_ERROR") return;
      }
    } catch (cause) {
      signal.throwIfAborted();
      if (response && response.status >= 400 && response.status < 500 &&
          ![408, 429].includes(response.status)) throw cause;
    }
    if (++failures > 4) throw new Error("事件流重连失败，请重新加载会话。");
    await wait(250 * 2 ** (failures - 1), signal);
  }
}

// Keep one continuous stream for the AG-UI decoder. Only the original request
// can create work. All reconnects are GETs, including after queue overflow.
export async function runFetch(url: string, init: RequestInit): Promise<Response> {
  if (typeof init.body !== "string") return checkedFetch(url, init);
  const { threadId, runId } = JSON.parse(init.body);
  const controller = new AbortController();
  const signal = init.signal ? AbortSignal.any([init.signal, controller.signal]) : controller.signal;
  let response: Response | undefined;
  try {
    response = await checkedFetch(url, init);
    if (!response.headers.get("content-type")?.includes("text/event-stream")) return response;
  } catch (cause) {
    // A network failure before headers does not tell us if POST was accepted.
    // Probe this exact run without resubmitting user messages or decisions.
    if (!(cause instanceof TypeError) || !threadId || !runId) throw cause;
    await wait(250, signal);
  }
  const events = runEvents({ url, threadId, runId, after: 0, signal, initial: response });
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    async pull(output) {
      const { value, done } = await events.next();
      if (done) output.close();
      else output.enqueue(encoder.encode(`data: ${JSON.stringify(value)}\n\n`));
    },
    async cancel() {
      controller.abort();
      await events.return(undefined);
    },
  });
  return new Response(stream, { headers: { "Content-Type": "text/event-stream" } });
}
