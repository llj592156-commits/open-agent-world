import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { useConnectedCards } from "@oaw/plugin-api";
import type { DataSchema, DataSourceHost, FrontendPlugin, PluginViewProps } from "@oaw/plugin-api";
import "./style.css";

type Question = {
  id: string; title: string; category: string; difficulty: string; tags: string[];
  check_count: number; has_pytest: boolean;
};
type DataFileRef = { key: string; path: string; description: string };
type QuestionDetail = Question & {
  prompt: string; data_files?: DataFileRef[]; constraints: string[]; expected_artifacts: string[]; check_types: string[];
};
type ExportedDataFile = { path: string; size_bytes: number; content_base64: string; kind?: "data" | "starter" };
type SandboxWorkspace = { directory: string; sessionId?: string };
type SandboxWorkspaceMode = "isolated" | "continue_dag";
type SandboxCandidate = { id: string; name: string; connectedToAgent: boolean };
type SandboxEntry = { name: string; path: string; directory: boolean; blocked?: boolean; size?: number };
type PlanNode = {
  id: string;
  kind?: string;
  status?: string;
  label?: string;
  detail?: string;
  plan_id?: string | null;
  realized_by?: string | null;
};
type LiveAgentRun = {
  run_id: string;
  status: string;
  created_at?: string;
  updated_at?: string;
  finished_at?: string | null;
  error?: string | null;
  tool_count: number;
  active_tools: number;
  execution_phase?: string;
  awaiting?: string | null;
  last_signal?: string | null;
  progress_text?: string | null;
  activity_label: string;
  plan_title?: string;
  plan_nodes: PlanNode[];
};
type Criterion = {
  criterion_id: string; verify_method: string; passed: boolean; reason: string;
  weight: number; judge_error: boolean;
};
type Grade = {
  run_id: string; question_id: string; passed: boolean; score: number;
  passed_count: number; total_count: number; judge_error_count: number;
};
type Run = Grade & { agent_name: string; model_name: string; created_at: string };
type Report = Grade & { criteria: Criterion[] };
type Ranking = {
  agent_name: string; model_name: string; runs: number; questions_solved: number;
  mean_score: number; weighted_score: number;
};
type Overview = { question_count: number; run_count: number; leaderboard: Ranking[] };

const tabs = ["Questions", "Evaluate", "Runs & Leaderboard"] as const;
const pageSize = 50;
const benchChanges = new EventTarget();
const percent = (score: number) => new Intl.NumberFormat(undefined, {
  style: "percent", maximumFractionDigits: 1,
}).format(score);
const errorMessage = (error: unknown) => error instanceof Error ? error.message : String(error);

function downloadText(filename: string, content: string) {
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function copyText(content: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(content);
    return;
  }
  const area = document.createElement("textarea");
  area.value = content;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  document.execCommand("copy");
  document.body.removeChild(area);
}

function buildAgentEvalPrompt(cardName: string, cardId: string, agentName: string, questionIds: string[]) {
  const list = questionIds.map(id => `- \`${id}\``).join("\n");
  return [
    `You are connected to the MatAgentBench card "${cardName}" (${cardId}).`,
    `Run benchmark evaluation for the following hosted question${questionIds.length === 1 ? "" : "s"}:`,
    list,
    "",
    "For each question ID:",
    "1. Call `mab_get_question(question_id=...)` to read the complete task instructions, constraints, and expected output files.",
    "2. Produce all required code, scripts, and result files accurately (no placeholder or fabricated numbers).",
    "3. Call `mab_submit_solution` with `question_id`, `agent_name=\"" + agentName + "\"`, `model_name` (your active model name), `answer` (concise summary of your solution and key outputs), and `files` (mapping every required relative file path to its full UTF-8 text content).",
    "4. Summarize each question's returned score, passed/total check count, and any failed criteria.",
  ].join("\n");
}

function base64(file: File) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
    reader.onerror = () => reject(reader.error ?? new Error("Could not read " + file.name));
    reader.readAsDataURL(file);
  });
}

const SKIP_DIRS = new Set(["__pycache__", ".pytest_cache", ".git", "node_modules", ".venv", "venv"]);
const BLOCKED_HOOK_FILES = new Set([
  "conftest.py", "sitecustomize.py", "usercustomize.py",
  "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
]);
const BLOCKED_BIN_EXTS = [".pyc", ".pyo", ".pyd", ".so", ".dll", ".pth"];

