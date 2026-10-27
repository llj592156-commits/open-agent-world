import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import type { FrontendPlugin, PluginViewProps } from '@oaw/plugin-api';
import { observeExecutions, runLabel, type AgentObservation } from './execution';
import { confirmNewsDeletion, launchTaskAgent, previewNewsDeletion, type NewsDeletion } from './workflow';

const P = 'news.agents';
type Host = PluginViewProps['host'];
type Article = { id: string; title: string; url: string; source: string; published_at: string; summary: string; body?: string; analysis?: { summary: string; keywords: string[]; importance_score: number; importance_reason: string } };
type Task = { id: string; kind: string; status: string; stage: string; agent_id: string; attempt: number; agent_activity_at?: string; execution?: { run_id: string; status: string; detail: string }; execution_message?: string; completed: number; total: number; section_total: number; prompt: string; report_id?: string; requires_review: boolean; blocked_article_ids: string[]; analysis_errors: Record<string, {code: string; fields?: string[]}> };
type Batch = { id: string; status: string; new_count: number; article_ids: string[]; results: unknown[] };
type Report = { id: string; headline: string; start: string; end: string; content?: string };
type LibraryState = { total: number; articles: Article[]; tasks: Task[]; batches: Batch[]; reports: Report[] };
type Linked = { id: string; name: string; type: string };
type Agent = { id: string; name: string; serial: boolean };
type Delivery = { id: string; status: string; recipients: string[]; created_at: string; error?: string };
type MailState = { local_credential: boolean; local_save_supported: boolean; deliveries: Delivery[]; active: boolean };
type Preview = { id: string; subject: string; content: string; config: { sender: string; recipients: string[] } };
const initial: LibraryState = { total: 0, articles: [], tasks: [], batches: [], reports: [] };
const status: Record<string, string> = { available: '可用', active: '待执行 / 执行中', completed: '已完成', paused: '已暂停', running: '采集中', cancelled: '已取消', failed: '失败', partial: '部分完成', interrupted: '已中断', queued: '等待发送', sending: '发送中', accepted: 'SMTP 已接受', uncertain: '结果不确定，请人工核查', subjects: '提取主体', sections: '撰写专题', analysis: '分析文章' };
const label = (value: string) => status[value] ?? value;
const date = () => new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(new Date());
const requestId = () => crypto.randomUUID();
const css = `.nw{height:100%;overflow:auto;padding:22px;box-sizing:border-box;color:var(--text-primary,#dce7e9);font:14px/1.6 system-ui;background:var(--surface-1,#141e26)}.nw *{box-sizing:border-box}.nw h2{font-size:23px;margin:0 0 4px}.nw h3{font-size:16px;margin:0 0 12px}.nw p{margin:4px 0 14px}.nw .muted{opacity:.65}.nw .row{display:flex;flex-wrap:wrap;align-items:center;gap:10px}.nw .box{border:1px solid #6e929538;border-radius:12px;padding:16px;margin:14px 0;background:#6b9b9e08}.nw .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}.nw label{display:flex;gap:6px;flex-direction:column}.nw input,.nw select,.nw textarea{font:inherit;color:inherit;background:var(--surface-2,#202d37);border:1px solid #7b999950;padding:7px 10px;border-radius:6px;max-width:100%}.nw textarea{min-height:72px}.nw input[type=checkbox]{accent-color:#58b2b4}.nw button{font:inherit;color:inherit;border:1px solid #75b5b54d;background:#579c9d20;border-radius:6px;padding:7px 13px;cursor:pointer}.nw button.primary{background:#287a80;color:white}.nw button:disabled{opacity:.4;cursor:default}.nw .pill{font-size:12px;padding:2px 7px;border-radius:20px;background:#68b1b41a}.nw .error{padding:10px;border-radius:8px;background:#c44a4a22;color:#f3a6a6;white-space:pre-wrap}.nw .notice{padding:10px;background:#4cabb122;border-radius:8px}.nw .article{padding:12px 0;border-bottom:1px solid #77999922}.nw .article label{flex-direction:row;align-items:baseline}.nw .article button{border:0;background:none;text-align:left;padding:0;font-weight:600}.nw .tabs{display:flex;gap:7px;margin:16px 0;flex-wrap:wrap}.nw pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:10px 0}.nw a{color:#69bec4}.nw .check{display:flex;flex-direction:row;align-items:center;gap:7px}.nw .divider{margin-top:14px;border-top:1px solid #77999922;padding-top:14px}`;

