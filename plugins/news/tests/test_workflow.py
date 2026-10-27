import asyncio
from threading import Event
from uuid import uuid4
import pytest
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.errors import ConflictError, PermissionDeniedError, ResourceValidationError
from backend.node_resources import ResourceActionRequest, invoke_resource_action
from backend.world.models import CardCreate, CardPatch, EdgeCreate
from open_agent_world.plugin_api import NodeResourceContext
from oaw_pack_news_agents import PREFIX
from oaw_pack_news_agents import digest, models, store
from oaw_pack_news_agents.service import WORK, SOURCE, MAIL


async def action(services, node, name, confirmed=False, **args):
    return await invoke_resource_action(services, node.id, name, ResourceActionRequest(arguments=args, confirm=confirmed))


async def setup(environment):
    services, business = environment
    library = await services.create_card(CardCreate(type=PREFIX + ".library"))
    source = await services.create_card(CardCreate(type=PREFIX + ".source"))
    agent = await services.create_card(CardCreate(type="agent", name="同名 Agent"))
    await services.create_edge(EdgeCreate(source=library.id, target=source.id, relationship=SOURCE))
    edge = await services.create_edge(EdgeCreate(source=agent.id, target=library.id, relationship=WORK))
    return services, business, library, source, agent, edge


def article(index, summary=False):
    return {"id": f"a{index}", "title": f"新闻 {index}", "url": f"https://aiera.com.cn/asi-item.html?id=abc{index}",
            "external_id": f"abc{index}", "source": "aiera", "published_at": "2026-10-24T09:00:00+08:00",
            "summary": "来源已经提供的文章摘要", "body": "单篇文章详细正文，仅供本篇分析。",
            "analysis": {"summary": "已经保存且足够详细的独立文章分析摘要"} if summary else None}


def analysis_result(key, summary="这是依据单篇文章材料生成的完整独立摘要。"):
    return {"article_id": key, "summary": summary, "keywords": ["模型", "代码生成", "开放权重"],
            "importance_score": 4, "importance_reason": "开放权重便于开发者使用与评估，具有技术应用价值。"}


def seed(business, library, count=3, analyzed=False):
    with store.connect(business.entry(library.id)["path"]) as db:
        for n in range(count):
            store.put(db, "article", article(n, analyzed))


async def task(services, library, agent, kind="analysis", **extra):
    return await action(services, library, "create_task", kind=kind, agent_id=agent.id, start="2026-10-24", end="2026-10-24", request_id=uuid4().hex, **extra)


async def tool(provider, agent, library, name, **args):
    tools = {t.name: t for t in await provider.list_tools(agent.id)}
    return await provider.invoke_tool(agent.id, tools["news_" + name].capability_id, {"target": library.id, **args})


async def read_articles(provider, agent, library, task_id, article_ids):
    for key in article_ids:
        args = {"task_id": task_id, "article_id": key}
        for _ in range(100):
            material = await tool(provider, agent, library, "article", **args)
            if material["read_complete"]:
                break
            args = material["next_read"]["arguments"]
        else:
            pytest.fail("article reading did not finish")


@pytest.mark.asyncio
async def test_three_cards_native_tools_ownership_and_revocation(environment):
    services, business, library, source, agent, edge = await setup(environment)
    catalog = services.plugins.catalog()
    assert {n.id for n in catalog.node_types if n.plugin_id == PREFIX} == {PREFIX + "." + key for key in ("library", "source", "mail")}
    seed(business, library)
    provider = WorldAgentCapabilityProvider(services)
    work = await task(services, library, agent)
    result = await tool(provider, agent, library, "task", task_id=work["id"], limit=2)
    assert len(result["articles"]) == 2 and result["next_offset"] == 2
    assert "body" not in result["articles"][0] and result["articles"][0]["read_offset"] == 0
    imposter = await services.create_card(CardCreate(type="agent", name=agent.name))
    await services.create_edge(EdgeCreate(source=imposter.id, target=library.id, relationship=WORK))
    with pytest.raises(PermissionDeniedError):
        await tool(provider, imposter, library, "task", task_id=work["id"])
    await services.update_card(agent.id, CardPatch(name="任意改名"))
    await tool(provider, agent, library, "task", task_id=work["id"])
    stale = next(t for t in await provider.list_tools(agent.id) if t.name == "news_task")
    await services.delete_edge(edge.id)
    with pytest.raises(PermissionDeniedError):
        await provider.invoke_tool(agent.id, stale.capability_id, {"target": library.id, "task_id": work["id"]})
    with pytest.raises(PermissionDeniedError):
        await task(services, library, agent)


