"""Three cards, one native-Agent relationship, no custom runtime provider."""
from open_agent_world.plugin_api import (
    CapabilityDefinition, CapabilityGrantDefinition, NodeDataSource, NodePresentation,
    NodeResourceAction, NodeTypeDefinition, PackDefinition, PluginDescriptor, RelationshipDefinition, ScopedStateSpec,
)
from . import models, store
from .lifecycle import Lifecycle
from .service import Service, PREFIX, WORK, SOURCE, MAIL


class NewsPlugin:
    descriptor = PluginDescriptor(id=PREFIX, version="0.5.6", plugin_api_version="1.33",
                                  name="新闻工作台", description="新闻库、固定新闻源、手动邮件发送；复用原生 Agent")

    def __init__(self):
        self.service = Service()

    def register(self, registration):
        service = self.service
        tools = {
            "prepare_analysis": (models.PrepareAnalysis, service.prepare_analysis, "Start ARTICLE ANALYSIS from a user's date request in conversation. If no analysis task_id is supplied, call this FIRST. NEVER use news_prepare_digest for article analysis. Supply explicit start/end YYYY-MM-DD inclusive in Beijing time; ask about ambiguous year or target library. Host assigns the task to YOU and freezes pending articles including available bodies. Then news_task(mode=pending, no offset) for the roster, news_article for EVERY listed article until read_complete=true, analyze and news_submit_analysis. Same inputs reuse saved progress and fixed per-article attempts even after partial submissions; paused tasks stay paused. status=no_work means nothing pending: stop without inventing a task ID. Does not create a digest, run another Agent, collect news or send mail."),
            "prepare_digest": (models.PrepareDigest, service.prepare_digest, "Start a NEWS DIGEST REPORT from a user's date request in conversation. For article analysis use news_prepare_analysis INSTEAD. If no digest task_id was provided, call this FIRST instead of asking the user for an internal task ID. Supply explicit start/end YYYY-MM-DD (inclusive, Beijing time); choose a connected target library, ask which one if ambiguous. Freezes the library's saved summaries and assigns the task to YOU using host identity. Returns a task ID for news_task -> news_submit_subjects -> news_submit_section -> news_finish_digest. It does not run another Agent or send mail. Identical input reuses your task and saved progress; paused tasks stay paused and must be resumed from the library. Completed tasks return the saved report. Changed source inputs create a new snapshot. Empty dates save an empty report. NEVER submit news_submit_analysis results to this digest task."),
            "article": (models.ReadArticle, service.article, "Read an assigned analysis article's frozen source summary and available body. news_task contains NO body or source summary: call this for EVERY listed article before submitting. Source-summary previews are marked summary_truncated; if no body exists the full source summary is used as the available body. offset/length are characters; length is only a maximum, actual chunks respect the response-size budget. Follow next_read.arguments until read_complete=true; next_offset=null alone does NOT prove all earlier ranges were returned. Independent articles may be read in parallel. The backend records the actual returned intervals for the current task attempt; repeats and overlapping ranges do not fill gaps. Empty/unavailable material still needs one read. Resume starts a new reading attempt. No articles outside this Agent's assigned task are accessible."),
            "task": (models.ReadTask, service.task, "For ARTICLE ANALYSIS use mode=pending, limit<=20, no offset. Returns a bounded roster with IDs, titles, body_length, content_status, read_complete and read_offset, NO BODY OR SOURCE SUMMARY. The library excludes saved IDs and exhausted attempts. next_action=read_articles means call news_article for every unread listed article, using next_read.arguments as a concrete first call and each article's read_offset for independent parallel reads. Complete the current batch's reading, analysis and submission BEFORE fetching another batch. analyze_batch means its material was already provided; read_pending means fetch the next pending batch; requires_review means only exhausted items remain, report and stop; stop means report status and stop. pending_count/blocked_count cover the whole task; remaining IDs and diagnostics cover this batch only. Reading does not complete articles. Ordinary mode=page (default) preserves offset pagination for inspection; follow next_offset, never completed count. Digest uses page mode only and still receives frozen titles and summaries; read remaining_section_ids, standalone news is saved automatically."),
            "submit_analysis": (models.SubmitAnalysis, service.submit_analysis, "Save separate analyses for up to 20 task articles ONLY AFTER news_article has returned all available body ranges in this task attempt (read_complete=true). Missing material rejects that item with article_not_read and next_read instructions, without consuming its result-validation retry budget; valid siblings are saved. summary<=600 characters, 3-5 distinct keywords (each<=30), importance_score 1-5, nonempty importance_reason<=300. Pass results as an actual JSON array, not a string. Returns compact global completed/total/pending_count/blocked_count and batch diagnostics. next_action=read_articles means complete the missing reads; read_pending means news_task(mode=pending, no offset); requires_review means report exhausted items and stop; status=completed means all results are saved, finish without another read. Empty remaining_article_ids covers only this batch. Max 3 result-validation submissions per article, fixed at creation. Completed results are immutable; identical replay remains safe even after resume or upgrade. For errors_truncated use page mode for individual diagnostics."),
            "submit_subjects": (models.Subjects, service.submit_subjects, "Digest stage 1: submit exactly one primary company and specific model per task article. Empty strings mean unknown. Do not use generic domains as subjects or infer ownership. Program fixes known product ownership then groups companies first, models second; unrelated articles become standalone sections."),
            "submit_section": (models.SubmitSection, service.submit_section, "Digest stage 2: write one program-assigned TOPIC section_id at a time. Distinct events require separate developments; repeated reporting of one event may share a development. References must cover every section article exactly once. Backend limits: title 2-100 characters, summary 10-200, detail 10-300, summary+all details <=1600. Style targets: titles <=30, summary <=150, usually 300-600 characters per topic. Standalone news is rendered from saved summaries by the program, never resubmit it."),
            "finish_digest": (models.FinishDigest, service.finish_digest, "Digest stage 3: submit headline and full-day overview after all topic sections are saved. Backend limits headline 2-80, overview 20-800 characters; style targets headline <=30 and overview 120-400. Program checks exact coverage, renders citations and saves the report in the library. Never sends mail."),
        }
        actions = {}
        for action, (model, handler, description) in tools.items():
            kind = f"{PREFIX}.{action}"
            async def invoke(context, capability, arguments, action=action):
                return await context.node_resource_action(capability, action, arguments)
            registration.register_capability(CapabilityDefinition(kind=kind, tool_name="news_" + action,
                description=description, input_schema=model.model_json_schema(), read_only=action in {"task", "article"}), invoke)
            actions[action] = NodeResourceAction(handler, capability_kind=kind)
        actions.update({name: NodeResourceAction(handler) for name, handler in {
            "view": service.library_view, "collect": service.collect, "cancel": service.cancel_collection,
            "create_task": service.create_task, "control": service.control,
            "preview_delete": service.preview_delete, "delete_articles": service.delete_articles,
            "sync_execution": service.sync_execution, "bind_execution": service.bind_execution,
        }.items()})

        def schemas(context):
            source = service.entry(context.node_id)["node"].type.endswith(".source")
            fields = [{"name": name, "type": "string"} for name in (("source", "limit") if source else ("id", "headline", "start", "end", "created_at", "content"))]
            return {"schemas": [{"id": "source" if source else "reports", "label": "新闻源配置" if source else "已保存日报", "kind": "table", "fields": fields}], "truncated": False}

        def read(context, query):
            entry = service.entry(context.node_id)
            if entry["node"].type.endswith(".source"):
                if query.schema_id != "source":
                    raise ValueError("未知数据集")
                columns = ["source", "limit"]
                rows = [[entry["node"].config["source"], str(entry["node"].config["limit"])]]
                truncated = False
            else:
                if query.schema_id != "reports":
                    raise ValueError("未知数据集")
                columns = ["id", "headline", "start", "end", "created_at", "content"]
                with entry["lock"], store.connect(entry["path"]) as db:
                    reports = store.all_records(db, "report")
                rows = [[r.get(key, "") for key in columns] for r in reports[:min(query.limit, 100)]]
                truncated = len(reports) > len(rows)
            selected = query.columns or columns
            if set(selected) - set(columns) or query.aggregate != "none" or query.group_by:
                raise ValueError("此数据集只支持字段选择和限量读取")
            return {"kind": "table", "columns": selected, "rows": [[row[columns.index(key)] for key in selected] for row in rows], "truncated": truncated}

        dataset = NodeDataSource(schemas=schemas, read=read)
        for suffix, label, icon, config, resources, data in (
            ("library", "新闻库", "newspaper", models.LibraryConfig, actions, dataset),
            ("source", "新闻源", "rss", models.SourceConfig, {}, dataset),
            ("mail", "邮件系统", "mail", models.MailConfig, {name: NodeResourceAction(handler) for name, handler in {
                "preview_mail": service.mail_preview, "send_mail": service.mail_send, "mail_status": service.mail_status, "mail_snapshot": service.mail_snapshot,
                "save_secret": service.save_secret, "cancel": service.cancel_collection,
            }.items()}, None),
        ):
            registration.register_node_type(NodeTypeDefinition(
                id=f"{PREFIX}.{suffix}", label=label, description=label + " · 新闻工作台", icon=icon, color="#468a92",
                deck_id=PREFIX, deck_label="新闻工作台", deck_icon="newspaper", default_name=label, default_size=(360, 260),
                default_status="available", statuses=frozenset({"available", "error"}), config_model=config,
                lifecycle=Lifecycle(service), traits=frozenset({f"{PREFIX}.{suffix}", *(["data.source"] if data else []),
                                                              *(["core.execution-viewer"] if suffix == "library" else [])}),
                resource_actions={**resources, "storage_status": NodeResourceAction(service.storage_status)}, data_source=data,
                state=ScopedStateSpec(supported_scopes=("session",), default_scope="session") if suffix == "library" else None,
                deletion_warning="删除卡片将永久删除它的文章、业务任务、日报或发送记录与本机授权码。画布撤销和复制不备份这些数据。",
                frontend={"preview": "preview", "body": suffix, "workspace": suffix},
                presentation=NodePresentation(states=("node", "preview", "inspector", "workspace"), initial="preview", open="workspace")))
        registration.register_relationship(RelationshipDefinition(id=WORK, label="新闻分析与日报", short_label="新闻工作",
            description="原生 Agent 可读取分配给自己的任务，提交分析和日报；不采集、不发信。",
            source_traits=frozenset({"core.agent"}), target_types=frozenset({PREFIX + ".library"}),
            capabilities=tuple(CapabilityGrantDefinition(PREFIX + "." + name) for name in tools)))
        for key, label, source, target in ((SOURCE, "使用新闻源", "library", "source"), (MAIL, "读取新闻库日报", "mail", "library")):
            registration.register_relationship(RelationshipDefinition(id=key, label=label, short_label=label,
                description=label, source_types=frozenset({PREFIX + "." + source}),
                target_types=frozenset({PREFIX + "." + target}), data_read=True))
        registration.register_pack(PackDefinition(id=PREFIX, name="新闻工作台", cards=tuple(PREFIX + "." + key for key in ("library", "source", "mail")),
                                                description="固定采集、原生 Agent 分析和日报、手动邮件发送", accent_color="#468a92"))


def create_plugin():
    return NewsPlugin()