function Shell({ title, description, error, notice, children }: { title: string; description?: string; error?: string; notice?: string; children: ReactNode }) {
  return <div className="nw"><style>{css}</style><h2>{title}</h2>{description && <p className="muted">{description}</p>}{error && <p role="alert" className="error">{error}</p>}{notice && <p role="status" className="notice">{notice}</p>}{children}</div>;
}
function useOperation() {
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [notice, setNotice] = useState('');
  const lock = useRef(false);
  const run = async (work: () => Promise<void>) => {
    if (lock.current) return;
    lock.current = true; setBusy(true); setError(''); setNotice('');
    try { await work(); } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { lock.current = false; setBusy(false); }
  };
  return { busy, error, notice, run, setNotice, setError };
}

export async function eligibleAgents(host: Host, libraryId: string): Promise<Agent[]> {
  if (!host.getAgentCapabilities) return [];
  const cards = await host.listCards(['core.agent']);
  const candidates = await Promise.all(cards.filter(c => c.type === 'agent').map(async card => {
    const grants = await host.getAgentCapabilities!(card.id).catch(() => []);
    const required = ['task', 'article', 'submit_analysis', 'submit_subjects', 'submit_section', 'finish_digest'];
    return required.every(name => grants.some(g => g.kind === `${P}.${name}` && g.target_id === libraryId)) ? { id: card.id, name: card.name, serial: Number(card.config.max_concurrent_runs ?? 1) === 1 } : null;
  }));
  return candidates.filter((a): a is Agent => a !== null);
}

