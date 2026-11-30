"use strict";

function unpack(response) {
  if (!response || response.isError) return null;
  if (response.structuredContent) return response.structuredContent;

  const content = response.content?.find((item) => item.type === "text");
  try {
    return JSON.parse(content?.text);
  } catch {
    return null;
  }
}

function normalize(value) {
  return typeof value === "string" ? value.toLowerCase().replace(/[^a-z]/g, "") : "";
}

function isFinalForTurn(message, turnId) {
  return message?.turnId === turnId && message.phase === "final_answer"
    && typeof message.text === "string" && message.text.trim().length > 0;
}

async function waitForWorker(waitThreads, options) {
  const { threadId, hostId, ticket, baselineTurnId, turnId: expectedTurnId } = options;
  const target = { threadId, ...(hostId ? { hostId } : {}) };
  const timeoutMs = ticket ? Math.min(45_000, Math.max(0, options.timeoutMs ?? 45_000)) : 0;

  async function snapshot(afterCursor, timeout) {
    try {
      return unpack(await waitThreads({
        targets: [{ ...target, ...(afterCursor ? { afterCursor } : {}) }],
        timeoutMs: timeout,
      }));
    } catch {
      return null;
    }
  }

  function findPoll(payload) {
    if (!Array.isArray(payload?.polls)) return undefined;
    return payload.polls.find((poll) => poll?.thread?.id === threadId
      && (!hostId || poll.thread.hostId === hostId));
  }

  if (!threadId || (ticket && !/^[a-zA-Z0-9-]{8,80}$/.test(ticket))) {
    return { state: "invalid_dispatch" };
  }

  const payload = await snapshot(options.cursor, timeoutMs);
  const reason = normalize(payload?.wake?.reason);
  if (["userinput", "usermessage", "interruptedbyuserinput"].includes(reason)) {
    return { state: "steered" };
  }

  const poll = findPoll(payload);
  if (!poll || poll.schemaVersion !== 1 || typeof poll.cursor !== "string") {
    return { state: "unavailable" };
  }

  const threadStatus = poll.thread.status;
  const latestTurn = poll.latestTurn;
  const latestTurnId = latestTurn?.id ?? null;
  const cursor = poll.cursor;
  const control = { cursor, turnId: latestTurnId };
  const flags = threadStatus?.activeFlags;
  if (reason.includes("attention") || reason.includes("approval")
      || (Array.isArray(flags) && flags.some((flag) => /approval|userinput/.test(normalize(flag))))) {
    return { state: "attention", ...control };
  }
  if (threadStatus?.type === "systemError") return { state: "unavailable", ...control };

  if (!ticket) {
    if (threadStatus?.type === "active" || normalize(latestTurn?.status) === "inprogress") {
      return { state: "occupied", ...control };
    }
    const ready = ["idle", "notLoaded"].includes(threadStatus?.type);
    return { state: ready ? "ready" : "unavailable", ...control };
  }

  if (!latestTurnId || latestTurnId === baselineTurnId) return { state: "waiting", cursor };
  if (expectedTurnId && latestTurnId !== expectedTurnId) {
    return { state: "turn_conflict", ...control };
  }

  const status = normalize(latestTurn.status);
  const turnError = latestTurn.error;
  if (status === "failed" && (normalize(turnError?.codexErrorInfo) === "usagelimitexceeded"
      || /^(?:you've|you have) hit your usage limit/i.test(turnError?.message ?? ""))) {
    return { state: "worker_quota", ...control };
  }
  if (["failed", "interrupted", "cancelled", "canceled"].includes(status)) {
    return { state: "worker_stopped", ...control, reason: status };
  }
  if (status !== "completed") return { state: "waiting", ...control };

  let message = poll.latestAssistantMessage;
  if (!isFinalForTurn(message, latestTurnId)) {
    // A cursor can suppress message text that arrived before the turn completed.
    const refreshed = findPoll(await snapshot(undefined, 0));
    if (!refreshed) return { state: "unavailable", ...control };
    if (refreshed.latestTurn?.id !== latestTurnId) return { state: "turn_conflict", ...control };
    if (normalize(refreshed.latestTurn.status) !== "completed") {
      return { state: "waiting", ...control };
    }
    message = refreshed.latestAssistantMessage;
  }
  if (!isFinalForTurn(message, latestTurnId)) return { state: "no_final", ...control };

  const receipt = `科研回执 ${ticket}`;
  if (!message.text.split(/\r?\n/).some((line) => line.trim() === receipt)) {
    return { state: "receipt_mismatch", ...control };
  }

  return {
    state: "received",
    ...control,
    final: message.text.slice(0, 6_000),
    truncated: message.text.length > 6_000,
  };
}

module.exports = waitForWorker;
