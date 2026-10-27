import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
const requireHost = createRequire(new URL('../../../frontend/package.json', import.meta.url));
const { transform } = requireHost('esbuild');
const { code } = await transform(await readFile(new URL('../frontend/execution.ts', import.meta.url), 'utf8'), { loader: 'ts', format: 'esm' });
const { projectRuns, observeExecutions } = await import(`data:text/javascript;base64,${Buffer.from(code).toString('base64')}`);
const workflow = await transform(await readFile(new URL('../frontend/workflow.ts', import.meta.url), 'utf8'), { loader: 'ts', format: 'esm' });
const { launchTaskAgent, previewNewsDeletion, confirmNewsDeletion } = await import(`data:text/javascript;base64,${Buffer.from(workflow.code).toString('base64')}`);

const run = { id: 'r1', execution_id: 'r1', actor_id: 'agent', kind: 'agent', role: 'run', status: 'failed',
  started_at: '2026-10-24T00:00:00Z', finished_at: '2026-10-24T00:01:00Z', detail: 'model timeout' };
const snapshot = { title: 'Agent', phase: 'failed', run_id: 'r1', mode: 'full', nodes: [run] };

test('reads only native Run nodes, excluding other actors and provider steps', () => {
  const result = projectRuns({ ...snapshot, nodes: [run, { ...run, id: 'child', actor_id: 'other' }, { ...run, id: 'tool', role: 'step' }] }, 'agent');
  assert.equal(result.complete, true);
  assert.deepEqual(result.runs.map(r => r.run_id), ['r1']);
  assert.equal(result.runs[0].detail, 'model timeout');
});

test('retained previous graphs, partial pages and malformed intervals cannot trigger automatic association', () => {
  assert.deepEqual(projectRuns({ ...snapshot, previous_run_id: 'old' }, 'agent').runs, []);
  for (const extra of [{ truncated: true }, { mode: 'page', next_cursor: 'next' }]) {
    assert.equal(projectRuns({ ...snapshot, ...extra }, 'agent').complete, false);
  }
  assert.equal(projectRuns({ ...snapshot, nodes: [{ ...run, started_at: '2026-10-24T00:02:00Z' }] }, 'agent').complete, false);
});

test('uses only existing SDK list/read and sends bounded native observations with the pre-read task token', async () => {
  const calls = [];
  const task = { id: 'task', agent_id: 'agent', attempt: 2, agent_activity_at: '2026-10-24T00:00:30Z' };
  const host = { executionSources: {
    list: async () => ({ sources: [{ id: 'agent' }] }),
    read: async id => { assert.equal(id, 'agent'); return snapshot; },
  }, resourceAction: async (...args) => { calls.push(args); } };
  const observed = await observeExecutions(host, [{ id: 'agent', name: 'Analysis', serial: true }], [task]);
  assert.equal(observed[0].runs[0].status, 'failed');
  assert.equal(calls[0][0], 'sync_execution');
  assert.deepEqual(calls[0][1].tasks, [{ task_id: 'task', attempt: 2, agent_activity_at: task.agent_activity_at }]);
  assert.equal(calls[0][1].runs[0].run_id, 'r1');
  assert.equal(calls[0][1].allow_automatic, true);
});

test('missing SDK, absent connections and read failures stay unknown without changing business state', async () => {
  for (const executionSources of [undefined, { list: async () => ({ sources: [] }) }, {
    list: async () => ({ sources: [{ id: 'agent' }] }), read: async () => { throw new Error('connection revoked'); },
  }]) {
    let mutations = 0;
    const result = await observeExecutions({ executionSources, resourceAction: async () => { mutations++; } }, [{ id: 'agent', name: 'Agent' }], []);
    assert.equal(mutations, 0);
    assert.equal(result[0].complete, false);
    assert.equal(result[0].runs.length, 0);
    assert.ok(result[0].issue);
  }
});

test('a parallel Agent never enables automatic binding even when this session contains one visible run', async () => {
  let payload;
  const host = { executionSources: { list: async () => ({ sources: [{ id: 'agent' }] }), read: async () => snapshot },
    resourceAction: async (_, value) => { payload = value; } };
  const result = await observeExecutions(host, [{ id: 'agent', name: 'Parallel', serial: false }], []);
  assert.equal(payload.allow_automatic, false);
  assert.ok(result[0].issue.includes('并行'));
});

