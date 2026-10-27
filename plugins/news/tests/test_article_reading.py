"""Full-body delivery is enforced independently of model prompt compliance."""
import json

import pytest
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.errors import PermissionDeniedError, ResourceValidationError
from backend.world.models import CardCreate, EdgeCreate
from backend.tests.test_invocation_logs import native
from oaw_pack_news_agents import store
from oaw_pack_news_agents.service import WORK
from test_analysis_responses import model_visible
from test_workflow import action, analysis_result, read_articles, seed, setup, task, tool


@pytest.mark.asyncio
async def test_large_articles_do_not_fill_task_roster_with_body_or_summary(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=20)
    with store.connect(business.entry(library.id)["path"]) as db:
        for article in store.all_records(db, "article"):
            article.update(body="完整正文。" * 10000, summary="来源摘要。" * 1500, content_status="full")
            store.put(db, "article", article)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    for mode in ("pending", "page"):
        roster = await tool(provider, agent, library, "task", task_id=work["id"], mode=mode, limit=20)
        assert len(roster["articles"]) == 20
        assert all(not {"body", "summary", "body_truncated"}.intersection(a) for a in roster["articles"])
        assert all(a["body_length"] == 50000 and a["read_offset"] == 0 and not a["read_complete"] for a in roster["articles"])
        assert roster["completed"] == 0 and roster["next_action"] == "read_articles"
        assert roster["next_read"]["arguments"]["target"] == library.id
        assert len(json.dumps(roster, ensure_ascii=False)) <= 7000
        assert model_visible(native, "news_task", roster)[0] == 0


@pytest.mark.asyncio
async def test_missing_middle_and_overlapping_reads_cannot_bypass_mixed_submission_guard(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    long_body = '正文\n"\\' * 3000
    with store.connect(business.entry(library.id)["path"]) as db:
        article = store.get(db, "article", "a1")
        article.update(body=long_body, summary="来源摘要。" * 1500, content_status="full")
        store.put(db, "article", article)
        empty = store.get(db, "article", "a2")
        empty.update(body="", summary="", content_status="unavailable")
        store.put(db, "article", empty)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    denied = await tool(provider, agent, library, "submit_analysis", task_id=work["id"],
                        results=[analysis_result(key) for key in ("a0", "a1", "a2")])
    assert denied["completed"] == 0 and denied["analysis_attempts"] == {}
    assert all(error["code"] == "article_not_read" for error in denied["analysis_errors"].values())
    assert denied["next_action"] == "read_articles" and denied["next_read"]["arguments"]["offset"] == 0
    short = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a0")
    assert short["read_complete"] and short["summary"] and short["next_read"] is None
    tail = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a1", offset=len(long_body) - 50, length=50)
    assert tail["next_offset"] is None and not tail["read_complete"]
    assert tail["next_read"]["arguments"]["offset"] == 0
    mixed = await tool(provider, agent, library, "submit_analysis", task_id=work["id"],
                       results=[analysis_result("a0"), analysis_result("a1")])
    assert mixed["completed"] == 1 and mixed["analysis_errors"]["a1"] == {"code": "article_not_read", "offset": 0}
    prefix = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a1", length=20000)
    assert 0 < len(prefix["body"]) < len(long_body) and prefix["summary_truncated"]
    assert prefix["body"] == long_body[:len(prefix["body"])]
    assert len(json.dumps(prefix, ensure_ascii=False)) <= 7000
    assert model_visible(native, "news_article", prefix)[0] == 0
    overlap = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a1", offset=0, length=20)
    assert overlap["next_read"]["arguments"]["offset"] == len(prefix["body"])
    current = prefix
    for _ in range(30):
        if current["read_complete"]:
            break
        current = await tool(provider, agent, library, "article", **current["next_read"]["arguments"])
        assert current["body"] == long_body[current["offset"]:current["offset"] + len(current["body"])]
        assert len(json.dumps(current, ensure_ascii=False)) <= 7000
        assert model_visible(native, "news_article", current)[0] == 0
    assert current["read_complete"]
    with store.connect(business.entry(library.id)["path"]) as db:
        saved = store.get(db, "task", work["id"])
        assert saved["article_reads"]["a1"] == [[0, len(long_body)]]
        assert len(saved["results"]) == 1 and "a1" not in saved["analysis_attempts"]
    # Empty material also requires a tool read, not a fabricated completeness flag.
    partial = await tool(provider, agent, library, "submit_analysis", task_id=work["id"],
                         results=[analysis_result("a1"), analysis_result("a2")])
    assert partial["completed"] == 2 and partial["analysis_errors"]["a2"]["code"] == "article_not_read"
    empty = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a2")
    assert empty["body"] == "" and empty["content_status"] == "unavailable" and empty["read_complete"]
    done = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a2")])
    assert done["status"] == "completed" and done["completed"] == 3
    assert "article_reads" not in (await action(services, library, "view"))["tasks"][0]


@pytest.mark.asyncio
async def test_resume_requires_new_delivery_for_unsaved_items_but_keeps_completed_replay(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=2)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    await read_articles(provider, agent, library, work["id"], work["article_ids"])
    original = analysis_result("a0")
    await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[original])
    await action(services, library, "control", task_id=work["id"], operation="pause")
    await action(services, library, "control", task_id=work["id"], operation="resume")
    roster = await tool(provider, agent, library, "task", task_id=work["id"], mode="pending")
    assert [a["id"] for a in roster["articles"]] == ["a1"] and roster["articles"][0]["read_offset"] == 0
    denied = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[original, analysis_result("a1")])
    assert denied["completed"] == 1 and denied["analysis_errors"]["a1"]["code"] == "article_not_read"
    await read_articles(provider, agent, library, work["id"], ["a1"])
    done = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a1")])
    assert done["status"] == "completed"
    # A pre-upgrade completed task has no delivery ledger; identical saved-result
    # replay remains valid and never rewrites its stored analyses.
    with store.connect(business.entry(library.id)["path"]) as db:
        old = store.get(db, "task", work["id"])
        old.pop("article_reads")
        store.put(db, "task", old)
    replay = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[original])
    assert replay["status"] == "completed" and replay["completed"] == 2
    with pytest.raises(ResourceValidationError):
        await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a0", "不同的新摘要")])