@pytest.mark.asyncio
async def test_analysis_partial_pause_resume_frozen_inputs_and_replay(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    provider = WorldAgentCapabilityProvider(services)
    work = await task(services, library, agent)
    result = analysis_result("a0", "文章零独立分析，事实以此文章为准。")
    await read_articles(provider, agent, library, work["id"], ["a0"])
    saved = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[result])
    assert saved["completed"] == 1 and saved["status"] == "active"
    await action(services, library, "control", task_id=work["id"], operation="pause")
    with pytest.raises(ResourceValidationError):
        await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[result])
    with store.connect(business.entry(library.id)["path"]) as db:
        changed = store.get(db, "article", "a1")
        changed["body"] = "后来的变化"
        store.put(db, "article", changed)
    await action(services, library, "control", task_id=work["id"], operation="resume")
    frozen = await tool(provider, agent, library, "task", task_id=work["id"])
    material = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a1")
    assert material["body"] != "后来的变化"
    await read_articles(provider, agent, library, work["id"], ["a2"])
    remaining = [analysis_result(key, f"这是 {key} 文章的独立分析摘要，完整保存。") for key in ("a1", "a2")]
    done = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=remaining)
    assert done["status"] == "completed"
    assert (await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=remaining))["status"] == "completed"
    with pytest.raises(ResourceValidationError):
        await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a1", "这是另一个不同的摘要，禁止覆盖。")])


@pytest.mark.asyncio
async def test_digest_stages_coverage_standalone_and_saved_report(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, analyzed=True)
    work = await task(services, library, agent, "digest")
    provider = WorldAgentCapabilityProvider(services)
    frozen = await tool(provider, agent, library, "task", task_id=work["id"])
    assert all("body" not in a for a in frozen["articles"])
    subjects = [{"article_id": key, "company": "英伟达" if key == "a0" else "NVIDIA" if key == "a1" else "", "model": ""} for key in ("a0", "a1", "a2")]
    with pytest.raises(ResourceValidationError, match="missing"):
        await tool(provider, agent, library, "submit_subjects", task_id=work["id"], subjects=subjects[:1])
    grouped = await tool(provider, agent, library, "submit_subjects", task_id=work["id"], subjects=subjects)
    assert [s["kind"] for s in grouped["sections"]] == ["topic", "standalone"]
    independent = grouped["sections"][1]
    assert grouped["section_results"][independent["id"]]["generated_by"] == "program"
    first = grouped["sections"][0]
    with pytest.raises(ResourceValidationError, match="duplicates"):
        await tool(provider, agent, library, "submit_section", task_id=work["id"], section_id=first["id"], title="专题", summary="足够完整的专题总结，包含事实。", developments=[{"title": "事件", "detail": "足够完整的事件描述，包含事实。", "article_ids": [*first["article_ids"], first["article_ids"][0]]}])
    for section in grouped["sections"]:
        if section["kind"] == "standalone":
            continue
        await tool(provider, agent, library, "submit_section", task_id=work["id"], section_id=section["id"], title="每日具体进展", summary="具体进展总结，保持每篇文章事实边界。", developments=[{"title": key, "detail": "单独事件的具体报道事实和进展，未混入其他文章。", "article_ids": [key]} for key in section["article_ids"]])
    report = await tool(provider, agent, library, "finish_digest", task_id=work["id"], headline="今日 IT 新闻", overview="今天新闻覆盖公司产品与独立新闻事件，以下逐条展开。")
    assert len(report["article_ids"]) == 3 and report["content"].count("来源：") == 3
    assert (await action(services, library, "view"))["reports"][0]["id"] == report["id"]


