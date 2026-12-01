"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const { planTarget, readCreation } = require("../plugins/research-orchestrator/skills/research-orchestrator/scripts/worker-setup.cjs");

const listError = { isError: true, content: [{
  type: "text",
  text: "tool call failed for codex_app/list_projects\nMcp error: -32000: Codex app tool request failed",
}] };
const options = { workspace: "D:/Research", hostId: "local", allowProjectless: true };

test("a list_projects transport error can use an authorized independent local chat", () => {
  const result = planTarget(listError, options);
  assert.equal(result.state, "ready");
  assert.deepEqual(result.target, { type: "projectless" });
  assert.equal(result.projectLookup.code, -32000);
  assert.match(result.projectLookup.detail, /Codex app tool request failed/);
});

test("the same transport error stops creation if the user requires a project", () => {
  const result = planTarget(listError, { ...options, projectRequired: true });
  assert.equal(result.state, "project_lookup_failed");
  assert.equal(result.code, -32000);
  assert.equal(result.target, undefined);
});

test("uses only a project on the correct host and workspace", () => {
  const local = { projectKind: "local", hostId: "local", path: "d:\\research\\", projectId: "real-id" };
  const payload = { structuredContent: { projects: [
    { ...local, projectId: "other-host", hostId: "other" },
    { ...local, projectId: "chatgpt", projectKind: "chatgpt" },
    local,
  ] } };
  assert.deepEqual(planTarget(payload, options), {
    state: "ready",
    target: { type: "project", projectId: "real-id", environment: { type: "local" } },
  });
  payload.structuredContent.projects.push({ ...local, projectId: "duplicate" });
  assert.deepEqual(planTarget(payload, options), { state: "ambiguous_project" });
});

test("projectless selection needs matching local workflow scope", () => {
  const payload = { structuredContent: { projects: [] } };
  assert.deepEqual(planTarget(payload, { ...options, allowProjectless: false }), {
    state: "project_not_found",
  });
  assert.deepEqual(planTarget(payload, options), { state: "ready", target: { type: "projectless" } });
});

test("an unresolved creation never yields a usable thread ID", () => {
  assert.deepEqual(readCreation({ structuredContent: { clientThreadId: "pending" } }), {
    state: "initializing", clientThreadId: "pending",
  });
  assert.deepEqual(readCreation({ content: [{ type: "text", text: JSON.stringify({
    threadId: "ready", hostId: "local", turnId: "first-turn",
  }) }] }), { state: "created", threadId: "ready", hostId: "local", turnId: "first-turn" });
  const result = readCreation({ isError: true, structuredContent: {
    threadId: "unconfirmed", error: { code: -32000, message: "access_token=private-value" },
  } });
  assert.deepEqual(result, { state: "unconfirmed", code: -32000, detail: "access_token=[redacted]" });
});