@pytest.mark.asyncio
async def test_desktop_reads_do_not_credit_agent_and_summary_only_material_is_readable(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=1)
    summary = "只有来源摘要可用。" * 1000
    with store.connect(business.entry(library.id)["path"]) as db:
        article = store.get(db, "article", "a0")
        article.update(body="", summary=summary, content_status="partial")
        store.put(db, "article", article)
    work = await task(services, library, agent)
    desktop = await action(services, library, "article", task_id=work["id"], article_id="a0")
    assert desktop["body"] and not desktop["read_complete"]
    provider = WorldAgentCapabilityProvider(services)
    other = await services.create_card(CardCreate(type="agent"))
    await services.create_edge(EdgeCreate(source=other.id, target=library.id, relationship=WORK))
    with pytest.raises(PermissionDeniedError):
        await tool(provider, other, library, "article", task_id=work["id"], article_id="a0")
    denied = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a0")])
    assert denied["completed"] == 0 and denied["next_read"]["arguments"]["offset"] == 0
    await read_articles(provider, agent, library, work["id"], ["a0"])
    with store.connect(business.entry(library.id)["path"]) as db:
        saved = store.get(db, "task", work["id"])
        assert saved["article_reads"]["a0"] == [[0, len(summary)]]
    done = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a0")])
    assert done["status"] == "completed"


@pytest.mark.asyncio
async def test_reader_uses_actual_body_bounds_without_a_120000_character_ceiling(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=1)
    with store.connect(business.entry(library.id)["path"]) as db:
        article = store.get(db, "article", "a0")
        article["body"] = "文" * 130001
        store.put(db, "article", article)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    tail = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a0", offset=130000, length=1)
    assert tail["body"] == "文" and tail["next_offset"] is None and not tail["read_complete"]
    assert tail["next_read"]["arguments"]["offset"] == 0
    with pytest.raises(ResourceValidationError, match="offset"):
        await tool(provider, agent, library, "article", task_id=work["id"], article_id="a0", offset=130002)
