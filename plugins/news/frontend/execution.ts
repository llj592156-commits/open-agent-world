import type { ExecutionSnapshot, PluginViewProps } from '@oaw/plugin-api';

export type ObservedRun = {
  run_id: string; status: string; started_at: string | null; finished_at: string | null; detail: string;
};
export type AgentObservation = { agent_id: string; name: string; complete: boolean; runs: ObservedRun[]; issue: string };
export type TaskActivity = { id: string; agent_id: string; attempt: number; agent_activity_at?: string };
type Host = PluginViewProps['host'];
const statuses = new Set(['created', 'running', 'waiting', 'succeeded', 'failed', 'cancelled', 'interrupted']);
export const runLabel = (status: string) => ({ created: '已创建', running: '运行中', waiting: '等待中', succeeded: '运行成功', failed: '运行失败', cancelled: '已取消', interrupted: '已中断' }[status] ?? status);
const validTime = (value: string | null | undefined) => value == null || (/(Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value)));

/** Native Run nodes only. Provider steps and a retained previous graph are not Run receipts. */
export function projectRuns(snapshot: ExecutionSnapshot, agentId: string): Pick<AgentObservation, 'complete' | 'runs' | 'issue'> {
  if (snapshot.previous_run_id) return { complete: false, runs: [], issue: '当前返回的是上一轮执行图，暂不能关联本轮新闻任务。' };
  let invalid = false;
  const runs: ObservedRun[] = [];
  const seen = new Set<string>();
  for (const node of snapshot.nodes) {
    if (node.kind !== 'agent' || node.role !== 'run' || node.actor_id !== agentId || node.execution_id !== node.id) continue;
    if (!statuses.has(node.status) || seen.has(node.id) || !validTime(node.started_at) || !validTime(node.finished_at)
      || (node.started_at && node.finished_at && Date.parse(node.finished_at) < Date.parse(node.started_at))) {
      invalid = true; continue;
    }
    seen.add(node.id);
    runs.push({ run_id: node.id, status: node.status, started_at: node.started_at ?? null,
      finished_at: node.finished_at ?? null, detail: (node.detail ?? '').slice(0, 1200) });
  }
  const complete = !invalid && !snapshot.truncated && snapshot.mode !== 'page' && !snapshot.next_cursor;
  const issue = !complete ? '运行历史不完整，暂停自动关联；已关联的运行仍按编号更新。'
    : !runs.length ? '当前会话没有可用的原生运行记录，或执行图未提供 Run 节点。' : '';
  return { complete, runs, issue };
}

/** The task activity tokens must be read BEFORE requesting execution snapshots. */
export async function observeExecutions(host: Host, agents: { id: string; name: string; serial?: boolean }[], tasks: TaskActivity[]): Promise<AgentObservation[]> {
  if (!host.executionSources) return agents.map(a => ({ agent_id: a.id, name: a.name, complete: false, runs: [], issue: '当前界面未提供执行观察 SDK。' }));
  let sources;
  try { sources = (await host.executionSources.list()).sources; }
  catch (error) { return agents.map(a => ({ agent_id: a.id, name: a.name, complete: false, runs: [], issue: String(error) })); }
  return Promise.all(agents.map(async agent => {
    const base = { agent_id: agent.id, name: agent.name };
    if (!sources.some(s => s.id === agent.id)) return { ...base, complete: false, runs: [], issue: '请建立「新闻库 → 此 Agent」的 Observe execution 连接。' };
    try {
      const projection = projectRuns(await host.executionSources!.read(agent.id), agent.id);
      await host.resourceAction('sync_execution', { agent_id: agent.id, complete: projection.complete, runs: projection.runs,
        allow_automatic: agent.serial === true,
        tasks: tasks.filter(t => t.agent_id === agent.id).map(t => ({ task_id: t.id, attempt: t.attempt, agent_activity_at: t.agent_activity_at ?? null })) });
      return { ...base, ...projection, issue: projection.issue || (agent.serial !== true ? '此 Agent 允许并行运行，请在新闻任务中明确选择关联运行。' : '') };
    } catch (error) {
      // Lost authorization/read errors are unknown, never business failures.
      return { ...base, complete: false, runs: [], issue: `无法观察运行：${String(error)}` };
    }
  }));
}
