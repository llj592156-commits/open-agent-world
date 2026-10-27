"""Desktop deletion is scoped, confirmed, atomic, and consistent with snapshots."""
import pytest

from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.errors import PermissionDeniedError, ResourceValidationError
from backend.node_resources import ResourceActionRequest, invoke_resource_action
from backend.world.models import CardCreate
from oaw_pack_news_agents import PREFIX, models, store
from test_workflow import action, analysis_result, article, read_articles, seed, setup, task, tool


async def saved_report(services, library, agent, provider, ids):
    work = await task(services, library, agent, "digest", article_ids=ids)
    await tool(provider, agent, library, "submit_subjects", task_id=work["id"],
               subjects=[{"article_id": key, "company": "", "model": ""} for key in ids])
    report = await tool(provider, agent, library, "finish_digest", task_id=work["id"], headline="测试新闻日报",
                        overview="这是测试日期内依据已保存新闻摘要生成的完整日报总览，不补充材料之外的事实。")
    return work, report


@pytest.mark.asyncio
async def test_selected_deletion_removes_related_snapshots_and_preserves_other_news(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    provider = WorldAgentCapabilityProvider(services)
    analysis = await task(services, library, agent)
    await read_articles(provider, agent, library, analysis["id"], analysis["article_ids"])
    await tool(provider, agent, library, "submit_analysis", task_id=analysis["id"], results=[analysis_result(key) for key in analysis["article_ids"]])
    affected, removed_report = await saved_report(services, library, agent, provider, ["a0"])
    retained, retained_report = await saved_report(services, library, agent, provider, ["a2"])
    # Unrelated active work is safe to retain when deleting another article.
    unrelated = await task(services, library, agent, article_ids=["a2"], pending_only=False)
    with store.connect(business.entry(library.id)["path"]) as db:
        for key, ids in (("b1", ["a0", "a1"]), ("b2", ["a2"])):
            store.put(db, "batch", {"id": key, "status": "completed", "article_ids": ids, "new_count": len(ids), "results": []})
    preview = await action(services, library, "preview_delete", scope="selected", article_ids=["a0"])
    assert {k: v for k, v in preview.items() if k != "token"} == {
        "scope": "selected", "article_count": 1, "task_count": 2, "report_count": 1, "batch_count": 1}
    assert (await action(services, library, "view"))["total"] == 3  # Preview is read-only.
    removed = await action(services, library, "delete_articles", confirmed=True, scope="selected",
                           article_ids=["a0"], expected_token=preview["token"])
    assert removed == {"deleted_articles": 1, "deleted_tasks": 2, "deleted_reports": 1,
                       "deleted_batches": 0, "updated_batches": 1, "remaining_articles": 2}
    view = await action(services, library, "view")
    assert {a["id"] for a in view["articles"]} == {"a1", "a2"}
    assert all(a["analysis"] for a in view["articles"])
    assert {t["id"] for t in view["tasks"]} == {retained["id"], unrelated["id"]}
    assert {r["id"] for r in view["reports"]} == {retained_report["id"]}
    assert next(b for b in view["batches"] if b["id"] == "b1")["article_ids"] == ["a1"]
    assert next(b for b in view["batches"] if b["id"] == "b1")["new_count"] == 2
    assert services.world.get_card(library.id).type == PREFIX + ".library"
    assert services.world.get_card(source.id).type == PREFIX + ".source"
    assert any(e.id == edge.id for e in services.world.list_edges_from(agent.id))


@pytest.mark.asyncio
async def test_clear_all_removes_library_records_and_preserves_mail_and_configuration(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    provider = WorldAgentCapabilityProvider(services)
    await saved_report(services, library, agent, provider, ["a0"])
    paused = await task(services, library, agent)
    await action(services, library, "control", task_id=paused["id"], operation="pause")
    mail = await services.create_card(CardCreate(type=PREFIX + ".mail"))
    mail_path = business.entry(mail.id)["path"]
    with store.connect(mail_path) as db:
        store.put(db, "preview", {"id": "mail-preview", "library_id": library.id, "content": "已保存邮件快照"})
    secret_file = mail_path / "smtp.dpapi"
    secret_file.write_bytes(b"isolated-test-credential")
    original_config = dict(services.world.get_card(mail.id).config)
    with store.connect(business.entry(library.id)["path"]) as db:
        store.put(db, "batch", {"id": "batch", "status": "completed", "article_ids": ["a0", "a1", "a2"], "new_count": 3})
    preview = await action(services, library, "preview_delete", scope="all")
    assert preview["article_count"] == 3 and preview["task_count"] == 2 and preview["report_count"] == 1
    removed = await action(services, library, "delete_articles", confirmed=True, scope="all", expected_token=preview["token"])
    assert removed["remaining_articles"] == 0 and removed["deleted_batches"] == 1
    view = await action(services, library, "view")
    assert view == {"total": 0, "articles": [], "tasks": [], "batches": [], "reports": []}
    with store.connect(mail_path) as db:
        assert store.get(db, "preview", "mail-preview")["content"] == "已保存邮件快照"
    assert secret_file.read_bytes() == b"isolated-test-credential"
    assert dict(services.world.get_card(mail.id).config) == original_config


@pytest.mark.asyncio
async def test_deletion_is_desktop_only_and_requires_exact_confirmed_preview(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    selection = {"scope": "selected", "article_ids": ["a0"]}
    preview = await action(services, library, "preview_delete", **selection)
    payload = {**selection, "expected_token": preview["token"]}
    with pytest.raises(PermissionDeniedError):
        await action(services, library, "delete_articles", **payload)
    with pytest.raises(ResourceValidationError, match="已变化"):
        await action(services, library, "delete_articles", confirmed=True, **{**payload, "expected_token": "0" * 64})
    provider = WorldAgentCapabilityProvider(services)
    assert not any("delete" in t.name for t in await provider.list_tools(agent.id))
    grant = services.capabilities.derive(agent.id).capabilities[0]
    for name, args in (("preview_delete", selection), ("delete_articles", payload)):
        with pytest.raises(PermissionDeniedError):
            await invoke_resource_action(services, library.id, name, ResourceActionRequest(arguments=args, confirm=True), capability=grant)
    with store.connect(business.entry(library.id)["path"]) as db:
        changed = store.get(db, "article", "a0")
        changed["body"] = "预览后改变的文章"
        store.put(db, "article", changed)
    with pytest.raises(ResourceValidationError, match="已变化"):
        await action(services, library, "delete_articles", confirmed=True, **payload)
    assert (await action(services, library, "view"))["total"] == 3


@pytest.mark.asyncio
async def test_new_records_and_dependencies_invalidate_clear_all_or_selected_preview(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    preview = await action(services, library, "preview_delete", scope="all")
    with store.connect(business.entry(library.id)["path"]) as db:
        store.put(db, "article", article(3))
    with pytest.raises(ResourceValidationError, match="已变化"):
        await action(services, library, "delete_articles", confirmed=True, scope="all", expected_token=preview["token"])
    selected = await action(services, library, "preview_delete", scope="selected", article_ids=["a0"])
    new_task = await task(services, library, agent, article_ids=["a0"])
    await action(services, library, "control", task_id=new_task["id"], operation="pause")
    with pytest.raises(ResourceValidationError, match="已变化"):
        await action(services, library, "delete_articles", confirmed=True, scope="selected", article_ids=["a0"], expected_token=selected["token"])
    view = await action(services, library, "view")
    assert view["total"] == 4 and len(view["tasks"]) == 1


@pytest.mark.asyncio
async def test_collection_or_affected_active_task_blocks_deletion_even_after_preview(environment, monkeypatch):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    preview = await action(services, library, "preview_delete", scope="selected", article_ids=["a0"])
    monkeypatch.setattr(business, "active_job", lambda _: True)
    with pytest.raises(ResourceValidationError, match="采集"):
        await action(services, library, "delete_articles", confirmed=True, scope="selected", article_ids=["a0"], expected_token=preview["token"])
    monkeypatch.setattr(business, "active_job", lambda _: False)
    with store.connect(business.entry(library.id)["path"]) as db:
        store.put(db, "batch", {"id": "starting", "status": "running", "article_ids": []})
    with pytest.raises(ResourceValidationError, match="采集"):
        await action(services, library, "preview_delete", scope="all")
    with store.connect(business.entry(library.id)["path"]) as db:
        store.put(db, "batch", {"id": "starting", "status": "completed", "article_ids": []})
    work = await task(services, library, agent, article_ids=["a0"])
    with pytest.raises(ResourceValidationError, match="暂停"):
        await action(services, library, "preview_delete", scope="selected", article_ids=["a0"])
    await action(services, library, "control", task_id=work["id"], operation="pause")
    new_preview = await action(services, library, "preview_delete", scope="selected", article_ids=["a0"])
    await action(services, library, "control", task_id=work["id"], operation="resume")
    with pytest.raises(ResourceValidationError, match="暂停"):
        await action(services, library, "delete_articles", confirmed=True, scope="selected", article_ids=["a0"], expected_token=new_preview["token"])
    assert (await action(services, library, "view"))["total"] == 3


@pytest.mark.asyncio
async def test_empty_selection_is_never_clear_all_and_orphan_history_can_be_cleared(environment):
    for args in ({}, {"scope": "all", "article_ids": ["a0"]}):
        with pytest.raises(ValueError):
            models.DeleteSelection(**args)
    services, business, library, source, agent, edge = await setup(environment)
    provider = WorldAgentCapabilityProvider(services)
    empty_digest = await task(services, library, agent, "digest")
    assert empty_digest["status"] == "completed"
    preview = await action(services, library, "preview_delete", scope="all")
    assert preview["article_count"] == 0 and preview["task_count"] == preview["report_count"] == 1
    await action(services, library, "delete_articles", confirmed=True, scope="all", expected_token=preview["token"])
    seed(business, library)
    with pytest.raises(ResourceValidationError, match="不存在"):
        await action(services, library, "preview_delete", scope="selected", article_ids=["unknown"])
    duplicate = await action(services, library, "preview_delete", scope="selected", article_ids=["a0", "a0"])
    assert duplicate["article_count"] == 1
    assert (await action(services, library, "view"))["total"] == 3