for (const [name, executionSources] of [
  ['missing SDK', undefined],
  ['no observation edge', { list: async () => ({ sources: [] }) }],
  ['observation permission error', { list: async () => { throw new Error('forbidden'); } }],
  ['stalled observation', { list: async () => ({ sources: [{ id: 'agent' }] }), read: async () => new Promise(() => {}) }],
  ['a stale running projection', { list: async () => ({ sources: [{ id: 'agent' }] }), read: async () => ({ phase: 'running' }) }],
]) {
  test(`digest launch still reaches the native Agent with ${name}`, async () => {
    const calls = [];
    const host = { executionSources, runAgent: async (...args) => { calls.push(args); },
      resourceAction: async () => { assert.fail('an optional observer must not cause launch_failed'); } };
    await launchTaskAgent(host, { id: 'digest-task', agent_id: 'agent', prompt: 'Generate the saved digest' }, 'library');
    assert.deepEqual(calls, [['agent', 'Generate the saved digest\n新闻库 ID=library。']]);
  });
}

test('observation cannot be accessed by the task launch path', async () => {
  let launched = false;
  const host = { get executionSources() { assert.fail('launch must not read optional telemetry'); }, runAgent: async () => { launched = true; } };
  await launchTaskAgent(host, { id: 'task', agent_id: 'agent', prompt: 'Analyze or create a digest' }, 'library');
  assert.equal(launched, true);
});

test('an actual rejected launch still pauses its business task and reports the launch error', async () => {
  const changes = [];
  const failure = new Error('Agent launch rejected');
  const host = { runAgent: async () => { throw failure; }, resourceAction: async (...args) => { changes.push(args); } };
  await assert.rejects(launchTaskAgent(host, { id: 'digest-task', agent_id: 'agent', prompt: 'Digest' }, 'library'), error => error === failure);
  assert.deepEqual(changes, [['control', { task_id: 'digest-task', operation: 'launch_failed' }]]);
});

test('deletion confirms the previewed selection and token even if the original selection changes', async () => {
  const calls = [];
  const host = { resourceAction: async (...args) => { calls.push(args); return args[0] === 'preview_delete' ? { token: 'snapshot', article_count: 2 } : { deleted_articles: 2 }; } };
  const selected = ['a', 'a', 'b'];
  const deletion = await previewNewsDeletion(host, 'selected', selected);
  selected.push('c');
  assert.deepEqual(calls, [['preview_delete', { scope: 'selected', article_ids: ['a', 'b'] }]]);
  assert.deepEqual(await confirmNewsDeletion(host, deletion, true), { deleted_articles: 2 });
  assert.deepEqual(calls[1], ['delete_articles', { scope: 'selected', article_ids: ['a', 'b'], expected_token: 'snapshot' }, true]);
});

test('clear-all is explicit and does not inherit the current article selection', async () => {
  const calls = [];
  const host = { resourceAction: async (...args) => { calls.push(args); return { token: 'all-snapshot' }; } };
  const deletion = await previewNewsDeletion(host, 'all', ['a']);
  await confirmNewsDeletion(host, deletion, true);
  assert.deepEqual(calls[0], ['preview_delete', { scope: 'all', article_ids: [] }]);
  assert.deepEqual(calls[1], ['delete_articles', { scope: 'all', article_ids: [], expected_token: 'all-snapshot' }, true]);
});

test('unchecked deletion never sends a destructive request', async () => {
  const host = { resourceAction: async () => { assert.fail('must not mutate without confirmation'); } };
  await assert.rejects(confirmNewsDeletion(host, { request: { scope: 'all', article_ids: [] }, preview: { token: 'snapshot' } }, false), /确认/);
});

test('a stale deletion rejection is propagated without retrying or expanding its scope', async () => {
  let calls = 0;
  const host = { resourceAction: async () => { calls++; throw new Error('新闻数据已变化'); } };
  await assert.rejects(confirmNewsDeletion(host, { request: { scope: 'selected', article_ids: ['a'] }, preview: { token: 'old' } }, true), /已变化/);
  assert.equal(calls, 1);
});