function Library({ card, host }: PluginViewProps) {
  const op = useOperation();
  const [state, setState] = useState<LibraryState>(initial), [linked, setLinked] = useState<Linked[]>([]), [agents, setAgents] = useState<Agent[]>([]);
  const [observations, setObservations] = useState<AgentObservation[]>([]), [runChoices, setRunChoices] = useState<Record<string, string>>({});
  const [tab, setTab] = useState('articles'), [start, setStart] = useState(date), [end, setEnd] = useState(date);
  const [sourceIds, setSourceIds] = useState<string[]>([]), [selected, setSelected] = useState<string[]>([]), [agentId, setAgentId] = useState('');
  const [pendingOnly, setPendingOnly] = useState(true), [batchId, setBatchId] = useState(''), [offset, setOffset] = useState(0);
  const [article, setArticle] = useState<Article | null>(null), [report, setReport] = useState<Report | null>(null);
  const [deletion, setDeletion] = useState<NewsDeletion | null>(null), [confirmDeletion, setConfirmDeletion] = useState(false);
  const mounted = useRef(true);
  const refreshGeneration = useRef(0);
  const observationInput = useRef<{ tasks: Task[]; agents: Agent[] }>({ tasks: [], agents: [] });
  const refresh = useCallback(async (page = offset) => {
    const generation = ++refreshGeneration.current;
    const [view, connections, eligible] = await Promise.all([
      host.resourceAction('view', { offset: page, limit: 50 }), host.dataSources?.list(), eligibleAgents(host, card.id),
    ]);
    if (!mounted.current || generation !== refreshGeneration.current) return;
    observationInput.current = { tasks: (view as unknown as LibraryState).tasks, agents: eligible };
    setState(view as unknown as LibraryState);
    setLinked(connections?.sources.filter(s => s.type === `${P}.source`) ?? []);
    setAgents(eligible);
  }, [host, card.id, offset]);
  useEffect(() => { setDeletion(null); setConfirmDeletion(false); }, [selected]);
  useEffect(() => {
    mounted.current = true;
    let fetching = false;
    const tick = () => { if (fetching) return; fetching = true; void refresh().catch(e => { if (mounted.current) op.setError(String(e)); }).finally(() => { fetching = false; }); };
    tick(); const timer = setInterval(tick, 4000); const unsubscribe = host.dataSources?.subscribe(tick);
    return () => { mounted.current = false; ++refreshGeneration.current; clearInterval(timer); unsubscribe?.(); };
  }, [refresh]); // Polling includes backend thread progress, which is not a document event.
  useEffect(() => {
    let active = true, fetching = false;
    const tick = async () => {
      if (!active || fetching) return;
      const { tasks, agents } = observationInput.current;
      if (!agents.length) { setObservations([]); return; }
      fetching = true;
      try {
        const observed = await observeExecutions(host, agents, tasks);
        if (!active) return;
        setObservations(observed);
        await refresh();
      } catch (error) {
        if (active) setObservations(agents.map(a => ({ agent_id: a.id, name: a.name, complete: false, runs: [], issue: `运行观察暂不可用：${String(error)}` })));
      } finally { fetching = false; }
    };
    const timer = setInterval(() => void tick(), 4000);
    const unsubscribe = host.executionSources?.subscribe(() => { void tick(); });
    return () => { active = false; clearInterval(timer); unsubscribe?.(); };
  }, [host, refresh]);
  const launch = async (task: Task) => {
    await launchTaskAgent(host, task, card.id);
    op.setNotice('已请求启动原生 Agent，业务进度以任务保存结果为准。运行观察是可选功能，未配置时不影响执行。');
  };
  const createTask = (kind: 'analysis' | 'digest') => op.run(async () => {
    if (!agents.some(a => a.id === agentId)) throw new Error('请选择已连接的原生 Agent');
    const task = await host.resourceAction('create_task', { kind, agent_id: agentId, start, end, article_ids: selected, batch_id: batchId || null, pending_only: pendingOnly, request_id: requestId() });
    if (task.status === 'completed') { setTab('reports'); op.setNotice('范围内没有新闻，程序已保存空日报，没有调用模型。'); }
    else { setTab('tasks'); await launch(task as unknown as Task); }
    await refresh();
  });
  const prepareDeletion = (scope: 'selected' | 'all') => op.run(async () => {
    setDeletion(null); setConfirmDeletion(false);
    setDeletion(await previewNewsDeletion(host, scope, selected));
  });
  const deleteNews = () => op.run(async () => {
    if (!deletion) return;
    try {
      const removed = await confirmNewsDeletion(host, deletion, confirmDeletion);
      setSelected([]); setArticle(null); setReport(null); setBatchId(''); setOffset(0);
      op.setNotice(`已删除 ${removed.deleted_articles} 篇新闻、${removed.deleted_tasks} 个业务任务、${removed.deleted_reports} 份日报。`);
      await refresh(0);
    } finally { setDeletion(null); setConfirmDeletion(false); }
  });
  const toggle = (id: string, values: string[], set: (items: string[]) => void) => set(values.includes(id) ? values.filter(v => v !== id) : [...values, id]);
  return <Shell title={card.name} description="采集、分析与日报都保存在这座新闻库中。模型和角色提示词在原生 Agent 中设置。" error={op.error} notice={op.notice}>
    <div className="row"><span className="pill">{state.total} 篇文章</span><span className="pill">{state.reports.length} 份日报</span><button disabled={op.busy} onClick={() => void op.run(refresh)}>刷新</button></div>
    <div className="box"><h3>本次范围</h3><div className="grid"><label>起始日期（北京时间）<input type="date" value={start} onChange={e => setStart(e.target.value)} /></label><label>结束日期（包含当天）<input type="date" value={end} onChange={e => setEnd(e.target.value)} /></label><label>采集批次<select value={batchId} onChange={e => setBatchId(e.target.value)}><option value="">全部批次</option>{state.batches.map(b => <option key={b.id} value={b.id}>{b.id.slice(0, 8)} · {b.article_ids.length} 篇 · {label(b.status)}</option>)}</select></label></div>
      <div className="divider"><h3>固定来源采集</h3>{linked.length ? linked.map(s => <label key={s.id} className="check"><input type="checkbox" checked={sourceIds.includes(s.id)} onChange={() => toggle(s.id, sourceIds, setSourceIds)} />{s.name} <small className="muted">{s.id.slice(0, 8)}</small></label>) : <p className="muted">请在画布建立「新闻库 → 新闻源」连接，然后在此选择来源。</p>}
        <div className="row"><button className="primary" disabled={op.busy || !sourceIds.length || state.batches.some(b => b.status === 'running')} onClick={() => void op.run(async () => { await host.resourceAction('collect', { source_ids: sourceIds, start, end, request_id: requestId() }); setTab('batches'); await refresh(); })}>采集新闻</button><button disabled={op.busy} onClick={() => void op.run(async () => { await host.resourceAction('cancel', {}); op.setNotice('已请求取消采集；当前网络请求结束后生效。'); })}>取消采集</button></div>
      </div>
      <div className="divider"><h3>原生 Agent 执行</h3><div className="row"><select aria-label="执行 Agent" value={agentId} onChange={e => setAgentId(e.target.value)}><option value="">选择已连接的原生 Agent</option>{agents.map(a => <option key={a.id} value={a.id}>{a.name} · {a.id.slice(0, 8)}</option>)}</select><label className="check"><input type="checkbox" checked={pendingOnly} onChange={e => setPendingOnly(e.target.checked)} />只分析待分析文章</label></div>
        <p className="muted">在画布建立「原生 Agent → 新闻库」的新闻工作连接。同一连接可同时分析和生成日报。已选 {selected.length} 篇；未勾选时使用日期和批次范围。</p>
        <div className="row"><button disabled={op.busy || !agentId} onClick={() => createTask('analysis')}>分析新闻</button><button disabled={op.busy || !agentId} onClick={() => createTask('digest')}>生成日报</button><button disabled={op.busy} onClick={() => setSelected([])}>清空勾选</button></div>
      </div>
    </div>
    <div className="box"><h3>Agent 运行观察</h3><p className="muted">原有「Agent → 新闻库」连接授予新闻工具；另建「新闻库 → Agent」的 Observe execution 连接用于读取当前会话运行状态。观察不授予工具，也不启动 Agent。</p>{observations.map(o => <div key={o.agent_id} className="article"><strong>{o.name}</strong>{o.issue && <p className="notice">{o.issue}</p>}{o.runs.slice(-5).reverse().map(r => <p key={r.run_id}><span className="pill">{runLabel(r.status)}</span> {r.run_id.slice(0, 8)} · {r.started_at ? new Date(r.started_at).toLocaleString('zh-CN') : '尚未开始'}{r.detail && ['failed', 'cancelled', 'interrupted'].includes(r.status) && <span className="error">{r.detail}</span>}</p>)}</div>)}</div>
    <div className="tabs">{[['articles', '文章'], ['tasks', '业务任务'], ['batches', '采集批次'], ['reports', '日报']].map(([key, text]) => <button key={key} className={tab === key ? 'primary' : ''} onClick={() => setTab(key)}>{text}</button>)}</div>
    {tab === 'articles' && <>
      <div className="row"><button disabled={op.busy || !state.articles.length} onClick={() => setSelected(v => [...new Set([...v, ...state.articles.map(a => a.id)])])}>全选本页</button><span>已选 {selected.length} 篇</span><button disabled={op.busy || !selected.length} onClick={() => void prepareDeletion('selected')}>删除所选新闻</button><button disabled={op.busy || !(state.total || state.tasks.length || state.reports.length || state.batches.length)} onClick={() => void prepareDeletion('all')}>清空全部新闻</button></div>
      {deletion && <section className="box" aria-label="删除新闻确认"><h3>{deletion.request.scope === 'all' ? '确认清空整个新闻库' : '确认删除所选新闻'}</h3>
        <p>将删除 {deletion.preview.article_count} 篇新闻及其分析结果、{deletion.preview.task_count} 个关联业务任务和 {deletion.preview.report_count} 份关联日报。</p>
        <p className="muted">{deletion.request.scope === 'all' ? `清空不受上方日期和批次范围限制，同时删除 ${deletion.preview.batch_count} 条采集批次记录。` : `包含所选新闻的整个任务和日报会被删除，其他新闻及其分析保留；更新 ${deletion.preview.batch_count} 条采集批次关联。`}卡片、配置及邮件卡中的既有预览和发送快照保留。</p>
        <label className="check"><input type="checkbox" checked={confirmDeletion} disabled={op.busy} onChange={e => setConfirmDeletion(e.target.checked)} />我确认删除上述数据，此操作不可撤销</label>
        <div className="row"><button className="primary" disabled={op.busy || !confirmDeletion} onClick={() => void deleteNews()}>确认删除</button><button disabled={op.busy} onClick={() => { setDeletion(null); setConfirmDeletion(false); }}>取消</button></div>
      </section>}
      <div className="row"><button disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 50))}>上一页</button><span>{state.total ? offset + 1 : 0}–{Math.min(offset + 50, state.total)} / {state.total}</span><button disabled={offset + 50 >= state.total} onClick={() => setOffset(offset + 50)}>下一页</button></div>{!state.articles.length && <p className="muted">暂无文章。连接新闻源并采集后，文章会出现在这里。</p>}{state.articles.map(a => <div className="article" key={a.id}><label><input type="checkbox" disabled={op.busy} checked={selected.includes(a.id)} onChange={() => toggle(a.id, selected, setSelected)} /><button onClick={() => void op.run(async () => setArticle(await host.resourceAction('view', { article_id: a.id }) as unknown as Article))}>{a.title}</button></label><small className="muted">{a.source} · {new Date(a.published_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })} · {a.analysis ? '已分析' : '待分析'}</small><p>{(a.analysis?.summary ?? a.summary).slice(0, 220)}</p></div>)}
    </>}
    {tab === 'tasks' && (!state.tasks.length ? <p className="muted">尚未创建任务。</p> : state.tasks.map(t => <div key={t.id} className="box"><div className="row"><strong>{t.kind === 'analysis' ? '新闻分析' : '生成日报'}</strong><span className="pill">{t.status === "active" && !t.execution ? "待执行 / 运行待关联" : label(t.status)}</span><span>{label(t.stage)} · {t.completed} / {t.kind === 'analysis' ? t.total : t.section_total}</span></div><p className="muted">任务 {t.id.slice(0, 8)} · 执行者 {agents.find(a => a.id === t.agent_id)?.name ?? t.agent_id}</p>{t.execution && <p className="muted">关联运行 {t.execution.run_id.slice(0, 8)} · {runLabel(t.execution.status)}</p>}{t.execution_message && <p className="error">{t.execution_message}{t.execution?.detail && <><br />{t.execution.detail}</>}</p>}{t.execution && !observations.find(o => o.agent_id === t.agent_id)?.runs.some(r => r.run_id === t.execution!.run_id) && <p className="notice">当前会话未返回此运行，显示的是上次观察结果；不会据此判定失败或完成。</p>}{!t.execution && t.status !== 'completed' && <details><summary>确认关联的 Agent 运行</summary><p className="muted">首次工具调用前失败、历史任务或并行运行无法自动确定时，请根据 Agent 名称、运行编号与开始时间选择。关联失败运行会中断业务任务，已保存结果保留。</p><select aria-label={`任务 ${t.id.slice(0, 8)} 的运行`} value={runChoices[`${t.id}:${t.attempt}`] ?? ''} onChange={e => setRunChoices(v => ({ ...v, [`${t.id}:${t.attempt}`]: e.target.value }))}><option value="">选择当前会话的运行</option>{observations.find(o => o.agent_id === t.agent_id)?.runs.slice(-100).reverse().map(r => <option key={r.run_id} value={r.run_id}>{r.run_id.slice(0, 8)} · {runLabel(r.status)} · {r.started_at ? new Date(r.started_at).toLocaleString('zh-CN') : '尚未开始'}</option>)}</select><button disabled={op.busy || !runChoices[`${t.id}:${t.attempt}`]} onClick={() => void op.run(async () => { const run = observations.find(o => o.agent_id === t.agent_id)?.runs.find(r => r.run_id === runChoices[`${t.id}:${t.attempt}`]); if (!run) throw new Error('运行选择已失效，请刷新'); await host.resourceAction('bind_execution', { task_id: t.id, attempt: t.attempt, run }); await refresh(); })}>关联此运行</button></details>}{Object.keys(t.analysis_errors ?? {}).length > 0 && <details open={t.requires_review}><summary>逐篇错误与需要检查的字段</summary><pre>{JSON.stringify(t.analysis_errors, null, 2)}</pre></details>}{t.requires_review && <p className="error">以下文章达到固定尝试上限，请先检查问题；恢复不会重置额度：{t.blocked_article_ids.join('、')}</p>}{t.status !== 'completed' && <div className="row"><button disabled={op.busy} onClick={() => void op.run(async () => { await host.resourceAction('control', { task_id: t.id, operation: 'pause' }); await refresh(); })}>暂停业务写入</button><button disabled={op.busy || !agents.some(a => a.id === t.agent_id)} onClick={() => void op.run(async () => { const resumed = await host.resourceAction('control', { task_id: t.id, operation: 'resume' }); await launch(resumed as unknown as Task); await refresh(); })}>恢复并启动原 Agent</button></div>}<p className="muted">暂停会拒绝后续结果提交。停止模型运行请使用 Agent 卡的停止按钮；恢复保留原输入与已保存结果。</p></div>))}
    {tab === 'batches' && state.batches.map(b => <div key={b.id} className="box"><strong>{b.id.slice(0, 8)} · {label(b.status)}</strong><p>当前保留 {b.article_ids.length} 篇 · 采集时新增 {b.new_count} 篇</p><details><summary>各来源实际结果</summary><pre>{JSON.stringify(b.results, null, 2)}</pre></details></div>)}
    {tab === 'reports' && (!state.reports.length ? <p className="muted">日报会在所有专题与独立新闻校验完成后保存在这里。</p> : state.reports.map(r => <div key={r.id} className="box"><strong>{r.headline}</strong><p>{r.start} — {r.end}</p><button onClick={() => void op.run(async () => setReport(await host.resourceAction('view', { report_id: r.id }) as unknown as Report))}>阅读日报</button></div>))}
    {article && <div className="box"><div className="row"><h3>{article.title}</h3><button onClick={() => setArticle(null)}>关闭文章</button></div><a href={article.url} target="_blank" rel="noreferrer">阅读来源</a>{article.analysis && <><h3>分析摘要</h3><pre>{article.analysis.summary}</pre><p>关键词：{article.analysis.keywords?.join('、')}</p><p>重要度：{article.analysis.importance_score} / 5</p><p>评分理由：{article.analysis.importance_reason}</p></>}<h3>正文</h3><pre>{article.body || article.summary || '来源未提供正文'}</pre></div>}
    {report && <div className="box"><button onClick={() => setReport(null)}>关闭日报</button><pre>{report.content}</pre></div>}
  </Shell>;
}