@pytest.mark.asyncio
async def test_collection_real_entry_dedupe_zero_new_and_revocation(environment, monkeypatch):
    services, business, library, source, agent, edge = await setup(environment)
    entered, release = Event(), Event()
    def crawler(config, first, before, event):
        entered.set()
        assert release.wait(5)
        return [{k: v for k, v in article(0).items() if k not in {"id", "analysis"}}], {"scanned": 1, "invalid": 0, "date_matched": 1, "truncated": False}
    monkeypatch.setattr("oaw_pack_news_agents.sources.collect", crawler)
    args = dict(source_ids=[source.id], start="2026-10-24", end="2026-10-24", request_id=uuid4().hex)
    batch = await action(services, library, "collect", **args)
    assert await asyncio.to_thread(entered.wait, 5)
    assert (await action(services, library, "collect", **args))["id"] == batch["id"]
    # The host mutation lock is free while the crawler is blocked.
    await asyncio.wait_for(services.create_card(CardCreate(type="text")), 1)
    with pytest.raises(ConflictError):
        await services.delete_card(library.id)
    release.set()
    await wait_job(business, library.id)
    view = await action(services, library, "view")
    assert view["total"] == 1 and view["batches"][0]["new_count"] == 1
    await action(services, library, "collect", **{**args, "request_id": uuid4().hex})
    await wait_job(business, library.id)
    assert (await action(services, library, "view"))["batches"][0]["new_count"] == 0
    assert (await task(services, library, agent))["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["cancel", "disconnect"])
async def test_collection_cancellation_or_disconnection_discards_uncommitted_results(environment, monkeypatch, operation):
    services, business, library, source, agent, edge = await setup(environment)
    entered, release = Event(), Event()
    def crawler(config, first, before, event):
        entered.set()
        assert release.wait(5)
        return [{k: v for k, v in article(0).items() if k not in {"id", "analysis"}}], {}
    monkeypatch.setattr("oaw_pack_news_agents.sources.collect", crawler)
    await action(services, library, "collect", source_ids=[source.id], start="2026-10-24", end="2026-10-24", request_id=uuid4().hex)
    assert await asyncio.to_thread(entered.wait, 5)
    if operation == "cancel":
        await action(services, library, "cancel")
    else:
        link = next(e for e in services.world.list_edges_from(library.id) if e.relationship == SOURCE)
        await services.delete_edge(link.id)
    release.set()
    await wait_job(business, library.id)
    state = await action(services, library, "view")
    assert state["total"] == 0 and state["batches"][0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_agent_cannot_forge_inputs_or_cross_library_article_read(environment):
    services, business, library, source, agent, edge = await setup(environment)
    other = await services.create_card(CardCreate(type=PREFIX + ".library"))
    seed(business, library)
    seed(business, other)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    assert (await tool(provider, agent, library, "article", task_id=work["id"], article_id="a0", length=5))["next_offset"] == 5
    with pytest.raises(ResourceValidationError):
        await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[{"article_id": "a0", "summary": "这是完整摘要，尝试伪造身份。"}], agent_id="forged", authorized=True)
    with pytest.raises(PermissionDeniedError):
        await tool(provider, agent, library, "article", task_id=work["id"], article_id="outside")
    with pytest.raises(PermissionDeniedError):
        projected = next(t for t in await provider.list_tools(agent.id) if t.name == "news_article")
        await provider.invoke_tool(agent.id, projected.capability_id, {"target": other.id, "task_id": work["id"], "article_id": "a0"})


async def wait_job(business, key):
    for _ in range(300):
        if not business.active_job(key):
            return
        await asyncio.sleep(.01)
    pytest.fail("worker did not settle")


def test_grouping_product_ownership_and_generic_subjects():
    articles = [article(n) for n in range(4)]
    subjects = [{"article_id": "a0", "company": "", "model": "GPT-5"}, {"article_id": "a1", "company": "OpenAI", "model": ""}, {"article_id": "a2", "company": "AI", "model": "模型"}, {"article_id": "a3", "company": "大模型", "model": ""}]
    enriched, sections = digest.group(articles, subjects)
    assert enriched[0]["company"] == "OpenAI"
    assert sections[0]["article_ids"] == ["a0", "a1"] and len(sections) == 3


@pytest.mark.parametrize("args", [{"start": "2026-10-25", "end": "2026-10-24"}, {"start": "2026-01-01", "end": "2026-10-24"}])
def test_date_validation(args):
    with pytest.raises(ValueError):
        models.Window(**args)
