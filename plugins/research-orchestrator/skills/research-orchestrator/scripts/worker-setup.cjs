"use strict";

function payloadOf(result) {
  if (result?.structuredContent) return result.structuredContent;
  for (const item of result?.content ?? []) {
    if (item?.type !== "text") continue;
    try {
      return JSON.parse(item.text);
    } catch {
      // Some desktop tools return the diagnostic as a plain text block.
    }
  }
  return null;
}

function normalizedPath(input) {
  if (typeof input !== "string" || !input) return null;
  const path = input.replace(/\\/g, "/").replace(/\/+$/, "");
  return /^(?:[a-z]:|\/\/)/i.test(path) ? path.toLowerCase() : path;
}

function planTarget(result, { workspace, hostId, projectRequired = false, allowProjectless = false }) {
  const data = payloadOf(result);
  const projectless = { state: "ready", target: { type: "projectless" } };
  if (result?.isError || !Array.isArray(data?.projects)) {
    const { code, detail } = readCreation(result);
    if (!projectRequired && allowProjectless) {
      return { ...projectless, projectLookup: { state: "failed", code, detail } };
    }
    return { state: "project_lookup_failed", code, detail };
  }

  const workspacePath = normalizedPath(workspace);
  const projects = data.projects.filter((project) => workspacePath !== null
    && ["local", "remote"].includes(project.projectKind)
    && project.hostId === hostId && normalizedPath(project.path) === workspacePath
    && typeof project.projectId === "string" && project.projectId.length > 0);
  if (projects.length > 1) return { state: "ambiguous_project" };
  if (projects.length === 1) {
    return { state: "ready", target: {
      type: "project", projectId: projects[0].projectId, environment: { type: "local" },
    } };
  }
  if (projectRequired || !allowProjectless) return { state: "project_not_found" };
  return projectless;
}

function readCreation(result) {
  const data = payloadOf(result);
  const id = data?.threadId;
  const clientId = data?.clientThreadId;
  if (!result?.isError && !data?.error && typeof id === "string" && id) {
    return { state: "created", threadId: id, hostId: data.hostId, turnId: data.turnId };
  }
  if (!result?.isError && !data?.error && typeof clientId === "string" && clientId) {
    return { state: "initializing", clientThreadId: clientId };
  }

  const error = typeof data?.error === "object" ? data.error : data;
  const message = error?.message ?? (typeof data?.error === "string" ? data.error : undefined)
    ?? result?.content?.find((item) => item?.type === "text")?.text;
  const detail = typeof message === "string"
    ? message.replace(/(\bbearer\s+|\b(?:access[_-]?token|api[_-]?key)\s*[:=]\s*)[^\s,;]+/gi, "$1[redacted]")
      .replace(/\b(?:sk-|gh[pousr]_|eyJ)[\w.-]{16,}/g, "[redacted]")
      .replace(/\s+/g, " ").trim().slice(0, 400)
    : "";
  const textCode = detail.match(/Mcp error:\s*(-\d+)/i);
  const code = error?.code ?? (textCode ? Number(textCode[1]) : undefined);
  return {
    state: "unconfirmed",
    ...(typeof code === "number" || typeof code === "string" ? { code } : {}),
    ...(detail ? { detail } : {}),
  };
}

module.exports = { planTarget, readCreation };
