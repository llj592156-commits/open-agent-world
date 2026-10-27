"""Pending batches are selected by saved IDs, not by a completion-count offset."""
import json

import pytest
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.errors import PermissionDeniedError, ResourceValidationError
from backend.world.models import CardCreate, EdgeCreate
from backend.tests.test_invocation_logs import native
from oaw_pack_news_agents import models, store
from oaw_pack_news_agents.service import WORK
from test_analysis_responses import model_visible
from test_workflow import action, analysis_result, article, read_articles, seed, setup, task, tool


@pytest.mark.asyncio
async def test_pending_retries_noncontiguous_failures_and_never_reissues_saved_ids(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=12)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    assert "mode=pending" in work["prompt"]
    initial = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending", limit=10)
    ids = [a["id"] for a in initial["articles"]]
    assert ids == work["article_ids"][:10] and len(ids) == 10
    assert "next_offset" not in initial and initial["next_action"] == "read_articles"
    assert initial["pending_count"] == 12 and initial["blocked_count"] == 0
    saved_ids = {ids[i] for i in (0, 2, 3, 5, 7, 9)}
    await read_articles(provider, agent, library, work["id"], ids)
    results = [analysis_result(key) if key in saved_ids else dict(analysis_result(key), keywords=["无效"]) for key in ids]
    receipt = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=results)
    assert receipt["completed"] == 6 and receipt["pending_count"] == 6
    assert receipt["next_action"] == "read_pending" and receipt["status"] == "active"
    failed_ids = [key for key in ids if key not in saved_ids]
    assert receipt["remaining_article_ids"] == failed_ids
    next_batch = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending", limit=10)
    expected = failed_ids + work["article_ids"][10:]
    assert [a["id"] for a in next_batch["articles"]] == expected
    assert all(not a["completed"] for a in next_batch["articles"])
    assert not saved_ids.intersection(next_batch["remaining_article_ids"])
    assert model_visible(native, "news_task", next_batch)[0] == 0
    # Reading alone does not consume work or burn validation attempts.
    repeated = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending", limit=10)
    assert repeated == next_batch
    await read_articles(provider, agent, library, work["id"], expected)
    done = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result(key) for key in expected])
    assert done["completed"] == done["total"] == 12 and done["pending_count"] == 0
    assert done["status"] == "completed" and done["next_action"] == "stop"
    assert model_visible(native, "news_submit_analysis", done)[0] == 0
    empty = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending")
    assert empty["articles"] == [] and empty["next_action"] == "stop"


@pytest.mark.asyncio
async def test_pending_skips_exhausted_ids_and_stops_for_review_after_other_work(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    blocked_id = work["article_ids"][0]
    invalid = dict(analysis_result(blocked_id), keywords=["无效"])
    for _ in range(3):
        await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[invalid])
    batch = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending")
    assert [a["id"] for a in batch["articles"]] == work["article_ids"][1:]
    assert batch["blocked_count"] == 1 and batch["pending_count"] == 2
    assert batch["requires_review"] and batch["next_action"] == "read_articles"
    await read_articles(provider, agent, library, work["id"], [a["id"] for a in batch["articles"]])
    done = await tool(provider, agent, library, "submit_analysis", task_id=work["id"],
                      results=[analysis_result(a["id"]) for a in batch["articles"]])
    assert done["status"] == "active" and done["completed"] == 2
    assert done["pending_count"] == 0 and done["blocked_count"] == 1
    assert done["next_action"] == "requires_review"
    for _ in range(2):
        empty = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending")
        assert empty["articles"] == [] and empty["next_action"] == "requires_review"
    ordinary = await tool(provider, agent, library, "task", task_id=work["id"], offset=0, limit=1)
    assert ordinary["blocked_article_ids"] == [blocked_id]
    assert ordinary["analysis_attempts"][blocked_id] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_only", [False, True])
