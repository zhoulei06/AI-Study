import assert from "node:assert/strict";
import test from "node:test";
import { describeSpan, duration, spanDetails } from "../src/lib/trace.ts";

test("trace distinguishes a negative verification from a failing call", () => {
  const verify = { kind: "verifier", attributes: { passed: false, evidenceCount: 0 }, status: "success" };
  assert.equal(describeSpan(verify), "验证未通过");
  assert.equal(spanDetails(verify), "0 条工具证据");
  assert.equal(spanDetails({ kind: "tool", status: "failed", attributes: { errorCode: "NOT_FOUND" } }), "NOT_FOUND");
  assert.equal(describeSpan({ kind: "memory", attributes: { cacheHit: true } }), "记忆缓存命中");
});

test("trace preserves short timings and omitted usage", () => {
  assert.equal(duration(0.02), "<1 ms");
  assert.equal(duration(1020), "1.02 s");
  assert.equal(spanDetails({ kind: "model", status: "success", attributes: {} }), "");
  assert.match(spanDetails({ kind: "model", status: "success",
    attributes: { firstTokenMs: 30, inputTokens: 42, outputTokens: 0 } }), /30 ms.*42.*0/);
});