function base64ToBytes(b64: string): Uint8Array {
  const binary = atob(b64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

async function fetchAgentSandboxInfo(agentId: string): Promise<{ sandboxes: SandboxCandidate[]; modelName: string }> {
  const resp = await fetch("/api/world");
  if (!resp.ok) throw new Error(`Failed to inspect canvas world (${resp.status})`);
  const world = await resp.json() as {
    nodes?: Array<{ id: string; type?: string; name?: string; title?: string; config?: Record<string, unknown> }>;
    edges?: Array<{ source?: string; target?: string; source_id?: string; target_id?: string }>;
  };
  const nodes = world.nodes ?? [];
  const edges = world.edges ?? [];
  const agentNode = nodes.find(n => n.id === agentId);
  const cfgModel = typeof agentNode?.config?.model === "string" && agentNode.config.model.trim()
    ? agentNode.config.model.trim()
    : "oaw:default";
  const linkedTargets = new Set<string>();
  for (const edge of edges) {
    const src = edge.source ?? edge.source_id;
    const dst = edge.target ?? edge.target_id;
    if (src === agentId && dst) linkedTargets.add(dst);
    if (dst === agentId && src) linkedTargets.add(src);
  }
  const sandboxes: SandboxCandidate[] = nodes
    .filter(n => n.type === "sandbox")
    .map(n => ({
      id: n.id,
      name: n.name || n.title || `Sandbox (${n.id.slice(0, 8)})`,
      connectedToAgent: linkedTargets.has(n.id),
    }))
    .sort((a, b) => Number(b.connectedToAgent) - Number(a.connectedToAgent));
  return { sandboxes, modelName: cfgModel };
}

type BatchItemState = "pending" | "staging" | "running" | "approving" | "grading" | "passed" | "failed" | "error" | "stopped";
interface BatchQueueItem {
  questionId: string;
  title: string;
  state: BatchItemState;
  score?: number;
  passedCount?: number;
  totalCount?: number;
  runId?: string;
  durationMs?: number;
  detail?: string;
}

interface PersistedBatchState {
  selectedIds: string[];
  items: BatchQueueItem[];
  workspacePolicy: "isolated" | "smart_dag";
  autoApprove: boolean;
  onFailure: "continue" | "stop";
  activeQuestionId?: string;
  activeRunId?: string;
  activeStage?: BatchItemState;
  wasRunning: boolean;
  updatedAt: number;
}

const BATCH_STORAGE_PREFIX = "mab_batch_queue_v1:";

function loadPersistedBatchState(cardId: string): PersistedBatchState | null {
  try {
    const raw = window.localStorage.getItem(BATCH_STORAGE_PREFIX + cardId);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<PersistedBatchState>;
    if (!parsed || typeof parsed !== "object") return null;
    return {
      selectedIds: Array.isArray(parsed.selectedIds) ? parsed.selectedIds.filter((s): s is string => typeof s === "string") : [],
      items: Array.isArray(parsed.items) ? parsed.items : [],
      workspacePolicy: parsed.workspacePolicy === "smart_dag" ? "smart_dag" : "isolated",
      autoApprove: typeof parsed.autoApprove === "boolean" ? parsed.autoApprove : true,
      onFailure: parsed.onFailure === "stop" ? "stop" : "continue",
      activeQuestionId: typeof parsed.activeQuestionId === "string" ? parsed.activeQuestionId : undefined,
      activeRunId: typeof parsed.activeRunId === "string" ? parsed.activeRunId : undefined,
      activeStage: parsed.activeStage,
      wasRunning: Boolean(parsed.wasRunning),
      updatedAt: typeof parsed.updatedAt === "number" ? parsed.updatedAt : Date.now(),
    };
  } catch {
    return null;
  }
}

function savePersistedBatchState(cardId: string, state: PersistedBatchState): void {
  try {
    window.localStorage.setItem(BATCH_STORAGE_PREFIX + cardId, JSON.stringify(state));
  } catch {
    // Ignore quota or storage restriction errors
  }
}

function formatElapsedMs(ms: number): string {
  const sec = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return m > 0 ? `${m}m ${s}s` : `${s}s`;
}

const TERMINAL_RUN_STATUSES = new Set(["succeeded", "failed", "interrupted", "cancelled", "error"]);

function sleepMs(ms: number): Promise<void> {
  return new Promise(resolve => window.setTimeout(resolve, ms));
}

type RawRunToolTraceEntry = {
  type?: string;
  tool_name?: string;
  name?: string;
  phase?: string;
  text?: string;
  author?: string;
  timestamp?: string;
};

type RawAgentRunRow = {
  run_id: string;
  status: string;
  created_at?: string;
  updated_at?: string;
  finished_at?: string | null;
  error?: string | null;
  lifecycle?: {
    tool_count?: number;
    active_tools?: number;
    awaiting?: string | null;
    last_signal?: string | null;
    progress?: string | { text?: string; phase?: string } | null;
    model_requests?: Array<unknown>;
    tool_trace?: RawRunToolTraceEntry[];
    execution_graph?: { phase?: string; title?: string; nodes?: PlanNode[] };
  };
};

function extractProgressText(progress: RawAgentRunRow["lifecycle"] extends infer L ? L extends { progress?: infer P } ? P : unknown : unknown): string | null {
  if (typeof progress === "string" && progress.trim()) return progress.trim();
  if (progress && typeof progress === "object") {
    const obj = progress as { text?: unknown; phase?: unknown };
    if (typeof obj.text === "string" && obj.text.trim()) return obj.text.trim();
    if (typeof obj.phase === "string" && obj.phase.trim()) return obj.phase.trim();
  }
  return null;
}

function extractActivityLabel(row: RawAgentRunRow): string {
  const lc = row.lifecycle;
  const egPhase = lc?.execution_graph?.phase;
  const progressText = extractProgressText(lc?.progress);
  const activeTools = Number(lc?.active_tools ?? 0);
  const trace = Array.isArray(lc?.tool_trace) ? lc.tool_trace : [];
  const lastTrace = trace.length ? trace[trace.length - 1] : undefined;

  if (row.status === "succeeded") {
    if (egPhase === "waiting") return "Waiting for external background job";
    return "Completed";
  }
  if (row.status === "cancelled") return "Cancelled";
  if (row.status === "failed") return row.error ? `Failed: ${row.error.slice(0, 80)}` : "Failed";
  if (row.status === "interrupted") return "Interrupted";

  if (row.status === "waiting" || egPhase === "waiting" || lc?.awaiting) {
    return `Waiting${lc?.awaiting ? `: ${lc.awaiting}` : ""}`;
  }
  if (progressText && /compact/i.test(progressText)) {
    return progressText;
  }
  if (activeTools > 0 || lastTrace?.type === "tool_started") {
    const toolName = lastTrace?.tool_name || lastTrace?.name;
    if (toolName) return `Running tool: ${toolName}`;
    return `Running ${activeTools || 1} tool call(s)…`;
  }
  if (Array.isArray(lc?.model_requests) && lc.model_requests.length > 0) {
    return "Calling model…";
  }
  if (progressText) return progressText;
  if (lastTrace?.type === "tool_completed") {
    const toolName = lastTrace.tool_name || lastTrace.name;
    return toolName ? `Thinking after ${toolName}…` : "Thinking after tool call…";
  }
  if (lastTrace?.type === "agent_progress" && (lastTrace.text || lastTrace.phase)) {
    return String(lastTrace.text || lastTrace.phase);
  }
  if (lc?.last_signal === "agent_progress") return "Agent reasoning…";
  return row.status === "running" ? "Calling model / thinking…" : row.status;
}

async function fetchAgentRunRows(agentId: string): Promise<RawAgentRunRow[]> {
  const resp = await fetch(`/api/runs?agent_id=${encodeURIComponent(agentId)}`);
  if (!resp.ok) return [];
  const rows = await resp.json() as RawAgentRunRow[];
  return Array.isArray(rows) ? rows : [];
}

function toLiveAgentRun(row: RawAgentRunRow): LiveAgentRun {
  const eg = row.lifecycle?.execution_graph;
  const planNodes = (eg?.nodes ?? []).filter(n => n.kind === "plan");
  return {
    run_id: row.run_id,
    status: row.status,
    created_at: row.created_at,
    updated_at: row.updated_at,
    finished_at: row.finished_at,
    error: row.error,
    tool_count: Number(row.lifecycle?.tool_count ?? 0),
    active_tools: Number(row.lifecycle?.active_tools ?? 0),
    execution_phase: eg?.phase,
    awaiting: row.lifecycle?.awaiting ?? null,
    last_signal: row.lifecycle?.last_signal ?? null,
    progress_text: extractProgressText(row.lifecycle?.progress),
    activity_label: extractActivityLabel(row),
    plan_title: eg?.title,
    plan_nodes: planNodes,
  };
}

async function fetchAgentRunById(runId: string): Promise<LiveAgentRun | null> {
  if (!runId) return null;
  const resp = await fetch(`/api/runs/${encodeURIComponent(runId)}`);
  if (!resp.ok) return null;
  const row = await resp.json() as RawAgentRunRow;
  if (!row?.run_id) return null;
  return toLiveAgentRun(row);
}

async function fetchLatestAgentRun(agentId: string): Promise<LiveAgentRun | null> {
  const rows = await fetchAgentRunRows(agentId);
  if (!rows.length) return null;
  // /api/runs returns oldest-first in some builds; pick latest by created_at
  const latest = [...rows].sort((a, b) => String(b.created_at ?? "").localeCompare(String(a.created_at ?? "")))[0];
  return toLiveAgentRun(latest);
}

async function dispatchAgentRun(
  agentId: string,
  prompt: string,
  freshContext = false,
  sessionId?: string,
): Promise<string> {
  const resp = await fetch(`/api/agents/${encodeURIComponent(agentId)}/run`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-OAW-State-Session": sessionId || "default",
    },
    body: JSON.stringify({
      prompt,
      ...(freshContext ? { fresh_context: true } : {}),
    }),
  });
  const text = await resp.text().catch(() => "");
  let payload: Record<string, unknown> | null = null;
  try {
    payload = text ? JSON.parse(text) as Record<string, unknown> : null;
  } catch {
    payload = null;
  }
  if (!resp.ok) {
    const errObj = payload?.error as { message?: string } | undefined;
    const msg = errObj?.message || (typeof payload?.detail === "string" ? payload.detail : "") || text || resp.statusText;
    throw new Error(`Failed to start Agent run (${resp.status}): ${msg}`);
  }
  const runId = typeof payload?.run_id === "string" ? payload.run_id.trim() : "";
  if (!runId) {
    throw new Error(`Agent run request accepted but no run_id was returned: ${text.slice(0, 200)}`);
  }
  return runId;
}

function sandboxSessionHeaders(sessionId?: string): Record<string, string> {
  return sessionId ? { "X-OAW-State-Session": sessionId } : {};
}

async function ensureSandboxReady(sandboxId: string): Promise<SandboxWorkspace> {
  const startResp = await fetch(`/api/sandboxes/${encodeURIComponent(sandboxId)}/start`, { method: "POST" });
  if (!startResp.ok && startResp.status !== 409) {
    const detail = await startResp.text().catch(() => "");
    throw new Error(`Could not start Sandbox (${startResp.status}): ${detail || startResp.statusText}`);
  }
  const ctxResp = await fetch(`/api/nodes/${encodeURIComponent(sandboxId)}/workspace-context`);
  if (!ctxResp.ok) return { directory: "" };
  const ctx = await ctxResp.json() as { writable_directory?: string; directory?: string; session_id?: string };
  return {
    directory: (ctx.writable_directory || ctx.directory || "").replace(/^\/+|\/+$/g, ""),
    sessionId: ctx.session_id,
  };
}

async function ensureSandboxDir(sandboxId: string, relDir: string, sessionId?: string) {
  const parts = relDir.split("/").filter(Boolean);
  let cur = "";
  for (const part of parts) {
    cur = cur ? `${cur}/${part}` : part;
    const resp = await fetch(
      `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?path=${encodeURIComponent(cur)}&directory=true`,
      { method: "POST", headers: sandboxSessionHeaders(sessionId) },
    );
    if (!resp.ok && resp.status !== 409) {
      const txt = await resp.text().catch(() => "");
      if (!txt.toLowerCase().includes("exist") && !txt.toLowerCase().includes("conflict")) {
        throw new Error(`Failed to create Sandbox directory ${cur} (${resp.status})`);
      }
    }
  }
}

function parseDagQuestionKey(questionId: string): { kind: "dag" | "debug" | "pilot" | "other"; repo: string; commitNum: number | null } {
  const dagMatch = /^DAG_(.+)_C(\d+)$/i.exec(questionId);
  if (dagMatch) return { kind: "dag", repo: dagMatch[1].toLowerCase(), commitNum: Number(dagMatch[2]) };
  const dbgMatch = /^DBG_(.+?)(?:_debug_|$)/i.exec(questionId);
  if (dbgMatch) return { kind: "debug", repo: dbgMatch[1].toLowerCase(), commitNum: null };
  const pilotMatch = /^PILOT_(.+)_C(\d+)(?:_|$)/i.exec(questionId);
  if (pilotMatch) return { kind: "pilot", repo: pilotMatch[1].toLowerCase(), commitNum: Number(pilotMatch[2]) };
  return { kind: "other", repo: "", commitNum: null };
}

function recommendWorkspaceMode(
  prevQuestionId: string,
  nextQuestionId: string,
): { mode: SandboxWorkspaceMode; reason: string } {
  if (!nextQuestionId) {
    return { mode: "isolated", reason: "Clean Sandbox before starting a task." };
  }
  if (prevQuestionId && prevQuestionId === nextQuestionId) {
    return { mode: "isolated", reason: "Re-running the same question — cleaning Sandbox for a fresh attempt." };
  }
  const next = parseDagQuestionKey(nextQuestionId);
  if (next.kind === "debug") {
    return { mode: "isolated", reason: "Debug branch — cleaning Sandbox before staging starter files." };
  }
  if (prevQuestionId) {
    const prev = parseDagQuestionKey(prevQuestionId);
    if (
      prev.kind === "dag" &&
      next.kind === "dag" &&
      prev.repo === next.repo &&
      prev.commitNum !== null &&
      next.commitNum !== null &&
      next.commitNum > prev.commitNum
    ) {
      return {
        mode: "continue_dag",
        reason: `Downstream commit in the same DAG (C${prev.commitNum} → C${next.commitNum}) — keeping upstream Sandbox outputs.`,
      };
    }
  }
  return { mode: "isolated", reason: "Independent or new-DAG task — cleaning Sandbox before staging inputs." };
}