async def test_pending_is_confined_to_original_beijing_date_snapshot(environment, selected_only):
    services, business, library, source, agent, edge = await setup(environment)
    dates = ["2026-10-23T15:59:59+00:00", "2026-10-23T16:00:00+00:00",
             "2026-10-24T15:59:59+00:00", "2026-10-24T16:00:00+00:00"]
    with store.connect(business.entry(library.id)["path"]) as db:
        for index, published in enumerate(dates):
            value = article(index)
            value["published_at"] = published
            store.put(db, "article", value)
    work = await task(services, library, agent, **({"article_ids": ["a1"]} if selected_only else {}))
    expected = {"a1"} if selected_only else {"a1", "a2"}
    assert set(work["article_ids"]) == expected
    with store.connect(business.entry(library.id)["path"]) as db:
        later = article(4)
        store.put(db, "article", later)
        changed = store.get(db, "article", "a1")
        changed["body"] = "任务创建后的正文变化"
        store.put(db, "article", changed)
    provider = WorldAgentCapabilityProvider(services)
    batch = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending", limit=20)
    assert {a["id"] for a in batch["articles"]} == expected
    material = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a1")
    assert material["body"] == article(1)["body"]


@pytest.mark.asyncio
async def test_pending_obeys_response_budget_and_uses_only_current_task_results(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=12, analyzed=True)
    with store.connect(business.entry(library.id)["path"]) as db:
        for value in store.all_records(db, "article"):
            value.update(body="较长的冻结新闻正文。" * 1000, summary="来源摘要。" * 1500, content_status="full")
            store.put(db, "article", value)
    # Reanalysis explicitly includes articles analyzed by a previous task.
    work = await task(services, library, agent, pending_only=False)
    provider = WorldAgentCapabilityProvider(services)
    seen = []
    for _ in range(12):
        batch = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending", limit=20)
        assert len(json.dumps(batch, ensure_ascii=False)) <= 7000
        assert model_visible(native, "news_task", batch)[0] == 0
        ids = [a["id"] for a in batch["articles"]]
        assert ids and not set(ids).intersection(seen)
        assert all("body" not in a and not a["read_complete"] for a in batch["articles"])
        await read_articles(provider, agent, library, work["id"], ids)
        seen.extend(ids)
        receipt = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result(key) for key in ids])
        assert receipt["pending_count"] == 12 - len(seen)
        if receipt["status"] == "completed":
            break
    assert seen == work["article_ids"] and receipt["completed"] == 12


@pytest.mark.asyncio
async def test_pending_validation_ownership_pause_and_page_compatibility(environment):
    assert models.ReadTask(task_id="t").mode == "page"
    with pytest.raises(ValueError, match="offset"):
        models.ReadTask(task_id="t", mode="pending", offset=6)
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    old_page = await tool(provider, agent, library, "task", task_id=work["id"], offset=1, limit=1)
    explicit_page = await tool(provider, agent, library, "task", task_id=work["id"], mode="page", offset=1, limit=1)
    assert old_page == explicit_page
    assert old_page["articles"][0]["id"] == work["article_ids"][1] and old_page["next_offset"] == 2
    other = await services.create_card(CardCreate(type="agent"))
    await services.create_edge(EdgeCreate(source=other.id, target=library.id, relationship=WORK))
    with pytest.raises(PermissionDeniedError):
        await tool(provider, other, library, "task", task_id=work["id"], mode="pending")
    digest = await task(services, library, agent, "digest")
    with pytest.raises(ResourceValidationError, match="pending"):
        await tool(provider, agent, library, "task", task_id=digest["id"], mode="pending")
    digest_page = await tool(provider, agent, library, "task", task_id=digest["id"], offset=0, limit=1)
    assert digest_page["articles"][0]["id"] == digest["article_ids"][0] and digest_page["next_offset"] == 1
    await action(services, library, "control", task_id=work["id"], operation="pause")
    paused = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending")
    assert paused["status"] == "paused" and paused["articles"] == [] and paused["next_action"] == "stop"
    await action(services, library, "control", task_id=work["id"], operation="resume")
    resumed = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending")
    assert len(resumed["articles"]) == 3 and resumed["next_action"] == "read_articles"