function Source({ card, host }: PluginViewProps) {
  const op = useOperation();
  const [source, setSource] = useState(String(card.config.source ?? 'aiera')), [limit, setLimit] = useState(Number(card.config.limit ?? 20));
  useEffect(() => { setSource(String(card.config.source ?? 'aiera')); setLimit(Number(card.config.limit ?? 20)); }, [card.config]);
  return <Shell title={card.name} description="固定程序爬虫。连接新闻库后，从新闻库选择来源并采集。" error={op.error} notice={op.notice}><div className="box"><div className="grid"><label>来源<select value={source} onChange={e => setSource(e.target.value)}><option value="aiera">Aiera 秒追</option><option value="qbitai">量子位</option></select></label><label>每次最多篇数<input type="number" min={1} max={100} value={limit} onChange={e => setLimit(Number(e.target.value))} /></label></div><p className="muted">日期范围由新闻库本次采集操作指定，按北京时间筛选；同一来源 ID 或文章地址重复时保留原文章。</p><button disabled={op.busy} className="primary" onClick={() => void op.run(async () => { await host.updateConfig({ source, limit }); op.setNotice('新闻源设置已保存'); })}>保存新闻源</button></div></Shell>;
}

function Mail({ card, host }: PluginViewProps) {
  const op = useOperation();
  const [config, setConfig] = useState(card.config), [secret, setSecret] = useState(''), [state, setState] = useState<MailState>({ local_credential: false, local_save_supported: false, deliveries: [], active: false });
  const [libraries, setLibraries] = useState<Linked[]>([]), [libraryId, setLibraryId] = useState(''), [reports, setReports] = useState<Report[]>([]), [reportId, setReportId] = useState(''), [preview, setPreview] = useState<Preview | null>(null), [confirm, setConfirm] = useState(false);
  const [history, setHistory] = useState<Preview | null>(null);
  const readReports = useCallback(async (id: string) => {
    if (!id || !host.dataSources) return;
    const data = await host.dataSources.read(id, { schema_id: 'reports', columns: ['id', 'headline', 'start', 'end'], limit: 100 });
    setReports((data.rows ?? []).map(row => ({ id: String(row[0]), headline: String(row[1]), start: String(row[2]), end: String(row[3]) })));
  }, [host]);
  const refresh = useCallback(async () => {
    const [current, connected] = await Promise.all([host.resourceAction('mail_status', {}), host.dataSources?.list()]);
    setState(current as unknown as MailState); setLibraries(connected?.sources.filter(s => s.type === `${P}.library`) ?? []);
    if (libraryId && connected?.sources.some(s => s.id === libraryId)) await readReports(libraryId);
  }, [host, libraryId, readReports]);
  useEffect(() => { setConfig(card.config); setPreview(null); }, [card.config]);
  useEffect(() => { let active = true; const tick = () => { if (active) void refresh().catch(e => { if (active) op.setError(String(e)); }); }; tick(); const timer = setInterval(tick, 4000); const unsub = host.dataSources?.subscribe(tick); return () => { active = false; clearInterval(timer); unsub?.(); }; }, [refresh]);
  useEffect(() => { setReports([]); setReportId(''); setPreview(null); setConfirm(false); if (!libraryId) return; let active = true; void host.dataSources?.read(libraryId, { schema_id: 'reports', columns: ['id', 'headline', 'start', 'end'], limit: 100 }).then(data => { if (active) setReports((data.rows ?? []).map(row => ({ id: String(row[0]), headline: String(row[1]), start: String(row[2]), end: String(row[3]) }))); }).catch(e => { if (active) op.setError(String(e)); }); return () => { active = false; }; }, [libraryId, host, libraries.map(l => l.id).join(',')]);
  const change = (key: string, value: unknown) => { setConfig(c => ({ ...c, [key]: value })); setPreview(null); setConfirm(false); };
  return <Shell title={card.name} description="从已连接新闻库选择日报，预览后手动发送。生成日报和发送邮件是两个独立操作。" error={op.error} notice={op.notice}>
    <div className="box"><h3>SMTP 设置</h3><div className="grid">{[['host', 'SMTP 主机'], ['username', '登录账号'], ['sender', '发件邮箱']].map(([key, text]) => <label key={key}>{text}<input value={String(config[key] ?? '')} onChange={e => change(key, e.target.value)} /></label>)}<label>端口<input type="number" min={1} max={65535} value={Number(config.port ?? 465)} onChange={e => change('port', Number(e.target.value))} /></label><label>安全连接<select value={String(config.security ?? 'ssl')} onChange={e => change('security', e.target.value)}><option value="ssl">SSL / TLS</option><option value="starttls">STARTTLS</option></select></label><label>收件人（每行一个）<textarea value={(config.recipients as string[] ?? []).join('\n')} onChange={e => change('recipients', e.target.value.split('\n'))} /></label><label>后端密钥引用<input value={String(config.secret_ref ?? 'NEWS_SMTP_PASSWORD')} onChange={e => change('secret_ref', e.target.value)} /></label></div><button className="primary" disabled={op.busy || state.active} onClick={() => void op.run(async () => { await host.updateConfig({ ...config, recipients: (config.recipients as string[] ?? []).map(s => s.trim()).filter(Boolean) }); op.setNotice('SMTP 设置已保存，请重新选择日报预览。'); })}>保存邮件设置</button>
      <div className="divider"><label>SMTP 授权码<input type="password" autoComplete="new-password" value={secret} onChange={e => setSecret(e.target.value)} /></label><p className="muted">本机状态：{state.local_credential ? '已加密保存' : '未保存'}。Windows 下使用当前用户的 DPAPI 加密；也可使用上面的宿主密钥引用。本机授权码优先。</p><div className="row"><button disabled={op.busy || !secret || !state.local_save_supported || state.active} onClick={() => void op.run(async () => { await host.resourceAction('save_secret', { value: secret }, true); setSecret(''); await refresh(); op.setNotice('授权码已加密保存'); })}>加密保存授权码</button><button disabled={op.busy || !state.local_credential || state.active} onClick={() => void op.run(async () => { await host.resourceAction('save_secret', { value: null }, true); setSecret(''); await refresh(); })}>移除本机授权码</button></div></div>
    </div>
    <div className="box"><h3>选择日报</h3><div className="grid"><label>已连接新闻库<select value={libraryId} onChange={e => setLibraryId(e.target.value)}><option value="">选择新闻库</option>{libraries.map(l => <option key={l.id} value={l.id}>{l.name} · {l.id.slice(0, 8)}</option>)}</select></label><label>已保存日报<select value={reportId} onChange={e => { setReportId(e.target.value); setPreview(null); setConfirm(false); }}><option value="">选择日报</option>{reports.map(r => <option key={r.id} value={r.id}>{r.headline} · {r.start}</option>)}</select></label></div>{!libraries.length && <p className="muted">请在画布建立「邮件系统 → 新闻库」连接。</p>}<div className="row"><button disabled={op.busy || !reportId || state.active} onClick={() => void op.run(async () => { setPreview(await host.resourceAction('preview_mail', { library_id: libraryId, report_id: reportId }) as unknown as Preview); setConfirm(false); })}>预览本次邮件</button><button disabled={op.busy} onClick={() => void op.run(refresh)}>刷新</button></div></div>
    {preview && <div className="box"><h3>{preview.subject}</h3><p>发件人：{preview.config.sender}<br />收件人：{preview.config.recipients.join('、')}</p><pre>{preview.content}</pre><label className="check"><input type="checkbox" checked={confirm} onChange={e => setConfirm(e.target.checked)} />已核对本次内容和收件人，确认发送</label><button className="primary" disabled={!confirm || op.busy || state.active} onClick={() => void op.run(async () => { await host.resourceAction('send_mail', { preview_id: preview.id, request_id: requestId() }, true); setPreview(null); setConfirm(false); await refresh(); op.setNotice('已创建发送记录。SMTP 接受不保证进入收件箱；结果不确定时请人工核查。'); })}>发送邮件</button></div>}
    <h3>发送记录</h3><button disabled={!state.active || op.busy} onClick={() => void op.run(async () => { await host.resourceAction('cancel', {}); op.setNotice('已请求取消；SMTP 提交开始后需等待确定结果。'); })}>取消发送</button>{state.deliveries.map(d => <div className="box" key={d.id}><strong>{label(d.status)}</strong><p>{d.recipients.join('、')} · {d.created_at}</p>{d.error && <p>{d.error}</p>}<button disabled={op.busy} onClick={() => void op.run(async () => { const value = await host.resourceAction('mail_snapshot', { delivery_id: d.id }); setHistory(value.preview as unknown as Preview); })}>查看发送快照</button>{d.status === 'uncertain' && <p className="error">请先核查 SMTP 服务端或收件箱，避免重复发送。本次记录不会自动重试。</p>}</div>)}
    {history && <div className="box"><button onClick={() => setHistory(null)}>关闭发送快照</button><h3>{history.subject}</h3><p>{history.config.sender} → {history.config.recipients.join('、')}</p><pre>{history.content}</pre></div>}
  </Shell>;
}