async function clearSandboxWorkspace(
  sandboxId: string,
  workspace: SandboxWorkspace,
): Promise<number> {
  const { directory: dirPrefix, sessionId } = workspace;
  const headers = sandboxSessionHeaders(sessionId);
  const listUrl = `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?operation=list&root=workspace&path=${encodeURIComponent(dirPrefix)}`;
  const resp = await fetch(listUrl, { headers });
  if (resp.status === 404 || resp.status === 422) return 0;
  if (!resp.ok) {
    const msg = await resp.text().catch(() => resp.statusText);
    throw new Error(`Failed to list Sandbox directory before cleanup (${resp.status}): ${msg}`);
  }
  const payload = await resp.json() as { entries?: SandboxEntry[] };
  let removed = 0;
  for (const entry of payload.entries ?? []) {
    if (entry.blocked || !entry.path) continue;
    // Never attempt to delete the workspace root itself
    if (entry.path === dirPrefix) continue;
    const del = await fetch(
      `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?path=${encodeURIComponent(entry.path)}`,
      { method: "DELETE", headers },
    );
    if (!del.ok && del.status !== 404 && del.status !== 422) {
      const msg = await del.text().catch(() => del.statusText);
      throw new Error(`Failed to clear "${entry.name}" from Sandbox (${del.status}): ${msg}`);
    }
    if (del.ok) removed += 1;
  }
  return removed;
}

async function stageDataFilesIntoSandbox(
  sandboxId: string,
  workspace: SandboxWorkspace,
  files: ExportedDataFile[],
  mode: SandboxWorkspaceMode,
): Promise<{ stagedData: string[]; stagedStarter: string[] }> {
  const { directory: dirPrefix, sessionId } = workspace;
  if (dirPrefix) await ensureSandboxDir(sandboxId, dirPrefix, sessionId);
  const stagedData: string[] = [];
  const stagedStarter: string[] = [];
  for (const file of files) {
    const kind = file.kind ?? "data";
    // In Continue DAG mode, keep upstream agent outputs instead of overwriting with starter snapshots
    if (mode === "continue_dag" && kind === "starter") continue;
    const cleanRel = file.path.replace(/^\/+/, "");
    const targetPath = dirPrefix ? `${dirPrefix}/${cleanRel}` : cleanRel;
    const parent = targetPath.includes("/") ? targetPath.slice(0, targetPath.lastIndexOf("/")) : "";
    if (parent) await ensureSandboxDir(sandboxId, parent, sessionId);
    // Delete prior copy if re-staging the same benchmark question
    await fetch(
      `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?path=${encodeURIComponent(targetPath)}`,
      { method: "DELETE", headers: sandboxSessionHeaders(sessionId) },
    ).catch(() => undefined);
    const bytes = base64ToBytes(file.content_base64);
    const up = await fetch(
      `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?path=${encodeURIComponent(targetPath)}`,
      { method: "POST", headers: { ...sandboxSessionHeaders(sessionId), "Content-Type": "application/octet-stream" }, body: bytes },
    );
    if (!up.ok) {
      const msg = await up.text().catch(() => up.statusText);
      throw new Error(`Failed to upload ${cleanRel} into Sandbox (${up.status}): ${msg}`);
    }
    if (kind === "starter") {
      stagedStarter.push(cleanRel);
    } else {
      stagedData.push(cleanRel);
    }
  }
  return { stagedData, stagedStarter };
}

async function collectSubmissionFromSandbox(
  sandboxId: string,
  workspace: SandboxWorkspace,
  stagedDataPaths: Set<string>,
): Promise<Record<string, string>> {
  const { directory: dirPrefix, sessionId } = workspace;
  const binaryFiles: Record<string, string> = Object.create(null);

  async function walk(curPath: string, depth: number) {
    if (depth > 8) return;
    const url = `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?operation=list&root=workspace&path=${encodeURIComponent(curPath)}`;
    const resp = await fetch(url, { headers: sandboxSessionHeaders(sessionId) });
    if (!resp.ok) throw new Error(`Failed to list Sandbox directory "${curPath}" (${resp.status})`);
    const payload = await resp.json() as { entries?: SandboxEntry[] };
    for (const entry of payload.entries ?? []) {
      if (entry.blocked) continue;
      if (entry.directory) {
        if (SKIP_DIRS.has(entry.name)) continue;
        await walk(entry.path, depth + 1);
        continue;
      }
      const lower = entry.name.toLowerCase();
      if (BLOCKED_HOOK_FILES.has(lower) || BLOCKED_BIN_EXTS.some(ext => lower.endsWith(ext))) continue;
      const rel = dirPrefix && entry.path.startsWith(dirPrefix + "/")
        ? entry.path.slice(dirPrefix.length + 1)
        : entry.path;
      if (!rel || stagedDataPaths.has(rel)) continue;
      const dlUrl = `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?operation=download&root=workspace&path=${encodeURIComponent(entry.path)}`;
      const dl = await fetch(dlUrl, { headers: sandboxSessionHeaders(sessionId) });
      if (!dl.ok) continue;
      const buf = new Uint8Array(await dl.arrayBuffer());
      binaryFiles[rel] = bytesToBase64(buf);
    }
  }

  await walk(dirPrefix, 0);
  if (!Object.keys(binaryFiles).length && dirPrefix) {
    // Fallback in case the Agent wrote directly at workspace root
    await walk("", 0);
  }
  return binaryFiles;
}

function Preview({ host, card }: PluginViewProps) {
  const [summary, setSummary] = useState<Overview>();
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const refresh = () => setRevision(current => current + 1);
    benchChanges.addEventListener(card.id, refresh);
    return () => benchChanges.removeEventListener(card.id, refresh);
  }, [card.id]);
  useEffect(() => {
    let active = true;
    setSummary(undefined);
    setError("");
    host.resourceAction("overview", {}).then(result => {
      if (active) setSummary(result as Overview);
    }).catch(reason => { if (active) setError(errorMessage(reason)); });
    return () => { active = false; };
  }, [host, card.id, card.revision, revision]);
  return <div className="mab-preview">
    <strong>MatAgentBench · in-process</strong>
    {error ? <span role="alert" title={error}>Benchmark unavailable</span> :
      !summary ? <span role="status">Loading benchmark…</span> : <dl>
        <div><dt>Questions</dt><dd>{summary.question_count}</dd></div>
        <div><dt>Graded runs</dt><dd>{summary.run_count}</dd></div>
        <div><dt>Top score</dt><dd>{summary.leaderboard[0] ? percent(summary.leaderboard[0].weighted_score) : "—"}</dd></div>
      </dl>}
  </div>;
}

function Breakdown({ report }: { report: Report }) {
  return <section className="mab-breakdown" aria-label="Grading result">
    <header>
      <strong>{percent(report.score)}</strong>
      <span className={report.passed ? "mab-pass" : "mab-fail"}>{report.passed ? "Passed" : "Failed"}</span>
      <span>{report.passed_count}/{report.total_count} checks passed</span>
    </header>
    <div className="mab-table-wrap"><table>
      <thead><tr><th>Check</th><th>Result</th><th>Weight</th><th>Reason</th></tr></thead>
      <tbody>{report.criteria.map(item => <tr key={item.criterion_id}>
        <td>{item.criterion_id}<small>{item.verify_method}</small></td>
        <td className={item.passed ? "mab-pass" : "mab-fail"}>
          {item.judge_error ? "Judge error" : item.passed ? "Pass" : "Fail"}
        </td>
        <td>{item.weight}</td><td>{item.reason}</td>
      </tr>)}</tbody>
    </table></div>
  </section>;
}

function ConnectedKnowledgeBase({ api, working, onImport }: {
  api?: DataSourceHost;
  working: boolean;
  onImport: (sourceId: string, sourceName: string, schema: DataSchema) => void;
}) {
  const [sources, setSources] = useState<{ id: string; name: string; schemas: DataSchema[] }[]>();
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState("");

  useEffect(() => api?.subscribe(() => setRevision(current => current + 1)), [api]);
  useEffect(() => {
    if (!api) return;
    let active = true;
    setSources(undefined);
    setError("");
    api.list().then(({ sources }) => Promise.all(
      sources.filter(source => source.type === "knowledge.base").map(async source => {
        const { schemas } = await api.schemas(source.id);
        return {
          ...source,
          schemas: schemas.filter(schema => schema.kind === "table" && schema.id.startsWith("dag_mab:")),
        };
      }),
    )).then(connected => {
      if (active) setSources(connected);
    }).catch(reason => {
      if (active) setError(errorMessage(reason));
    });
    return () => { active = false; };
  }, [api, revision]);

  const packs = sources?.flatMap(source => source.schemas.map(schema => ({ source, schema }))) ?? [];
  return <section className="mab-task-packs" aria-label="Connected Knowledge Base">
    <header>
      <h3>Connected Knowledge Base</h3>
      {api && <button type="button" className="mab-refresh" disabled={working || (!sources && !error)}
        onClick={() => setRevision(current => current + 1)}>Refresh</button>}
    </header>
    {!api || sources?.length === 0 ?
      <p className="mab-empty">Connect MatAgentBench → Knowledge Base on the canvas to import task packs.</p> :
      error ? <p className="mab-pack-error" role="alert">Could not load task packs. {error}</p> :
      !sources ? <p className="mab-empty" role="status">Loading task packs…</p> :
      !packs.length ? <p className="mab-empty">No completed DAG task packs available.</p> :
      <ul className="mab-pack-list">
        {packs.map(({ source, schema }) => <li key={JSON.stringify([source.id, schema.id])}>
          <div><strong>{schema.label}</strong><small>{source.name}</small></div>
          <button type="button" className="mab-primary" disabled={working}
            onClick={() => onImport(source.id, source.name, schema)}>One-Click Import</button>
        </li>)}
      </ul>}
  </section>;
}

