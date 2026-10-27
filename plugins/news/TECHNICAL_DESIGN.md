# News 0.5.6 重建契约

本文件描述本次新实现；产品决定以 REBUILD_HANDOFF.md 为依据。唯一修改范围为 plugins/news。

## 接口探针结论

| 链路 | 实际公开契约 | 后端约束 |
| --- | --- | --- |
| 库选择 Agent | listCards(['core.agent']) + getAgentCapabilities(id)，过滤原生 agent 与当前库全部工具授权 | create_task 使用生命周期 NodeLifecycleNodes.list_edges_from(agent_id) 验证直接 WORK 关系；宿主已通过 source_traits 匹配原生 Agent |
| 同 Agent 分析/日报 | 一条 WORK 关系声明八个 CapabilityGrantDefinition，包括 prepare_analysis、prepare_digest | tool 调用转发 ctx.node_resource_action，宿主重新检查实时权限，资源 ctx.actor_id 校验任务执行者 |
| 对话请求日报 | prepare_digest 只接受 start/end，使用宿主提供的 ctx.actor_id 固定执行者 | 服务端检查直接 WORK 关系；按执行者、日期和冻结输入哈希复用任务；暂停状态保留，完成时读取原报告；没有 Agent 自报身份、任意启动或发信入口 |
| 对话请求分析 | prepare_analysis 只接受 start/end，只选择待分析文章，类型固定 analysis | 幂等哈希在过滤待分析状态前计算，并排除可变 analysis 结果；部分提交不改变任务身份或尝试额度，空范围不创建任务；错误类型返回对应 prepare 工具指引 |
| 库发现新闻源 | host.dataSources.list，库 → 源的 data_read 关系 | 生命周期提供本插件节点配置快照与实际存储目录；实时检查出边；不信任前端来源配置 |
| 邮件读取日报 | host.dataSources.list/read，邮件 → 库的 data_read 关系 | preview_mail 再核对边与实例类型，从被授权库的后端存储读取原文；不接收前端伪造正文 |
| 启动原生 Agent | host.runAgent(agent_id, prompt) | task 参数冻结；启动失败调用 desktop-only control 暂停；Run ID 没有公开返回值，按业务 ID 区分 |
| 观察原生运行 | host.executionSources.list/read/subscribe；library 声明 core.execution-viewer | 可选的独立 Observe execution 关系，缺失或查询失败不阻断启动与业务刷新；当前会话；完整原生 Run 与串行工具活动时间唯一匹配，否则用户确认；桌面同步不接受业务完成 |
| 网络操作 | NodeResourceAction 创建记录与插件工作线程；生命周期处理取消、删除、关闭与重启 | 不使用 BackgroundJobProvider 冒充通用队列；每实例一个网络任务；独立 SQLite 锁及有界 IO |
| 凭据保存 | desktop-only save_secret 资源操作，Windows DPAPI；resolve_secret 引用备用 | host 没有通用插件密钥写接口，不冒用 Environment Profile；actor/confirmed 后端校验，无 Agent capability |

宿主当前 Plugin API 1.33，前端 API 1。无需新增宿主接口。新闻库的 host 状态策略跟随当前会话以供观察；SQLite 新闻业务数据仍共享。关联规则与边界见 EXECUTION_OBSERVATION.md。唯一有意限制为执行 Agent 需要直接新闻工作连接；前端工具投影可枚举间接授权，但后端创建任务明确要求直接关系。

## 存储与恢复

每卡独立 news-v1.sqlite3；records(kind,id,value) 保存 article、batch、task、report、preview、delivery。SQLite 事务保证每批结果与任务进度一起提交。任务记录冻结输入正文/分析摘要、原执行者、范围和参数；重新采集与重分析不会修改已有任务输入。分析结果和专题结果已保存后不可覆盖，不同任务允许重新分析文章。

新任务协议为 2。分析字段恢复为原版 summary/keywords/importance_score/importance_reason；逐篇验证同批结果，有效项不因无效项丢失。错误字段、单篇提交次数和后端固定三次上限随业务任务持久化，恢复不能重置；未通过的文章始终保留为未完成。长度硬限制与原项目模型校验一致，提示词另保留更紧的写作目标。

Lifecycle.create 可回滚文件与应用内节点索引；update 可回滚配置索引；delete 仅在宿主提交图变更后清理已知文件，finalize 可重试。启动只打开存在的新格式，不迁移旧数据。网络任务没有自动重放：采集中断；SMTP 在提交边界之后记 uncertain；分析/日报回到 paused 供用户恢复。

本插件实例保存自己的节点生命周期记录（卡片副本、公开 storage_path、公开 nodes 接口）。不会缓存、猜测或读取宿主所有卡片的目录。所有 Agent 调用仍经宿主实时 capability 检查，并验证实际 actor。任务参数中的 agent_id 只允许桌面创建入口使用。

采集和 SMTP 工作者没有持住宿主图变更锁。接收任务时验证连接；网络前后、入库/SMTP DATA 前再次核对。关系撤销在网络步骤边界被观察，已经发出的网络请求不能撤回。Agent 工具的授权检查与资源提交则由宿主正常变更锁串行保护。

## 日报

冻结范围内标题与摘要（分析摘要优先、来源摘要回退）→ Agent 提取主体 → 程序保守补充明确产品归属、公司别名归一化、优先公司后模型分组 → 程序按冻结摘要保存独立新闻 → Agent 仅按不可变 topic section_id 撰写并保存 → 校验每个专题的 development 引用恰好覆盖一次 → 校验全部文章无缺失无重复 → 程序渲染日报文本、安全 HTML 与来源引用，保存 report。模型输入投影只有 ID、标题、摘要；主体阶段摘要最多 300 字，专题阶段组内 600 字。空范围直接保存空日报，不启动模型。

## 邮件

后端读取允许的已保存日报，创建含正文 SHA-256、完整配置与目标的预览。发送须 desktop confirmed，设置变化后旧预览失效。每预览最多一条 delivery，重复请求返回原记录。正文进入 SMTP DATA 前持久化 sending/smtp_submission，再开始不可撤回的提交；250 才记 accepted，有拒收地址记 partial，明确拒绝记 failed，网络断开/超时且提交已经开始则 uncertain。关闭时不执行自动重发。

Windows DPAPI 使用操作系统当前用户保护 smtp.dpapi。本机授权码不参与模板、配置、Agent 上下文或数据源；错误只记录异常类型。跨机器/用户迁移须重新输入授权码。非 Windows 可通过宿主设置/环境提供引用，不声称支持本机输入保存。