function PreviewCard({ card, host }: PluginViewProps) {
  return <Shell title={card.name} description={card.type.endsWith('.library') ? '文章 · 分析 · 日报' : card.type.endsWith('.source') ? `${card.config.source} · 每次最多 ${card.config.limit} 篇` : 'SMTP 配置 · 预览 · 手动发送'}><button onClick={() => host.openWorkspace(card.id)}>打开工作台</button></Shell>;
}

function guarded(View: (props: PluginViewProps) => ReactNode) {
  return function StorageGuard(props: PluginViewProps) {
    const [result, setResult] = useState<{ ready: boolean; message: string } | null>(null);
    useEffect(() => {
      let active = true;
      setResult(null);
      void props.host.resourceAction('storage_status', {}).then(value => {
        if (active) setResult(value as unknown as { ready: boolean; message: string });
      }).catch(error => { if (active) setResult({ ready: false, message: String(error) }); });
      return () => { active = false; };
    }, [props.host, props.card.id]);
    if (!result?.ready) return <Shell title={props.card.name} description="新闻工作台" error={result?.message}><p>{result ? '原卡片仍保留在当前画布中。' : '正在检查卡片存储…'}</p></Shell>;
    return <View {...props} />;
  };
}

const plugin: FrontendPlugin = { apiVersion: 1, views: { preview: guarded(PreviewCard), library: guarded(Library), source: guarded(Source), mail: guarded(Mail) } };
export default plugin;