function BenchWorkspace({ host, card }: PluginViewProps) {
  const [tab, setTab] = useState<(typeof tabs)[number]>("Questions");
  const [questions, setQuestions] = useState<Question[]>();
  const [selected, setSelected] = useState("");
  const [question, setQuestion] = useState<QuestionDetail>();
  const [workspaceModeOverride, setWorkspaceModeOverride] = useState<{ qid: string; mode: SandboxWorkspaceMode } | null>(null);
  const connectedAgents = useConnectedCards(card.id, {
    direction: "incoming",
    relationshipPrefix: "mat.agent_bench.",
    trait: "core.agent",
  });
  const [selectedAgentId, setSelectedAgentId] = useState("");
  const [agentScope, setAgentScope] = useState("");
  const [sandboxes, setSandboxes] = useState<SandboxCandidate[]>([]);
  const [selectedSandboxId, setSelectedSandboxId] = useState("");
  const [activeAgentModel, setActiveAgentModel] = useState("oaw:default");
  const [stagedDataPaths, setStagedDataPaths] = useState<string[]>([]);
  const [lastCleanQuestionId, setLastCleanQuestionId] = useState("");
  const [dispatchedAgentId, setDispatchedAgentId] = useState("");
  const [liveRun, setLiveRun] = useState<LiveAgentRun | null>(null);
  const [evaluationId, setEvaluationId] = useState("");
  const [agent, setAgent] = useState("");
  const [model, setModel] = useState("");
  const [answer, setAnswer] = useState("");
  const [attachments, setAttachments] = useState<File[]>([]);
  const [report, setReport] = useState<Report>();
  const [rankings, setRankings] = useState<Ranking[]>();
  const [runs, setRuns] = useState<Run[]>();
  const [offset, setOffset] = useState(0);
  const [runId, setRunId] = useState("");
  const [runReport, setRunReport] = useState<Run & Report>();
  const [revision, setRevision] = useState(0);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const persistedBatch = useRef<PersistedBatchState | null>(null);
  if (persistedBatch.current === null) {
    persistedBatch.current = loadPersistedBatchState(card.id);
  }
  const [batchSelectedIds, setBatchSelectedIds] = useState<string[]>(() => persistedBatch.current?.selectedIds ?? []);
  const [batchWorkspacePolicy, setBatchWorkspacePolicy] = useState<"isolated" | "smart_dag">(() => persistedBatch.current?.workspacePolicy ?? "isolated");
  const [batchAutoApprove, setBatchAutoApprove] = useState<boolean>(() => persistedBatch.current?.autoApprove ?? true);
  const [batchOnFailure, setBatchOnFailure] = useState<"continue" | "stop">(() => persistedBatch.current?.onFailure ?? "continue");
  const [batchRunning, setBatchRunning] = useState(false);
  const [batchItems, setBatchItems] = useState<BatchQueueItem[]>(() => persistedBatch.current?.items ?? []);
  const [trackedRunId, setTrackedRunId] = useState<string>(() => persistedBatch.current?.activeRunId ?? "");
  const [detachedBatchNotice, setDetachedBatchNotice] = useState("");
  const activeBatchMetaRef = useRef<{ questionId?: string; runId?: string; stage?: BatchItemState }>({
    questionId: persistedBatch.current?.activeQuestionId,
    runId: persistedBatch.current?.activeRunId,
    stage: persistedBatch.current?.activeStage,
  });
  const batchAbortRef = useRef(false);
  const busy = useRef(false);
  const appRef = useRef<HTMLDivElement>(null);
  const [isNarrow, setIsNarrow] = useState(true);
  const packInput = useRef<HTMLInputElement>(null);
  const attachmentInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const el = appRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const update = () => setIsNarrow(el.clientWidth <= 560);
    update();
    const obs = new ResizeObserver(update);
    obs.observe(el);
    return () => obs.disconnect();
  }, []);

  useEffect(() => {
    let active = true;
    host.resourceAction("list_questions", {}).then(result => {
      if (active) setQuestions(result.questions as Question[]);
    }).catch(reason => { if (active) setError(errorMessage(reason)); });
    return () => { active = false; };
  }, [host, revision]);

  useEffect(() => {
    let active = true;
    setQuestion(undefined);
    if (selected && tab === "Questions") {
      host.resourceAction("get_question", { question_id: selected }).then(result => {
        if (active) setQuestion(result as QuestionDetail);
      }).catch(reason => { if (active) setError(errorMessage(reason)); });
    }
    return () => { active = false; };
  }, [host, selected, tab]);

  useEffect(() => {
    let active = true;
    if (tab === "Runs & Leaderboard") {
      Promise.all([
        host.resourceAction("leaderboard", {}),
        host.resourceAction("list_runs", { limit: pageSize, offset }),
      ]).then(([ranking, history]) => {
        if (!active) return;
        const page = history.runs as Run[];
        if (offset && !page.length) {
          setOffset(offset - pageSize);
          return;
        }
        setRankings(ranking.leaderboard as Ranking[]);
        setRuns(page);
      }).catch(reason => { if (active) setError(errorMessage(reason)); });
    }
    return () => { active = false; };
  }, [host, offset, revision, tab]);

  useEffect(() => {
    let active = true;
    setRunReport(undefined);
    if (runId && tab === "Runs & Leaderboard") {
      host.resourceAction("get_run", { run_id: runId }).then(result => {
        if (active) setRunReport(result as Run & Report);
      }).catch(reason => { if (active) setError(errorMessage(reason)); });
    }
    return () => { active = false; };
  }, [host, runId, tab]);

  async function change(operation: () => Promise<void>) {
    if (busy.current) return;
    busy.current = true;
    setWorking(true);
    setError("");
    setStatus("");
    try {
      await operation();
      setRevision(current => current + 1);
      benchChanges.dispatchEvent(new Event(card.id));
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      busy.current = false;
      setWorking(false);
    }
  }

  async function importPack(filename: string, contentBase64: string) {
    const result = await host.resourceAction("import_task_pack", { filename, content_base64: contentBase64 });
    const ids = result.imported_question_ids as string[];
    setSelected(ids[0] ?? "");
    return ids.length;
  }

  function importConnectedPack(sourceId: string, sourceName: string, schema: DataSchema) {
    const api = host.dataSources;
    if (!api) return;
    void change(async () => {
      const dataset = await api.read(sourceId, { schema_id: schema.id, limit: 1 });
      const row = dataset.rows?.[0];
      const filename = row?.[dataset.columns?.indexOf("filename") ?? -1];
      const content = row?.[dataset.columns?.indexOf("content_base64") ?? -1];
      if (dataset.kind !== "table" || typeof filename !== "string" || !filename
          || typeof content !== "string" || !content) {
        throw new Error("The Knowledge Base returned an invalid task pack.");
      }
      const count = await importPack(filename, content);
      setStatus(`Imported ${count} ${count === 1 ? "task" : "tasks"} from ${sourceName} · ${schema.label}.`);
    });
  }

  const activeAgent = connectedAgents.find(item => item.id === selectedAgentId) ?? connectedAgents[0];
  const activeSandbox = sandboxes.find(item => item.id === selectedSandboxId) ?? sandboxes[0];
  const effectiveQuestionId = agentScope && agentScope !== "__ALL__"
    ? agentScope
    : (questions?.[0]?.id ?? "");

  useEffect(() => {
    if (!agentScope && questions?.length) setAgentScope(questions[0].id);
  }, [agentScope, questions]);

  useEffect(() => {
    let active = true;
    if (tab !== "Evaluate" || !activeAgent) return;
    fetchAgentSandboxInfo(activeAgent.id).then(info => {
      if (!active) return;
      setSandboxes(info.sandboxes);
      setActiveAgentModel(info.modelName);
      if (info.sandboxes.length && !info.sandboxes.some(s => s.id === selectedSandboxId)) {
        setSelectedSandboxId(info.sandboxes[0].id);
      }
    }).catch(() => undefined);
    return () => { active = false; };
  }, [tab, activeAgent?.id, revision]);

  useEffect(() => {
    savePersistedBatchState(card.id, {
      selectedIds: batchSelectedIds,
      items: batchItems,
      workspacePolicy: batchWorkspacePolicy,
      autoApprove: batchAutoApprove,
      onFailure: batchOnFailure,
      activeQuestionId: activeBatchMetaRef.current.questionId,
      activeRunId: activeBatchMetaRef.current.runId,
      activeStage: activeBatchMetaRef.current.stage,
      wasRunning: batchRunning,
      updatedAt: Date.now(),
    });
  }, [card.id, batchSelectedIds, batchItems, batchWorkspacePolicy, batchAutoApprove, batchOnFailure, batchRunning]);

  useEffect(() => {
    const restored = persistedBatch.current;
    if (!restored?.wasRunning || !restored.activeRunId || batchRunning) return;
    const targetRunId = restored.activeRunId;
    const targetQid = restored.activeQuestionId;
    let active = true;
    let timer: number | undefined;
    const syncDetached = async () => {
      const live = await fetchAgentRunById(targetRunId).catch(() => null);
      if (!active) return;
      if (!live) {
        setDetachedBatchNotice(`Previous batch session was interrupted (run ${targetRunId.slice(0, 8)} not found).`);
        if (targetQid) {
          setBatchItems(prev => prev.map(it => (
            it.questionId === targetQid && ["staging", "running", "approving", "grading"].includes(it.state)
              ? { ...it, state: "stopped", detail: "Interrupted after reload (run not found)" }
              : it
          )));
        }
        return;
      }
      setLiveRun(live);
      if (!TERMINAL_RUN_STATUSES.has(live.status)) {
        setDetachedBatchNotice(
          `Reconnected to in-flight run ${live.run_id.slice(0, 8)} (${targetQid || "batch task"}): ${live.activity_label}. Queue auto-advance paused after reload.`,
        );
        if (targetQid) {
          setBatchItems(prev => prev.map(it => (
            it.questionId === targetQid
              ? { ...it, state: "running", runId: live.run_id, detail: `${live.tool_count} tools · ${live.activity_label}` }
              : it
          )));
        }
        timer = window.setTimeout(() => { void syncDetached(); }, 2500);
      } else {
        setDetachedBatchNotice(
          `Detached run ${live.run_id.slice(0, 8)} (${targetQid || "batch task"}) finished with status=${live.status}. You can click "Grade from Sandbox" or re-run the queue.`,
        );
        if (targetQid) {
          setBatchItems(prev => prev.map(it => (
            it.questionId === targetQid && ["staging", "running", "approving", "grading"].includes(it.state)
              ? {
                ...it,
                state: live.status === "succeeded" ? "stopped" : "error",
                runId: live.run_id,
                detail: live.status === "succeeded"
                  ? "Finished after reload — click Grade from Sandbox"
                  : (live.error || `Ended with status=${live.status}`),
              }
              : it
          )));
        }
        activeBatchMetaRef.current = {};
      }
    };
    void syncDetached();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [card.id]);

  useEffect(() => {
    if (tab !== "Evaluate" || !activeAgent) {
      setLiveRun(null);
      return;
    }
    let active = true;
    let timer: number | undefined;
    const poll = () => {
      const fetcher = trackedRunId
        ? fetchAgentRunById(trackedRunId).then(r => r ?? fetchLatestAgentRun(activeAgent.id))
        : fetchLatestAgentRun(activeAgent.id);
      fetcher.then(run => {
        if (!active) return;
        setLiveRun(run);
        if (run && !TERMINAL_RUN_STATUSES.has(run.status)) {
          timer = window.setTimeout(poll, 2500);
        }
      }).catch(() => undefined);
    };
    poll();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [tab, activeAgent?.id, trackedRunId, revision]);

  function approveAgentPlan() {
    if (!activeAgent) return;
    void change(async () => {
      const workspace = activeSandbox ? await ensureSandboxReady(activeSandbox.id).catch(() => null) : null;
      await waitUntilAgentIdle(activeAgent.id, 15_000);
      const startedRunId = await dispatchAgentRun(
        activeAgent.id,
        "Approved. Proceed to execute all planned steps in the Sandbox now and generate the required output files.",
        false,
        workspace?.sessionId,
      );
      setTrackedRunId(startedRunId);
      setDispatchedAgentId(activeAgent.id);
      const started = await fetchAgentRunById(startedRunId);
      if (started) setLiveRun(started);
      setStatus(`Sent plan approval to ${activeAgent.name} (run ${startedRunId.slice(0, 8)}).`);
    });
  }

  function copyQuestionPrompt(questionId: string, mode: "clean" | "tool" = "clean") {
    void change(async () => {
      const result = await host.resourceAction("export_prompt", { question_id: questionId, mode }) as {
        question_id: string; filename: string; prompt_markdown: string;
      };
      await copyText(result.prompt_markdown);
      setStatus(`Copied ${mode === "clean" ? "clean task" : "tool-assisted"} prompt for ${result.question_id}.`);
    });
  }

  function exportQuestionPrompt(questionId: string, mode: "clean" | "tool" = "clean") {
    void change(async () => {
      const result = await host.resourceAction("export_prompt", { question_id: questionId, mode }) as {
        question_id: string; filename: string; prompt_markdown: string;
      };
      downloadText(result.filename, result.prompt_markdown);
      setStatus(`Exported ${result.filename}.`);
    });
  }

  const recommendedWorkspace = recommendWorkspaceMode(lastCleanQuestionId, effectiveQuestionId);
  const workspaceMode: SandboxWorkspaceMode =
    workspaceModeOverride?.qid === effectiveQuestionId
      ? workspaceModeOverride.mode
      : recommendedWorkspace.mode;

  async function prepareQuestionInSandbox(
    qid: string,
    modeUsed: SandboxWorkspaceMode,
  ): Promise<{ stagedData: string[]; stagedStarter: string[]; cleared: number; sessionId?: string }> {
    let stagedData: string[] = [];
    let stagedStarter: string[] = [];
    let cleared = 0;
    let sessionId: string | undefined;
    if (activeSandbox) {
      const workspace = await ensureSandboxReady(activeSandbox.id);
      sessionId = workspace.sessionId;
      if (modeUsed === "isolated") {
        cleared = await clearSandboxWorkspace(activeSandbox.id, workspace);
      }
      const dataPack = await host.resourceAction("export_data_files", { question_id: qid }) as {
        question_id: string; files: ExportedDataFile[];
      };
      if (dataPack.files.length) {
        const staged = await stageDataFilesIntoSandbox(activeSandbox.id, workspace, dataPack.files, modeUsed);
        stagedData = staged.stagedData;
        stagedStarter = staged.stagedStarter;
      }
    }
    setStagedDataPaths(stagedData);
    setLastCleanQuestionId(qid);
    return { stagedData, stagedStarter, cleared, sessionId };
  }

  async function gradeQuestionFromSandbox(qid: string, knownStagedData?: string[]): Promise<Report> {
    if (!activeAgent || !activeSandbox) {
      throw new Error("An active Agent and Sandbox are required to collect and grade outputs.");
    }
    const workspace = await ensureSandboxReady(activeSandbox.id);
    const skipInputs = new Set(knownStagedData ?? stagedDataPaths);
    if (!skipInputs.size) {
      const exportedData = await host.resourceAction("export_data_files", {
        question_id: qid,
      }).catch(() => null) as { files?: ExportedDataFile[] } | null;
      for (const f of exportedData?.files ?? []) {
        if (f.kind !== "starter" && f.path) skipInputs.add(f.path);
      }
    }
    const collected = await collectSubmissionFromSandbox(
      activeSandbox.id,
      workspace,
      skipInputs,
    );
    const count = Object.keys(collected).length;
    if (!count) {
      throw new Error(`No generated files found in ${activeSandbox.name} (excluding pre-staged input files). Wait for ${activeAgent.name} to finish writing outputs first.`);
    }
    const result = await host.resourceAction("submit_and_grade", {
      question_id: qid,
      agent_name: activeAgent.name,
      model_name: activeAgentModel || "oaw:default",
      answer: `Collected ${count} workspace file(s) from ${activeSandbox.name} after blind evaluation of ${activeAgent.name}.`,
      binary_files: collected,
    });
    return result as Report;
  }

  function startCleanSandboxEvaluation() {
    if (!activeAgent || !effectiveQuestionId) return;
    void change(async () => {
      setReport(undefined);
      const modeUsed = workspaceMode;
      const { stagedData, stagedStarter, cleared, sessionId } = await prepareQuestionInSandbox(effectiveQuestionId, modeUsed);
      const exported = await host.resourceAction("export_prompt", {
        question_id: effectiveQuestionId,
        mode: "clean",
      }) as { prompt_markdown: string };
      await waitUntilAgentIdle(activeAgent.id, 15_000);
      const startedRunId = await dispatchAgentRun(activeAgent.id, exported.prompt_markdown, false, sessionId);
      setTrackedRunId(startedRunId);
      setDispatchedAgentId(activeAgent.id);
      const started = await fetchAgentRunById(startedRunId);
      if (started) setLiveRun(started);
      const modePrefix = modeUsed === "continue_dag"
        ? "Continue DAG (kept upstream Sandbox files): "
        : cleared > 0
          ? `Isolated (cleared ${cleared} old item(s)): `
          : "Isolated: ";
      const starterNote = stagedStarter.length ? ` + ${stagedStarter.length} starter file(s)` : "";
      setStatus(
        activeSandbox
          ? `${modePrefix}Staged ${stagedData.length} input file(s)${starterNote} into ${activeSandbox.name} and dispatched pure task prompt to ${activeAgent.name} (run ${startedRunId.slice(0, 8)}). Once finished, click "Grade from Sandbox".`
          : `Dispatched pure task prompt to ${activeAgent.name} (run ${startedRunId.slice(0, 8)}; no Sandbox attached to stage data files).`,
      );
    });
  }

  function collectAndGradeFromSandbox() {
    const qid = lastCleanQuestionId || effectiveQuestionId;
    if (!activeAgent || !activeSandbox || !qid) return;
    void change(async () => {
      setReport(undefined);
      const graded = await gradeQuestionFromSandbox(qid);
      setReport(graded);
      setOffset(0);
      setStatus(`Graded ${qid} from ${activeSandbox.name}: ${percent(graded.score)} (${graded.passed_count}/${graded.total_count} checks passed).`);
    });
  }

  async function waitUntilAgentIdle(agentId: string, timeoutMs = 15_000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const resp = await fetch(`/api/agents/${encodeURIComponent(agentId)}`).catch(() => null);
      if (resp?.ok) {
        const info = await resp.json().catch(() => null) as { status?: string; active_run_id?: string | null } | null;
        if (info && info.status !== "running" && !info.active_run_id) return;
      }
      await sleepMs(600);
    }
  }

  async function cancelAgentRunAndWait(agentId: string, runId: string): Promise<void> {
    if (runId) {
      await fetch(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" }).catch(() => undefined);
    }
    await waitUntilAgentIdle(agentId, 15_000);
  }

  async function waitForRunCompletion(
    agentId: string,
    targetRunId: string,
    onProgress?: (live: LiveAgentRun) => void,
    timeoutMs = 30 * 60 * 1000,
  ): Promise<LiveAgentRun> {
    if (!targetRunId) {
      throw new Error("Missing run_id for Agent execution; refusing to wait blindly.");
    }
    const deadline = Date.now() + timeoutMs;
    let missingPolls = 0;
    while (Date.now() < deadline) {
      if (batchAbortRef.current) {
        await cancelAgentRunAndWait(agentId, targetRunId);
        throw new Error("Batch queue stopped by user.");
      }
      const live = await fetchAgentRunById(targetRunId).catch(() => null);
      if (!live) {
        missingPolls += 1;
        if (missingPolls >= 5) {
          throw new Error(`Run ${targetRunId.slice(0, 8)} could not be queried after ${missingPolls} attempts.`);
        }
      } else {
        missingPolls = 0;
        setLiveRun(live);
        onProgress?.(live);
        if (TERMINAL_RUN_STATUSES.has(live.status)) {
          return live;
        }
      }
      await sleepMs(2000);
    }
    await cancelAgentRunAndWait(agentId, targetRunId);
    throw new Error(`Timed out waiting for ${activeAgent?.name ?? "Agent"} run ${targetRunId.slice(0, 8)} to complete (cancelled).`);
  }

  function updateBatchItem(qid: string, patch: Partial<BatchQueueItem>) {
    setBatchItems(prev => prev.map(item => (item.questionId === qid ? { ...item, ...patch } : item)));
  }

  function toggleBatchSelection(qid: string) {
    setBatchSelectedIds(prev => (prev.includes(qid) ? prev.filter(id => id !== qid) : [...prev, qid]));
  }

  function selectBatchPreset(preset: "all" | "aimd" | "alignn" | "unpassed" | "clear") {
    if (!questions?.length || preset === "clear") {
      setBatchSelectedIds([]);
      return;
    }
    if (preset === "all") {
      setBatchSelectedIds(questions.map(q => q.id));
      return;
    }
    if (preset === "aimd") {
      setBatchSelectedIds(questions.filter(q => q.id.includes("aimd-variance-2018")).map(q => q.id));
      return;
    }
    if (preset === "alignn") {
      setBatchSelectedIds(questions.filter(q => q.id.includes("alignn-2021-property-prediction")).map(q => q.id));
      return;
    }
    if (preset === "unpassed") {
      void (async () => {
        const latestByQ = new Map<string, Run>();
        const res = await host.resourceAction("list_runs", { limit: 500, offset: 0 }).catch(() => null) as { runs?: Run[] } | null;
        for (const r of res?.runs ?? []) {
          if (!latestByQ.has(r.question_id)) latestByQ.set(r.question_id, r);
        }
        setBatchSelectedIds(
          questions.filter(q => !latestByQ.get(q.id)?.passed).map(q => q.id),
        );
      })();
    }
  }

  function stopBatchQueue() {
    batchAbortRef.current = true;
    setStatus("Stopping batch queue after current check…");
  }

  function startBatchQueue() {
    if (!activeAgent || !activeSandbox || !batchSelectedIds.length) return;
    const byId = new Map((questions ?? []).map(q => [q.id, q]));
    const queue = batchSelectedIds
      .map(id => byId.get(id))
      .filter((q): q is Question => Boolean(q));
    if (!queue.length) return;

    batchAbortRef.current = false;
    setDetachedBatchNotice("");
    setBatchRunning(true);
    setBatchItems(queue.map(q => ({ questionId: q.id, title: q.title, state: "pending" })));

    void change(async () => {
      let prevQid = "";
      let completed = 0;
      let passed = 0;
      try {
        for (let idx = 0; idx < queue.length; idx++) {
          const item = queue[idx];
          const qid = item.id;
          if (batchAbortRef.current) {
            updateBatchItem(qid, { state: "stopped", detail: "Cancelled before start" });
            continue;
          }
          const t0 = Date.now();
          try {
            activeBatchMetaRef.current = { questionId: qid, stage: "staging" };
            updateBatchItem(qid, { state: "staging", detail: "Preparing Sandbox..." });
            const modeUsed: SandboxWorkspaceMode = batchWorkspacePolicy === "smart_dag"
              ? recommendWorkspaceMode(prevQid, qid).mode
              : "isolated";
            const { stagedData, sessionId } = await prepareQuestionInSandbox(qid, modeUsed);

            const exported = await host.resourceAction("export_prompt", {
              question_id: qid,
              mode: "clean",
            }) as { prompt_markdown: string };

            // Snapshot historical plan node IDs BEFORE starting this task so old retained plan
            // snapshots from previous runs never trigger bogus auto-approvals.
            const preRun = await fetchLatestAgentRun(activeAgent.id).catch(() => null);
            const seenPlanIds = new Set((preRun?.plan_nodes ?? []).map(n => n.id));

            updateBatchItem(qid, { state: "running", detail: `Starting ${activeAgent.name} (${idx + 1}/${queue.length})...` });
            setStatus(`Batch [${idx + 1}/${queue.length}]: Running ${qid}...`);
            await waitUntilAgentIdle(activeAgent.id, 15_000);
            const startedRunId = await dispatchAgentRun(activeAgent.id, exported.prompt_markdown, false, sessionId);
            setTrackedRunId(startedRunId);
            setDispatchedAgentId(activeAgent.id);
            activeBatchMetaRef.current = { questionId: qid, runId: startedRunId, stage: "running" };
            updateBatchItem(qid, {
              state: "running",
              runId: startedRunId,
              detail: `Run ${startedRunId.slice(0, 8)} started…`,
            });

            let run = await waitForRunCompletion(activeAgent.id, startedRunId, live => {
              const elapsed = formatElapsedMs(Date.now() - t0);
              updateBatchItem(qid, {
                state: "running",
                runId: live.run_id,
                durationMs: Date.now() - t0,
                detail: `${elapsed} · ${live.tool_count} tools · ${live.activity_label}`,
              });
            });

            // Auto-approve ONLY when this run genuinely introduced NEW unrealized pending plan
            // nodes (normal planning mode). Historical plan nodes already in seenPlanIds are ignored.
            let approvalHops = 0;
            while (batchAutoApprove && run.status === "succeeded" && run.execution_phase !== "waiting" && approvalHops < 2) {
              const newPendingPlans = run.plan_nodes.filter(
                s => !seenPlanIds.has(s.id) && !s.realized_by && (!s.status || s.status === "pending"),
              );
              if (!newPendingPlans.length) break;
              for (const node of newPendingPlans) seenPlanIds.add(node.id);
              approvalHops += 1;
              activeBatchMetaRef.current = { questionId: qid, runId: run.run_id, stage: "approving" };
              updateBatchItem(qid, {
                state: "approving",
                runId: run.run_id,
                detail: `Auto-approving new plan (${newPendingPlans.length} steps)…`,
              });
              await waitUntilAgentIdle(activeAgent.id, 15_000);
              const approvalRunId = await dispatchAgentRun(
                activeAgent.id,
                "Approved. Proceed to execute all planned steps in the Sandbox now and generate the required output files.",
                false,
                sessionId,
              );
              setTrackedRunId(approvalRunId);
              activeBatchMetaRef.current = { questionId: qid, runId: approvalRunId, stage: "running" };
              run = await waitForRunCompletion(activeAgent.id, approvalRunId, live => {
                const elapsed = formatElapsedMs(Date.now() - t0);
                updateBatchItem(qid, {
                  state: "running",
                  runId: live.run_id,
                  durationMs: Date.now() - t0,
                  detail: `${elapsed} · ${live.tool_count} tools · ${live.activity_label}`,
                });
              });
            }

            if (run.status !== "succeeded") {
              throw new Error(run.error || `Agent finished with status=${run.status}`);
            }
            if (run.execution_phase === "waiting") {
              throw new Error(`Agent run ${run.run_id.slice(0, 8)} paused waiting for an external background job.`);
            }

            activeBatchMetaRef.current = { questionId: qid, runId: run.run_id, stage: "grading" };
            updateBatchItem(qid, { state: "grading", runId: run.run_id, detail: "Collecting & grading..." });
            const graded = await gradeQuestionFromSandbox(qid, stagedData);
            setReport(graded);
            setOffset(0);
            completed += 1;
            if (graded.passed) passed += 1;
            prevQid = qid;
            updateBatchItem(qid, {
              state: graded.passed ? "passed" : "failed",
              score: graded.score,
              passedCount: graded.passed_count,
              totalCount: graded.total_count,
              runId: run.run_id,
              durationMs: Date.now() - t0,
              detail: `${graded.passed_count}/${graded.total_count} checks passed`,
            });
            setRevision(r => r + 1);
            benchChanges.dispatchEvent(new Event(card.id));
          } catch (itemErr) {
            const msg = errorMessage(itemErr);
            const aborted = batchAbortRef.current && msg.includes("stopped by user");
            updateBatchItem(qid, {
              state: aborted ? "stopped" : "error",
              durationMs: Date.now() - t0,
              detail: msg,
            });
            if (aborted || batchOnFailure === "stop") {
              for (let rem = idx + 1; rem < queue.length; rem++) {
                updateBatchItem(queue[rem].id, { state: "stopped", detail: aborted ? "Cancelled" : "Stopped on previous error" });
              }
              break;
            }
          }
        }
        setStatus(`Batch finished: ${completed}/${queue.length} graded, ${passed} passed.`);
      } finally {
        activeBatchMetaRef.current = {};
        setBatchRunning(false);
      }
    });
  }

  function startConnectedAgentEvaluation() {
    if (!activeAgent || typeof host.runAgent !== "function") return;
    const ids = agentScope === "__ALL__"
      ? (questions ?? []).map(item => item.id)
      : [effectiveQuestionId].filter(Boolean);
    if (!ids.length) return;
    void change(async () => {
      const prompt = buildAgentEvalPrompt(card.name, card.id, activeAgent.name, ids);
      await host.runAgent!(activeAgent.id, prompt, true);
      setDispatchedAgentId(activeAgent.id);
      setStatus(`Dispatched ${ids.length} tool-assisted ${ids.length === 1 ? "task" : "tasks"} to ${activeAgent.name}.`);
    });
  }

  function evaluate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void change(async () => {
      setReport(undefined);
      const binaryFiles: Record<string, string> = Object.create(null);
      for (const file of attachments) {
        const path = file.webkitRelativePath || file.name;
        if (path in binaryFiles) throw new Error("Duplicate attachment " + path);
        binaryFiles[path] = await base64(file);
      }
      const result = await host.resourceAction("submit_and_grade", {
        question_id: evaluationId, agent_name: agent.trim(), model_name: model.trim(), answer,
        binary_files: binaryFiles,
      });
      setReport(result as Report);
      setOffset(0);
    });
  }

  const evaluationQuestion = questions?.find(item => item.id === evaluationId);
  return <div ref={appRef} className="mab-app nodrag nowheel" aria-label={card.name}>
    <nav className="mab-tabs" aria-label="Benchmark views">
      {tabs.map(item => <button type="button" key={item} aria-pressed={tab === item} onClick={() => {
        setError(""); setStatus(""); setTab(item);
      }}>{item}</button>)}
    </nav>
    {error && <p className="mab-error" role="alert">{error}</p>}
    {status && <p className="mab-status" role="status">{status}</p>}
    {tab === "Questions" && <section className="mab-page" aria-label="Questions">
      <div className="mab-toolbar">
        <button type="button" className="mab-primary" disabled={working} onClick={() => packInput.current?.click()}>
          Import Task Pack (.zip)
        </button>
        <span>Import trusted packs only. Pytest checks execute pack code.</span>
        <input ref={packInput} type="file" accept=".zip,application/zip" hidden onChange={event => {
          const file = event.target.files?.[0];
          event.target.value = "";
          if (!file) return;
          void change(async () => {
            const count = await importPack(file.name, await base64(file));
            setStatus(`Imported ${count} ${count === 1 ? "question" : "questions"}.`);
          });
        }} />
      </div>
      <ConnectedKnowledgeBase api={host.dataSources} working={working} onImport={importConnectedPack} />
      {!questions ? <p role="status">Loading questions…</p> : !questions.length ?
        <p className="mab-empty">Import a task pack to host your first question.</p> :
        (() => {
          const renderDetail = (q: QuestionDetail, inline: boolean) => (
            <article className={`mab-question ${inline ? "mab-inline-detail" : "mab-question-sticky"}`}>
              <header><div><h3>{q.title}</h3><small>{q.id}</small></div>
                <div className="mab-actions">
                  <button type="button" disabled={working} onClick={() => copyQuestionPrompt(q.id, "clean")}>Copy Prompt</button>
                  <button type="button" disabled={working} onClick={() => exportQuestionPrompt(q.id, "clean")}>Export (.md)</button>
                  <button type="button" disabled={working} className="mab-danger" onClick={() => {
                    if (!window.confirm(`Delete the question “${q.title}”?`)) return;
                    void change(async () => {
                      await host.resourceAction("delete_question", { question_id: q.id });
                      setSelected("");
                      if (evaluationId === q.id) setEvaluationId("");
                    });
                  }}>Delete</button>
                </div></header>
              <p className="mab-prompt">{q.prompt}</p>
              {!!q.data_files?.length && <><h4>Input data files</h4><ul>
                {q.data_files.map((item, index) => <li key={index}><code>{item.path}</code>{item.description ? ` — ${item.description}` : ""}</li>)}
              </ul></>}
              {!!q.constraints.length && <><h4>Constraints</h4><ul>
                {q.constraints.map((item, index) => <li key={index}>{item}</li>)}
              </ul></>}
              {!!q.expected_artifacts.length && <><h4>Expected artifacts</h4><ul>
                {q.expected_artifacts.map((item, index) => <li key={index}>{item}</li>)}
              </ul></>}
              <h4>Check types</h4><ul className="mab-checks">
                {q.check_types.map(item => <li key={item}>{item}</li>)}
              </ul>
            </article>
          );

          if (isNarrow) {
            return <ul className="mab-list">{questions.map(item => <li key={item.id}>
              <button type="button" aria-pressed={selected === item.id} onClick={() => setSelected(prev => prev === item.id ? "" : item.id)}>
                <strong>{item.title}</strong><small>{item.category} · {item.difficulty} · {item.check_count} checks</small>
              </button>
              {selected === item.id && (
                question?.id === item.id
                  ? renderDetail(question, true)
                  : <p className="mab-empty mab-inline-detail">Loading question…</p>
              )}
            </li>)}</ul>;
          }

          return <div className="mab-questions">
            <ul className="mab-list">{questions.map(item => <li key={item.id}>
              <button type="button" aria-pressed={selected === item.id} onClick={() => setSelected(item.id)}>
                <strong>{item.title}</strong><small>{item.category} · {item.difficulty} · {item.check_count} checks</small>
              </button>
            </li>)}</ul>
            {question?.id === selected
              ? renderDetail(question, false)
              : <p className="mab-empty">{selected ? "Loading question…" : "Select a question to read its prompt."}</p>}
          </div>;
        })()}
    </section>}
    {tab === "Evaluate" && <section className="mab-page" aria-label="Evaluate">
      <section className="mab-task-packs" aria-label="Automated Sandbox Evaluation">
        <header>
          <h3>Automated Sandbox Evaluation</h3>
          {activeAgent && host.openWorkspace && <button type="button" className="mab-refresh"
            onClick={() => host.openWorkspace!(activeAgent.id)}>Open {activeAgent.name}</button>}
        </header>
        {!connectedAgents.length ? (
          <p className="mab-empty">Connect an Agent card → MatAgentBench (use “Blind Benchmark” for zero mab_* tools) to start automated evaluation.</p>
        ) : (
          <div className="mab-form">
            <div className="mab-form-row">
              <label>Connected Agent<select value={activeAgent?.id ?? ""} disabled={working}
                onChange={event => setSelectedAgentId(event.target.value)}>
                {connectedAgents.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select></label>
              <label>Target Sandbox<select value={activeSandbox?.id ?? ""} disabled={working || !sandboxes.length}
                onChange={event => setSelectedSandboxId(event.target.value)}>
                {!sandboxes.length ? <option value="">No Sandbox on canvas</option> : sandboxes.map(item => (
                  <option key={item.id} value={item.id}>
                    {item.name}{item.connectedToAgent ? " (connected)" : ""}
                  </option>
                ))}
              </select></label>
            </div>
            <label>Question<select value={effectiveQuestionId} disabled={working}
              onChange={event => setAgentScope(event.target.value)}>
              {!questions?.length && <option value="">No hosted questions</option>}
              {questions?.map(item => <option key={item.id} value={item.id}>{item.title} · {item.id}</option>)}
            </select></label>
            {activeSandbox && (
              <label>Sandbox Workspace Mode
                <select value={workspaceMode} disabled={working}
                  onChange={event => setWorkspaceModeOverride({
                    qid: effectiveQuestionId,
                    mode: event.target.value as SandboxWorkspaceMode,
                  })}>
                  <option value="isolated">Clean Sandbox (Isolated — clear old files, stage data &amp; starter)</option>
                  <option value="continue_dag">Keep Sandbox (Continue DAG — preserve upstream outputs)</option>
                </select>
                <small>{recommendedWorkspace.reason}</small>
              </label>
            )}
            <div className="mab-actions">
              <button type="button" className="mab-primary"
                disabled={working || !activeAgent || !effectiveQuestionId}
                onClick={startCleanSandboxEvaluation}>
                {working ? "Working…" : "Start Evaluation"}
              </button>
              <button type="button"
                disabled={working || !activeAgent || !activeSandbox || (!lastCleanQuestionId && !effectiveQuestionId)}
                onClick={collectAndGradeFromSandbox}>
                Grade from Sandbox
              </button>
            </div>
            {liveRun && (
              <div className="mab-breakdown" aria-label="Latest Agent Run">
                <header>
                  <strong>Latest Run: {liveRun.run_id.slice(0, 8)}</strong>
                  <span className={liveRun.status === "failed" ? "mab-fail" : liveRun.status === "succeeded" ? "mab-pass" : ""}>
                    {liveRun.status}{liveRun.execution_phase === "waiting" ? " (waiting)" : ""}
                  </span>
                  <span>{liveRun.tool_count} tool calls</span>
                  {liveRun.created_at && (
                    <small>
                      {formatElapsedMs(
                        (liveRun.finished_at ? Date.parse(liveRun.finished_at) : Date.now()) - Date.parse(liveRun.created_at),
                      )}
                    </small>
                  )}
                  <button type="button" className="mab-refresh" onClick={() => setRevision(r => r + 1)}>Refresh</button>
                </header>
                <p className="mab-status" role="status">
                  <strong>Activity:</strong> {liveRun.activity_label}
                  {liveRun.updated_at ? ` · updated ${new Date(liveRun.updated_at).toLocaleTimeString()}` : ""}
                </p>
                {liveRun.error && <p className="mab-error" role="alert">{liveRun.error}</p>}
                {!!liveRun.plan_nodes.length && (
                  <details>
                    <summary>Plan snapshot ({liveRun.plan_nodes.length} steps · historical/declared)</summary>
                    <ul className="mab-checks">
                      {liveRun.plan_nodes.map(step => (
                        <li key={step.id}>
                          <strong>[{step.status ?? "pending"}] {step.label || step.id}</strong>
                          {step.detail ? <div><small>{step.detail}</small></div> : null}
                        </li>
                      ))}
                    </ul>
                    {liveRun.status === "succeeded" && (
                      <div className="mab-actions">
                        <button type="button" className="mab-refresh" disabled={working} onClick={approveAgentPlan}>
                          Send Manual Approval
                        </button>
                      </div>
                    )}
                  </details>
                )}
              </div>
            )}
            <div className="mab-batch" aria-label="Sequential Batch Queue">
              <header>
                <strong>Sequential Batch Queue ({batchSelectedIds.length} selected)</strong>
                <div className="mab-actions">
                  <button type="button" className="mab-refresh" disabled={working || !questions?.length} onClick={() => selectBatchPreset("all")}>All</button>
                  <button type="button" className="mab-refresh" disabled={working || !questions?.length} onClick={() => selectBatchPreset("aimd")}>AIMD</button>
                  <button type="button" className="mab-refresh" disabled={working || !questions?.length} onClick={() => selectBatchPreset("alignn")}>ALIGNN</button>
                  <button type="button" className="mab-refresh" disabled={working || !questions?.length} onClick={() => selectBatchPreset("unpassed")}>Untested/Failed</button>
                  <button type="button" className="mab-refresh" disabled={working || !batchSelectedIds.length} onClick={() => selectBatchPreset("clear")}>Clear</button>
                </div>
              </header>
              {detachedBatchNotice && <p className="mab-status" role="status">{detachedBatchNotice}</p>}
              <div className="mab-batch-list">
                {!questions?.length && <small>No hosted questions</small>}
                {questions?.map(q => (
                  <label key={q.id} className="mab-batch-item">
                    <input
                      type="checkbox"
                      checked={batchSelectedIds.includes(q.id)}
                      disabled={working}
                      onChange={() => toggleBatchSelection(q.id)}
                    />
                    <span>{q.id} <small>— {q.title}</small></span>
                  </label>
                ))}
              </div>
              <div className="mab-batch-options">
                <label>
                  Sandbox:
                  <select value={batchWorkspacePolicy} disabled={working} onChange={e => setBatchWorkspacePolicy(e.target.value as "isolated" | "smart_dag")}>
                    <option value="isolated">Clean Isolated per Task</option>
                    <option value="smart_dag">Smart DAG (C1→C2→C4)</option>
                  </select>
                </label>
                <label>
                  On Failure:
                  <select value={batchOnFailure} disabled={working} onChange={e => setBatchOnFailure(e.target.value as "continue" | "stop")}>
                    <option value="continue">Continue Next</option>
                    <option value="stop">Stop Queue</option>
                  </select>
                </label>
                <label>
                  <input type="checkbox" checked={batchAutoApprove} disabled={working} onChange={e => setBatchAutoApprove(e.target.checked)} />
                  Auto-approve new execution plans
                </label>
              </div>
              <div className="mab-actions">
                <button
                  type="button"
                  className="mab-primary"
                  disabled={working || !activeAgent || !activeSandbox || !batchSelectedIds.length}
                  onClick={startBatchQueue}
                >
                  {batchRunning ? "Running Batch…" : `Run ${batchSelectedIds.length} Task(s) Sequentially`}
                </button>
                {batchRunning && (
                  <button type="button" className="mab-danger" onClick={stopBatchQueue}>
                    Stop Queue
                  </button>
                )}
              </div>
              {!!batchItems.length && (
                <>
                  <div className="mab-batch-summary">
                    <span>Done: {batchItems.filter(i => i.state === "passed" || i.state === "failed" || i.state === "error").length}/{batchItems.length}</span>
                    <span className="mab-pass">Passed: {batchItems.filter(i => i.state === "passed").length}</span>
                    {batchItems.some(i => i.score !== undefined) && (
                      <span>
                        Avg Score: {percent(
                          batchItems.filter(i => i.score !== undefined).reduce((s, i) => s + (i.score ?? 0), 0)
                          / batchItems.filter(i => i.score !== undefined).length,
                        )}
                      </span>
                    )}
                  </div>
                  <div className="mab-table-wrap">
                    <table>
                      <thead><tr><th>Question</th><th>State</th><th>Score</th><th>Detail</th></tr></thead>
                      <tbody>
                        {batchItems.map(item => (
                          <tr key={item.questionId}>
                            <td>{item.questionId}</td>
                            <td className={item.state === "passed" ? "mab-pass" : (item.state === "failed" || item.state === "error") ? "mab-fail" : ""}>
                              {item.state}
                            </td>
                            <td>
                              {item.score !== undefined
                                ? `${percent(item.score)} (${item.passedCount}/${item.totalCount})`
                                : item.durationMs ? `${Math.round(item.durationMs / 1000)}s` : "—"}
                            </td>
                            <td><small>{item.detail ?? ""}</small></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </div>
          </div>
        )}
      </section>
      {report && <Breakdown report={report} />}
      <details className="mab-advanced">
        <summary>Advanced &amp; Manual Grading</summary>
        <div className="mab-advanced-body">
          {!!connectedAgents.length && (
            <div className="mab-actions">
              <button type="button"
                disabled={working || !activeAgent || !questions?.length || typeof host.runAgent !== "function"}
                onClick={startConnectedAgentEvaluation}>
                Tool-Assisted Eval (mab_* tools)
              </button>
            </div>
          )}
          <form className="mab-form" onSubmit={evaluate}>
            <label>Question<select required value={evaluationId} disabled={working} onChange={event => {
              setEvaluationId(event.target.value); setReport(undefined);
            }}>
              <option value="">{questions?.length ? "Select a question" : "No hosted questions"}</option>
              {questions?.map(item => <option key={item.id} value={item.id}>{item.title} · {item.id}</option>)}
            </select></label>
            <div className="mab-form-row">
              <label>Agent<input required value={agent} disabled={working} onChange={event => setAgent(event.target.value)} /></label>
              <label>Model<input required value={model} disabled={working} onChange={event => setModel(event.target.value)} /></label>
            </div>
            <label>Answer<textarea rows={5} value={answer} disabled={working} onChange={event => setAnswer(event.target.value)} /></label>
            <label>Workspace files<input ref={attachmentInput} type="file" multiple disabled={working}
              onChange={event => setAttachments(Array.from(event.target.files ?? []))} /></label>
            {!!attachments.length && <ul className="mab-checks">
              {attachments.map((file, index) => <li key={index}>{file.name}</li>)}
              <li><button type="button" disabled={working} onClick={() => {
                setAttachments([]);
                if (attachmentInput.current) attachmentInput.current.value = "";
              }}>Clear files</button></li>
            </ul>}
            <button type="submit" className="mab-primary"
              disabled={working || !evaluationId || !agent.trim() || !model.trim()}>
              {working ? "Grading…" : "Run Manual Grading"}
            </button>
          </form>
        </div>
      </details>
    </section>}
    {tab === "Runs & Leaderboard" && <section className="mab-page" aria-label="Runs and leaderboard">
      <h3>Leaderboard</h3>
      {!rankings ? <p role="status">Loading leaderboard…</p> : !rankings.length ? <p className="mab-empty">No graded runs yet.</p> :
        <div className="mab-table-wrap"><table>
          <thead><tr><th>Agent</th><th>Model</th><th>Runs</th><th>Solved</th><th>Mean score</th><th>Hosted score</th></tr></thead>
          <tbody>{rankings.map(item => <tr key={JSON.stringify([item.agent_name, item.model_name])}>
            <td>{item.agent_name}</td><td>{item.model_name}</td><td>{item.runs}</td>
            <td>{item.questions_solved}</td><td>{percent(item.mean_score)}</td><td><strong>{percent(item.weighted_score)}</strong></td>
          </tr>)}</tbody>
        </table></div>}
      <h3>Runs</h3>
      {!runs ? <p role="status">Loading runs…</p> : !!runs.length && <>
        <div className="mab-table-wrap"><table>
          <thead><tr><th>Question</th><th>Agent</th><th>Model</th><th>Score</th><th>Submitted</th><th aria-label="Actions" /></tr></thead>
          <tbody>{runs.map(item => <tr key={item.run_id}>
            <td><button type="button" aria-expanded={runId === item.run_id} onClick={() => {
              setRunId(runId === item.run_id ? "" : item.run_id);
            }}>{item.question_id}</button></td>
            <td>{item.agent_name}</td><td>{item.model_name}</td><td>{percent(item.score)}</td>
            <td>{new Date(item.created_at).toLocaleString()}</td>
            <td><button type="button" disabled={working} className="mab-danger" onClick={() => {
              if (!window.confirm(`Delete the run for “${item.question_id}”?`)) return;
              void change(async () => {
                await host.resourceAction("delete_run", { run_id: item.run_id });
                if (runId === item.run_id) setRunId("");
              });
            }}>Delete run</button></td>
          </tr>)}</tbody>
        </table></div>
        {(offset > 0 || runs.length === pageSize) && <div className="mab-toolbar">
          <button type="button" disabled={!offset} onClick={() => setOffset(offset - pageSize)}>Previous</button>
          <button type="button" disabled={runs.length < pageSize} onClick={() => setOffset(offset + pageSize)}>Next</button>
        </div>}
      </>}
      {runId && <aside className="mab-drawer" aria-label="Run details">
        <header><h3>{runReport?.question_id ?? "Run details"}</h3>
          <button type="button" onClick={() => setRunId("")}>Close</button></header>
        {runReport?.run_id === runId ? <Breakdown report={runReport} /> : <p role="status">Loading run…</p>}
      </aside>}
    </section>}
  </div>;
}

function Workspace(props: PluginViewProps) {
  return <BenchWorkspace key={props.card.id} {...props} />;
}

export default { apiVersion: 1, views: { preview: Preview, workspace: Workspace } } satisfies FrontendPlugin;
