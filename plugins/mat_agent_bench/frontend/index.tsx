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
type ExportedDataFile = { path: string; size_bytes: number; content_base64: string };
type SandboxCandidate = { id: string; name: string; connectedToAgent: boolean };
type SandboxEntry = { name: string; path: string; directory: boolean; blocked?: boolean; size?: number };
type PlanNode = { id: string; kind?: string; status?: string; label?: string; detail?: string };
type LiveAgentRun = {
  run_id: string;
  status: string;
  created_at?: string;
  finished_at?: string | null;
  error?: string | null;
  tool_count: number;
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

async function fetchLatestAgentRun(agentId: string): Promise<LiveAgentRun | null> {
  const resp = await fetch(`/api/runs?agent_id=${encodeURIComponent(agentId)}`);
  if (!resp.ok) return null;
  const rows = await resp.json() as Array<{
    run_id: string;
    status: string;
    created_at?: string;
    finished_at?: string | null;
    error?: string | null;
    lifecycle?: {
      tool_count?: number;
      execution_graph?: { title?: string; nodes?: PlanNode[] };
    };
  }>;
  if (!Array.isArray(rows) || !rows.length) return null;
  // /api/runs returns oldest-first in some builds; pick latest by created_at
  const latest = [...rows].sort((a, b) => String(b.created_at ?? "").localeCompare(String(a.created_at ?? "")))[0];
  const eg = latest.lifecycle?.execution_graph;
  const planNodes = (eg?.nodes ?? []).filter(n => n.kind === "plan");
  return {
    run_id: latest.run_id,
    status: latest.status,
    created_at: latest.created_at,
    finished_at: latest.finished_at,
    error: latest.error,
    tool_count: Number(latest.lifecycle?.tool_count ?? 0),
    plan_title: eg?.title,
    plan_nodes: planNodes,
  };
}

async function ensureSandboxReady(sandboxId: string): Promise<string> {
  const startResp = await fetch(`/api/sandboxes/${encodeURIComponent(sandboxId)}/start`, { method: "POST" });
  if (!startResp.ok && startResp.status !== 409) {
    const detail = await startResp.text().catch(() => "");
    throw new Error(`Could not start Sandbox (${startResp.status}): ${detail || startResp.statusText}`);
  }
  const ctxResp = await fetch(`/api/nodes/${encodeURIComponent(sandboxId)}/workspace-context`);
  if (!ctxResp.ok) return "";
  const ctx = await ctxResp.json() as { writable_directory?: string; directory?: string };
  return (ctx.writable_directory || ctx.directory || "").replace(/^\/+|\/+$/g, "");
}

async function ensureSandboxDir(sandboxId: string, relDir: string) {
  const parts = relDir.split("/").filter(Boolean);
  let cur = "";
  for (const part of parts) {
    cur = cur ? `${cur}/${part}` : part;
    const resp = await fetch(
      `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?path=${encodeURIComponent(cur)}&directory=true`,
      { method: "POST" },
    );
    if (!resp.ok && resp.status !== 409) {
      const txt = await resp.text().catch(() => "");
      if (!txt.toLowerCase().includes("exist") && !txt.toLowerCase().includes("conflict")) {
        throw new Error(`Failed to create Sandbox directory ${cur} (${resp.status})`);
      }
    }
  }
}

async function stageDataFilesIntoSandbox(
  sandboxId: string,
  dirPrefix: string,
  files: ExportedDataFile[],
): Promise<string[]> {
  if (dirPrefix) await ensureSandboxDir(sandboxId, dirPrefix);
  const staged: string[] = [];
  for (const file of files) {
    const cleanRel = file.path.replace(/^\/+/, "");
    const targetPath = dirPrefix ? `${dirPrefix}/${cleanRel}` : cleanRel;
    const parent = targetPath.includes("/") ? targetPath.slice(0, targetPath.lastIndexOf("/")) : "";
    if (parent) await ensureSandboxDir(sandboxId, parent);
    // Delete prior copy if re-staging the same benchmark question
    await fetch(
      `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?path=${encodeURIComponent(targetPath)}`,
      { method: "DELETE" },
    ).catch(() => undefined);
    const bytes = base64ToBytes(file.content_base64);
    const up = await fetch(
      `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?path=${encodeURIComponent(targetPath)}`,
      { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: bytes },
    );
    if (!up.ok) {
      const msg = await up.text().catch(() => up.statusText);
      throw new Error(`Failed to upload ${cleanRel} into Sandbox (${up.status}): ${msg}`);
    }
    staged.push(cleanRel);
  }
  return staged;
}

async function collectSubmissionFromSandbox(
  sandboxId: string,
  dirPrefix: string,
  stagedDataPaths: Set<string>,
): Promise<Record<string, string>> {
  const binaryFiles: Record<string, string> = Object.create(null);

  async function walk(curPath: string, depth: number) {
    if (depth > 8) return;
    const url = `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?operation=list&root=workspace&path=${encodeURIComponent(curPath)}`;
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`Failed to list Sandbox directory "${curPath}" (${resp.status})`);
    const payload = await resp.json() as { entries?: SandboxEntry[] };
    for (const entry of payload.entries ?? []) {
      if (entry.blocked) continue;
      if (entry.directory) {
        if (SKIP_DIRS.has(entry.name)) continue;
        // Skip top-level data/ folder containing pre-staged inputs
        const relDir = dirPrefix && entry.path.startsWith(dirPrefix + "/")
          ? entry.path.slice(dirPrefix.length + 1)
          : entry.path;
        if (relDir === "data") continue;
        await walk(entry.path, depth + 1);
        continue;
      }
      const lower = entry.name.toLowerCase();
      if (BLOCKED_HOOK_FILES.has(lower) || BLOCKED_BIN_EXTS.some(ext => lower.endsWith(ext))) continue;
      const rel = dirPrefix && entry.path.startsWith(dirPrefix + "/")
        ? entry.path.slice(dirPrefix.length + 1)
        : entry.path;
      if (!rel || rel.startsWith("data/") || stagedDataPaths.has(rel)) continue;
      const dlUrl = `/api/sandboxes/${encodeURIComponent(sandboxId)}/files?operation=download&root=workspace&path=${encodeURIComponent(entry.path)}`;
      const dl = await fetch(dlUrl);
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
    if (tab !== "Evaluate" || !activeAgent) {
      setLiveRun(null);
      return;
    }
    let active = true;
    let timer: number | undefined;
    const poll = () => {
      fetchLatestAgentRun(activeAgent.id).then(run => {
        if (!active) return;
        setLiveRun(run);
        if (run && (run.status === "running" || run.status === "waiting")) {
          timer = window.setTimeout(poll, 2500);
        }
      }).catch(() => undefined);
    };
    poll();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [tab, activeAgent?.id, revision]);

  function approveAgentPlan() {
    if (!activeAgent || typeof host.runAgent !== "function") return;
    void change(async () => {
      await host.runAgent!(
        activeAgent.id,
        "Approved. Proceed to execute all planned steps in the Sandbox now and generate the required output files.",
        false,
      );
      setDispatchedAgentId(activeAgent.id);
      setStatus(`Sent plan approval to ${activeAgent.name}.`);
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

  function startCleanSandboxEvaluation() {
    if (!activeAgent || !effectiveQuestionId || typeof host.runAgent !== "function") return;
    void change(async () => {
      setReport(undefined);
      let staged: string[] = [];
      if (activeSandbox) {
        const dirPrefix = await ensureSandboxReady(activeSandbox.id);
        const dataPack = await host.resourceAction("export_data_files", { question_id: effectiveQuestionId }) as {
          question_id: string; files: ExportedDataFile[];
        };
        if (dataPack.files.length) {
          staged = await stageDataFilesIntoSandbox(activeSandbox.id, dirPrefix, dataPack.files);
        }
      }
      setStagedDataPaths(staged);
      setLastCleanQuestionId(effectiveQuestionId);
      const exported = await host.resourceAction("export_prompt", {
        question_id: effectiveQuestionId,
        mode: "clean",
      }) as { prompt_markdown: string };
      await host.runAgent!(activeAgent.id, exported.prompt_markdown, false);
      setDispatchedAgentId(activeAgent.id);
      setStatus(
        activeSandbox
          ? `Staged ${staged.length} input file(s) into ${activeSandbox.name} and dispatched pure task prompt to ${activeAgent.name}. Once finished, click "Collect from Sandbox & Grade".`
          : `Dispatched pure task prompt to ${activeAgent.name} (no Sandbox attached to stage data files).`,
      );
    });
  }

  function collectAndGradeFromSandbox() {
    const qid = lastCleanQuestionId || effectiveQuestionId;
    if (!activeAgent || !activeSandbox || !qid) return;
    void change(async () => {
      setReport(undefined);
      const dirPrefix = await ensureSandboxReady(activeSandbox.id);
      const collected = await collectSubmissionFromSandbox(
        activeSandbox.id,
        dirPrefix,
        new Set(stagedDataPaths),
      );
      const count = Object.keys(collected).length;
      if (!count) {
        throw new Error(`No generated files found in ${activeSandbox.name} (excluding data/). Wait for ${activeAgent.name} to finish writing outputs first.`);
      }
      const result = await host.resourceAction("submit_and_grade", {
        question_id: qid,
        agent_name: activeAgent.name,
        model_name: activeAgentModel || "oaw:default",
        answer: `Collected ${count} workspace file(s) from ${activeSandbox.name} after blind evaluation of ${activeAgent.name}.`,
        binary_files: collected,
      });
      const graded = result as Report;
      setReport(graded);
      setOffset(0);
      setStatus(`Graded ${qid} from ${activeSandbox.name}: ${percent(graded.score)} (${graded.passed_count}/${graded.total_count} checks passed).`);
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
            <div className="mab-actions">
              <button type="button" className="mab-primary"
                disabled={working || !activeAgent || !effectiveQuestionId || typeof host.runAgent !== "function"}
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
                    {liveRun.status}
                  </span>
                  <span>{liveRun.tool_count} tool calls</span>
                  <button type="button" className="mab-refresh" onClick={() => setRevision(r => r + 1)}>Refresh</button>
                </header>
                {liveRun.error && <p className="mab-error" role="alert">{liveRun.error}</p>}
                {!!liveRun.plan_nodes.length && (
                  <>
                    <h4>Execution Plan ({liveRun.plan_nodes.length} steps)</h4>
                    <ul className="mab-checks">
                      {liveRun.plan_nodes.map(step => (
                        <li key={step.id}>
                          <strong>[{step.status ?? "pending"}] {step.label || step.id}</strong>
                          {step.detail ? <div><small>{step.detail}</small></div> : null}
                        </li>
                      ))}
                    </ul>
                    {liveRun.status === "succeeded" && liveRun.plan_nodes.some(s => s.status === "pending") && (
                      <div className="mab-actions">
                        <button type="button" className="mab-primary" disabled={working} onClick={approveAgentPlan}>
                          Approve &amp; Continue
                        </button>
                      </div>
                    )}
                  </>
                )}
              </div>
            )}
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
