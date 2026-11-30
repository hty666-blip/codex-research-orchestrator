"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const waitForWorker = require("../plugins/research-orchestrator/skills/research-orchestrator/scripts/wait-worker.cjs");

const dispatch = {
  threadId: "worker",
  hostId: "local",
  baselineTurnId: "previous",
  ticket: "receipt-17",
};
const final = "科研回执 receipt-17\n完成。结果位于交付文件。";

function response({
  turnId = "current",
  status = "completed",
  phase = "final_answer",
  body = final,
  flags = [],
  wake = "turnCompleted",
  error = null,
} = {}) {
  return { content: [{ type: "text", text: JSON.stringify({
    wake: { reason: wake },
    polls: [{
      schemaVersion: 1,
      cursor: "poll:2",
      thread: { id: "worker", hostId: "local", status: {
        type: status === "inProgress" ? "active" : "idle",
        activeFlags: flags,
      } },
      latestTurn: { id: turnId, status, error },
      latestAssistantMessage: body === null ? null : { turnId, phase, text: body },
    }],
  }) }] };
}

test("a baseline gives control metadata without the previous reply", async () => {
  const result = await waitForWorker(async () => response({ turnId: "previous" }), {
    threadId: dispatch.threadId,
    hostId: dispatch.hostId,
  });
  assert.deepEqual(result, { state: "ready", cursor: "poll:2", turnId: "previous" });
});

test("ignores a stale turn even when its receipt matches", async () => {
  const result = await waitForWorker(async () => response({ turnId: "previous" }), dispatch);
  assert.deepEqual(result, { state: "waiting", cursor: "poll:2" });
});

test("filters commentary and withholds final text while a turn is active", async () => {
  for (const phase of ["commentary", "final_answer"]) {
    const result = await waitForWorker(async () => response({ status: "inProgress", phase }), dispatch);
    assert.deepEqual(result, { state: "waiting", cursor: "poll:2", turnId: "current" });
  }
});

test("accepts the completed final for the matching turn and ticket", async () => {
  const result = await waitForWorker(async () => response(), { ...dispatch, turnId: "current" });
  assert.equal(result.state, "received");
  assert.equal(result.final, final);
  assert.equal(result.truncated, false);
});

test("re-reads a completed turn when the cursor omitted its final text", async () => {
  const calls = [];
  const result = await waitForWorker(async (args) => {
    calls.push(args);
    return args.targets[0].afterCursor ? response({ body: null }) : response();
  }, { ...dispatch, cursor: "poll:1" });
  assert.equal(result.final, final);
  assert.deepEqual(calls, [
    { targets: [{ threadId: "worker", hostId: "local", afterCursor: "poll:1" }], timeoutMs: 45_000 },
    { targets: [{ threadId: "worker", hostId: "local" }], timeoutMs: 0 },
  ]);
});

test("rejects another turn, a wrong receipt, and a completed commentary message", async () => {
  const cases = [
    [response(), { turnId: "different-turn" }, "turn_conflict"],
    [response({ body: "科研回执 another-ticket\n其他任务" }), {}, "receipt_mismatch"],
    [response({ phase: "commentary" }), {}, "no_final"],
  ];
  for (const [snapshot, options, state] of cases) {
    const result = await waitForWorker(async () => snapshot, { ...dispatch, ...options });
    assert.equal(result.state, state);
    assert.equal(result.final, undefined);
  }
});

test("surfaces control state for approval, failure and user steering", async () => {
  const cases = [
    [response({ status: "inProgress", flags: ["waitingOnApproval"] }), "attention"],
    [response({ status: "interrupted" }), "worker_stopped"],
    [response({ wake: "userInput" }), "steered"],
    [{ structuredContent: { polls: {} } }, "unavailable"],
  ];
  for (const [snapshot, state] of cases) {
    const result = await waitForWorker(async () => snapshot, dispatch);
    assert.equal(result.state, state);
    assert.equal(result.final, undefined);
  }
});

test("identifies a typed worker quota failure without exposing the error or intermediate output", async () => {
  const snapshot = response({ status: "failed", error: {
    codexErrorInfo: "usageLimitExceeded", message: "private quota error detail",
  } });
  const result = await waitForWorker(async () => snapshot, dispatch);
  assert.deepEqual(result, { state: "worker_quota", cursor: "poll:2", turnId: "current" });
});
