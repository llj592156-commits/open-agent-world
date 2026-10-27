import type { PluginViewProps } from '@oaw/plugin-api';

type Host = PluginViewProps['host'];
export type NewsDeletion = {
  request: { scope: 'selected' | 'all'; article_ids: string[] };
  preview: { token: string; scope: 'selected' | 'all'; article_count: number; task_count: number; report_count: number; batch_count: number };
};

export async function previewNewsDeletion(host: Host, scope: 'selected' | 'all', articleIds: string[]): Promise<NewsDeletion> {
  const request = { scope, article_ids: scope === 'all' ? [] : [...new Set(articleIds)] };
  const preview = await host.resourceAction('preview_delete', request);
  return { request, preview: preview as unknown as NewsDeletion['preview'] };
}

export async function confirmNewsDeletion(host: Host, deletion: NewsDeletion, confirmed: boolean): Promise<Record<string, unknown>> {
  if (!confirmed) throw new Error('请先确认删除范围');
  return host.resourceAction('delete_articles', { ...deletion.request, expected_token: deletion.preview.token }, true);
}

/** Observation is optional telemetry, never permission to start a news task. */
export async function launchTaskAgent(
  host: PluginViewProps['host'],
  task: { id: string; agent_id: string; prompt: string },
  libraryId: string,
): Promise<void> {
  try {
    await host.runAgent(task.agent_id, `${task.prompt}\n新闻库 ID=${libraryId}。`);
  } catch (error) {
    await host.resourceAction('control', { task_id: task.id, operation: 'launch_failed' });
    throw error;
  }
}
