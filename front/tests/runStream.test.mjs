import assert from "node:assert/strict";
import test from "node:test";
import { HttpAgent } from "@ag-ui/client";
import { runEvents, runFetch } from "../src/lib/runStream.ts";

const url = "https://test.invalid/agent";
const run = { threadId: "thread", runId: "run" };
const start = { type: "RUN_STARTED", ...run };
const end = { type: "RUN_FINISHED", ...run, outcome: { type: "success" } };
const text = (delta) => ({ type: "TEXT_MESSAGE_CONTENT", messageId: "answer", delta });
const frame = (seq, event, id = "run") =>
  `id: ${id}:${seq}\ndata: ${JSON.stringify(event)}\n\n`;
const stream = body => new Response(body, { headers: { "Content-Type": "text/event-stream" } });
const subscription = () => ({ ...run, url, after: 0, signal: new AbortController().signal });

test("HttpAgent recovers a truncated frame without a second POST or duplicated text", async t => {
  const requests = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    requests.push([path, init.method ?? "GET"]);
    if (requests.length === 1) {
      return stream(frame(1, start) + frame(2, { type: "TEXT_MESSAGE_START", messageId: "answer", role: "assistant" })
        + frame(3, text("你好")) + frame(4, text("世界")).slice(0, -1));
    }
    return stream(frame(3, text("你好")) + frame(4, text("世界"))
      + frame(5, { type: "TEXT_MESSAGE_END", messageId: "answer" }) + frame(6, end));
  });
  const agent = new HttpAgent({ url, threadId: run.threadId, fetch: runFetch });
  agent.addMessage({ id: "user", role: "user", content: "test" });
  const received = [];
  await agent.runAgent({ runId: run.runId }, { onEvent({ event }) { received.push(event); } });
  assert.deepEqual(requests, [[url, "POST"], [url + "/conversations/thread/runs/run/events?after=3", "GET"]]);
  assert.equal(received.filter(e => e.type === "TEXT_MESSAGE_CONTENT").map(e => e.delta).join(""), "你好世界");
  assert.equal(received.at(-1).type, "RUN_FINISHED");
  assert.equal(agent.messages.at(-1).content, "你好世界");
});

test("refresh resumes after the snapshot cursor, including fragmented UTF-8, CRLF and keepalives", async t => {
  const bytes = new TextEncoder().encode((": keepalive\n\n" + frame(7, text("旧"))
    + frame(8, text("新")) + frame(9, end)).replaceAll("\n", "\r\n"));
  const paths = [];
  t.mock.method(globalThis, "fetch", async path => {
    paths.push(path);
    return stream(new ReadableStream({
      start(controller) {
        for (const byte of bytes) controller.enqueue(new Uint8Array([byte]));
        controller.close();
      },
    }));
  });
  const events = await Array.fromAsync(runEvents({ ...subscription(), after: 7 }));
  assert.deepEqual(events, [text("新"), end]);
  assert.deepEqual(paths, [url + "/conversations/thread/runs/run/events?after=7"]);
});

test("a sequence gap or a foreign frame cannot advance the cursor", async t => {
  const paths = [];
  t.mock.method(globalThis, "fetch", async path => {
    paths.push(path);
    return stream(paths.length === 1 ? frame(2, text("wrong"), "other") : frame(2, text("right")) + frame(3, end));
  });
  const initial = stream(frame(1, start) + frame(3, end));
  assert.deepEqual(await Array.fromAsync(runEvents({ ...subscription(), initial })), [start, text("right"), end]);
  assert.equal(paths.length, 2);
  assert.ok(paths.every(path => path.endsWith("?after=1")));
});

test("queue overflow reconnects but a persisted model error is terminal", async t => {
  const error = { type: "RUN_ERROR", code: "STREAM_INTERRUPTED", message: "partial" };
  const mock = t.mock.method(globalThis, "fetch", async () => stream(frame(2, error)));
  const initial = stream(frame(1, start) + `data: ${JSON.stringify(error)}\n\n`);
  assert.deepEqual(await Array.fromAsync(runEvents({ ...subscription(), initial })), [start, error]);
  assert.equal(mock.mock.callCount(), 1);
});

test("aborting a restored conversation closes its stream and prevents a reconnect", async t => {
  const controller = new AbortController();
  const mock = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected fetch"); });
  const initial = stream(new ReadableStream({
    start(output) { output.enqueue(new TextEncoder().encode(frame(1, start))); },
  }));
  const events = runEvents({ ...subscription(), initial, signal: controller.signal });
  assert.deepEqual((await events.next()).value, start);
  const next = events.next();
  controller.abort();
  await assert.rejects(next, { name: "AbortError" });
  assert.equal(mock.mock.callCount(), 0);
});

test("a rejected POST preserves HTTP error handling and does not start replay", async t => {
  const mock = t.mock.method(globalThis, "fetch", async () => new Response("{}", { status: 409 }));
  await assert.rejects(runFetch(url, { method: "POST", body: JSON.stringify(run) }));
  assert.equal(mock.mock.callCount(), 1);
});

test("lost POST headers are recovered with a read-only probe from zero", async t => {
  const requests = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    requests.push([path, init.method ?? "GET"]);
    if (requests.length === 1) throw new TypeError("connection reset");
    return stream(frame(1, start) + frame(2, end));
  });
  const result = await runFetch(url, { method: "POST", body: JSON.stringify(run) });
  assert.match(await result.text(), /RUN_FINISHED/);
  assert.deepEqual(requests, [[url, "POST"], [url + "/conversations/thread/runs/run/events?after=0", "GET"]]);
});
