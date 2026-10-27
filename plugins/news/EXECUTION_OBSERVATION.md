# 已有执行观察 SDK 接入

版本：news 0.5.6；OAW Plugin API 仍为 1.33，前端 API 仍为 1。只修改本插件，不新增或修改宿主 SDK、HTTP 接口、运行引擎。

## 配置与行为

1. 保留 **Agent → 新闻库** 的「新闻分析与日报」连接，它授予八个新闻工具。
2. 如需额外查看运行记录，可选建立 **新闻库 → Agent** 的 **Observe execution** 连接。新闻库声明已有的 `core.execution-viewer` trait，使用宿主已有 `core.execution-source` 关系；观察连接只允许读取执行信息，**不是分析或生成日报的启动条件**。
3. 重启后端、刷新页面，打开新闻库。在「Agent 运行观察」中查看当前会话的运行编号、开始时间、状态与错误。
4. 新闻库调用已有 `host.executionSources.list/read/subscribe`。运行事件触发刷新，四秒轮询补偿遗漏；状态同步通过 news 自己的 desktop-only 资源操作保存。观察轮询与业务页面刷新独立，缺少 SDK、连接、权限或请求阻塞都不影响原生 Agent 启动与业务刷新。关闭页面不运行观察器，重新打开会重新读取。

新闻库声明宿主已有的 session 状态策略，让 SDK 使用宿主选中的会话。这个状态命名空间不承载新闻业务数据；文章、任务、日报仍来自原卡片 SQLite，继续共享，不按会话拆库。切换会话只改变能观察的运行；某个绑定运行未出现在当前会话中时保留上次状态并提示未知。

## 任务与运行的关联

现有 `host.runAgent()` 返回 `Promise<void>`，不返回运行编号；本插件没有改动它。

Agent 成功访问自己的任务时，插件用宿主提供的 `actor_id` 记录服务端首次访问时间 `agent_activity_at`。页面必须先读取这份业务记录，再读取执行快照，再把两者交给插件同步。后端检查任务 attempt 和时间令牌未变，避免较早快照错误关联后来才被访问的任务。

自动关联只用于配置为串行（`max_concurrent_runs=1`）的 Agent，并且必须同时满足：

- 完整快照中的原生 `kind=agent, role=run` 节点，`actor_id` 为执行者，`execution_id` 与节点 ID 相同；不拿工具、计划、子 Agent 或上一轮保留的执行图冒充 Run。
- 首次实际工具访问时间落在恰好一个运行区间内。
- 快照没有截断、分页、格式错误或上一轮图标记。

这是一种有条件的区间关联，不是启动回执。并行 Agent、没有工具访问的失败、旧任务和多个候选运行不自动猜测。任务中提供「确认关联的 Agent 运行」，由用户按名称、编号与时间选择。首次工具调用前失败的运行也可这样关联。宿主若在创建 Run 前拒绝启动，且吞掉启动异常，则不会出现可供关联的运行；保留待关联提示，查看宿主错误提示后暂停或重试。

观察只读取宿主当前会话和当前运行提供者的投影，不能突破会话、连接与投影保留范围。缺失记录、断开连接、查询失败或切换会话均不等于运行失败。

## 业务状态与权限

- 已关联的 Run 变为 `failed/cancelled/interrupted`，未完成业务标为「已中断」。
- 原生 Run 成功但业务结果未交齐，同样标为「已中断」，提示恢复；不会把 Run 成功当作业务成功。
- 已提交结果、冻结输入、单篇尝试额度保留；已经完成的业务不会因随后 Run 失败而降级。
- 恢复递增业务 attempt，清除旧运行关联和工具访问时间。已关联运行尚未结束时，须先在原生 Agent 卡停止并刷新。
- `sync_execution`、`bind_execution` 仅供桌面界面调用，没有 Agent capability；后端重新检查新闻工作和观察两条连接。它们接收前端通过 SDK 读取的观察结果，只允许更新关联与中断状态，不能保存分析结果、生成日报或标记业务完成。
- 仅保存任务当前 attempt 的运行引用和简要状态，不复制宿主运行日志，也不查询宿主私有 HTTP 接口。

## 验证

```powershell
node scripts/typecheck.mjs
node scripts/test-execution.mjs
../../backend/.venv/Scripts/python.exe -m pytest tests --basetemp .cache/a-new-test-directory
node scripts/build-frontend.mjs
../../backend/.venv/Scripts/python.exe scripts/build-pack.py
```

测试使用隔离资料目录和确定性模拟，不请求真实模型或投递邮件。最终应确认 `git diff --exit-code`，并且宿主 Git 状态仅显示原有的 `?? plugins/news/`。
