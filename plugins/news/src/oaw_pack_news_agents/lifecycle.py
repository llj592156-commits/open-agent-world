import asyncio
import sqlite3
from open_agent_world.plugin_api import ConflictError, NodeLifecycleHandler, NodeLifecycleTransaction
from pydantic import ValidationError
from . import models, store


class Bind(NodeLifecycleTransaction):
    def __init__(self, service, context, node, create=False):
        self.service, self.context, self.node, self.create = service, context, node, create
        self.previous = service.nodes.get(node.id)
        self.created = False

    async def commit(self):
        if self.create and not self.created:
            path = self.context.resources.node_storage_path(self.node.id)
            if path.exists():
                raise ConflictError("存储目录已存在；请使用新卡片 ID")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.mkdir()
            self.created = True
            store.initialize(path)
        self.service.bind(self.context, self.node)

    async def rollback(self, error):
        with self.service.lock:
            if self.previous is None:
                self.service.nodes.pop(self.node.id, None)
            else:
                self.service.nodes[self.node.id] = self.previous
        if self.created:
            store.remove_files(self.context.resources.node_storage_path(self.node.id))
            self.created = False


class Delete(NodeLifecycleTransaction):
    def __init__(self, service, context, node):
        self.service, self.context, self.node = service, context, node

    async def finalize(self):
        with self.service.lock:
            self.service.nodes.pop(self.node.id, None)
            self.service.unavailable.pop(self.node.id, None)
        store.remove_files(self.context.resources.node_storage_path(self.node.id))


class Lifecycle(NodeLifecycleHandler):
    def __init__(self, service):
        self.service = service

    async def prepare_create(self, context, node, request):
        return Bind(self.service, context, node, True)

    async def prepare_update(self, context, current, updated, request):
        self.service.entry(current.id)
        if self.service.active_job(current.id):
            raise ConflictError("网络任务执行期间不能更改配置；请取消后等待任务结束")
        return Bind(self.service, context, updated)

    async def prepare_delete(self, context, node):
        if self.service.active_job(node.id):
            raise ConflictError("请先取消网络任务并等待结束，再删除卡片")
        return Delete(self.service, context, node)

    async def prepare_delete_recovery(self, context, node, *, plugin_version, payload):
        return Delete(self.service, context, node)

    async def on_startup(self, context, node):
        path = context.resources.node_storage_path(node.id)
        # A new format only. Never create/migrate an old profile silently.
        if not (path / store.FILE).is_file():
            self.service.disable(node.id, "此卡片没有新版新闻存储，可能来自旧版插件。请新建同类卡片使用；原有配置和数据保留，不会自动迁移或清空。")
            return
        try:
            config = {"library": models.LibraryConfig, "source": models.SourceConfig, "mail": models.MailConfig}[node.type.rsplit('.', 1)[1]]
            config.model_validate(node.config)
        except ValidationError:
            self.service.disable(node.id, "此卡片配置不符合新版新闻格式。请新建同类卡片使用；原有配置和数据保留。")
            return
        try:
            store.validate(path)
            self.recover(path)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            self.service.disable(node.id, "此卡片的新闻存储无法读取或版本不受支持。请保留原数据以便检查；可新建同类卡片继续使用。")
            return
        self.service.bind(context, node)

    @staticmethod
    def recover(path):
        with store.connect(path) as db:
            for kind in ("task", "batch", "delivery"):
                for item in store.all_records(db, kind):
                    if kind == "task" and item["status"] == "active":
                        item["status"] = "paused"
                        item["last_control"] = "host_restart"
                    elif kind == "batch" and item["status"] == "running":
                        item["status"] = "interrupted"
                    elif kind == "delivery" and item["status"] in {"queued", "sending"}:
                        item["status"] = "uncertain" if item["phase"] == "smtp_submission" else "interrupted"
                    else:
                        continue
                    store.put(db, kind, item)

    async def on_shutdown(self, context, node):
        await asyncio.to_thread(self.service.shutdown, node.id)
