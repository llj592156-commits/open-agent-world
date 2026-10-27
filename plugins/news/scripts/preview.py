"""Isolated local UI fixture. Synthetic articles; mock model, no SMTP sending.

Run only for development. All files live under this plugin's .cache/preview.
The ordinary product uses OAW's normal startup and needs no separate service.
"""
import asyncio
from dataclasses import replace
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT.parents[1])]

from backend.config import Settings
from backend.main import create_app
from backend.plugins.builtin import create_builtin_registry
from backend.services import create_services
from backend.world.models import CardCreate, EdgeCreate
from oaw_pack_news_agents import create_plugin
from oaw_pack_news_agents import store
from oaw_pack_news_agents.service import PREFIX, SOURCE, WORK, MAIL
import uvicorn


def main():
    plugin = create_plugin()
    registry = create_builtin_registry()
    registry.install(plugin)
    settings = replace(Settings.for_data_root(ROOT / ".cache/preview-051/profile"), agent_runtime="core.mock", application_mode="development")
    services = create_services(settings, plugins=registry)

    async def seed():
        if services.world.list_cards():
            return
        library = await services.create_card(CardCreate(type=PREFIX + ".library", name="新闻库 · 隔离验证", position={"x": 0, "y": 0}))
        source = await services.create_card(CardCreate(type=PREFIX + ".source", name="秒追 · 固定来源", position={"x": -500, "y": 0}))
        mail = await services.create_card(CardCreate(type=PREFIX + ".mail", name="邮件系统 · 隔离验证", position={"x": 500, "y": 0}))
        agent = await services.create_card(CardCreate(type="agent", name="新闻工作 Agent", position={"x": 0, "y": 400}))
        await services.create_edge(EdgeCreate(source=library.id, target=source.id, relationship=SOURCE))
        await services.create_edge(EdgeCreate(source=mail.id, target=library.id, relationship=MAIL))
        await services.create_edge(EdgeCreate(source=agent.id, target=library.id, relationship=WORK))
        with store.connect(plugin.service.entry(library.id)["path"]) as db:
            for i, title in enumerate(("示例：公司发布新模型", "示例：API 价格调整", "示例：浏览器隐私功能更新")):
                store.put(db, "article", {"id": f"sample-{i}", "title": title, "source": "aiera", "external_id": f"sample{i}",
                    "url": "https://example.com/news", "published_at": "2026-10-24T09:00:00+08:00", "summary": "仅用于界面验证的合成新闻摘要。",
                    "body": "这是一篇合成文章，用于验证文章列表、阅读、任务创建与保存，不代表真实报道。",
                    "analysis": {"summary": "这是用于核对迁移字段的合成分析摘要。", "keywords": ["模型", "代码生成", "开放权重"], "importance_score": 4,
                                 "importance_reason": "开放权重便于开发者使用与评估，具有技术应用价值。"} if i == 0 else None})
        print("Isolated UI fixture ready", flush=True)

    asyncio.run(seed())
    services.close()
    registry = create_builtin_registry()
    registry.install(create_plugin())
    services = create_services(settings, plugins=registry)
    uvicorn.run(create_app(settings, services=services), host="127.0.0.1", port=18261, log_level="warning")


if __name__ == "__main__":
    main()
