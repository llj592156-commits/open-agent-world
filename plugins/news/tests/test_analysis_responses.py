"""Compact analysis responses survive the real host archive/projection path."""
import asyncio
import json

import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from backend.agents.context import ContextBudget
from backend.agents.model_observation import ModelTrace
from backend.agents.request_window import RequestWindow
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.tests.test_invocation_logs import native
from oaw_pack_news_agents import store
from test_workflow import action, analysis_result, read_articles, seed, setup, task, tool


def model_visible(native, name, result):
    trace = ModelTrace(asyncio.Queue(), checkpoint_store=native[-1])
    archive = trace.invocations
    call_id = store.uid()
    invocation = archive.start_tool("agent", call_id, 0, name, {})
    archive.finish_tool(invocation, result)
    # Reload from the real sorted JSON archive, just as RequestWindow does.
    raw = archive.records("tools")[invocation]["response"]
    request = LlmRequest(contents=[
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(id=call_id, name=name, args={}))]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(id=call_id, name=name, response=raw))]),
    ])
    window = RequestWindow(ContextBudget(100000, 512), trace, "agent")
    changed = window.project_results(request)
    return changed, request.contents[-1].parts[0].function_response.response


@pytest.mark.asyncio
async def test_analysis_pages_obey_size_budget_without_skipping_frozen_articles(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=25)
    with store.connect(business.entry(library.id)["path"]) as db:
        for item in store.all_records(db, "article"):
            item.update(body="冻结文章正文。" * 700, summary="来源摘要。" * 1500,
                        content_status="full", analysis={"summary": "旧结果，不作为本次输入。" * 1000})
            store.put(db, "article", item)
    work = await task(services, library, agent, pending_only=False)
    provider = WorldAgentCapabilityProvider(services)
    offset, seen, pages = 0, [], []
    while offset is not None:
        page = await tool(provider, agent, library, "task", task_id=work["id"], offset=offset, limit=20)
        assert len(json.dumps(page, ensure_ascii=False)) <= 7000
        changed, visible = model_visible(native, "news_task", page)
        assert changed == 0 and visible == page
        assert page["total"] == 25 and page["status"] == "active"
        assert "results" not in page and "input" not in page and "prompt" not in page
        assert page["articles"] and len(page["articles"]) <= 20
        assert all(a["body_length"] == 4900 and not a["completed"] and not a["read_complete"] for a in page["articles"])
        assert all(not {"analysis", "body", "summary", "body_truncated"}.intersection(a) for a in page["articles"])
        ids = [a["id"] for a in page["articles"]]
        assert page["remaining_article_ids"] == ids
        seen.extend(ids)
        pages.append(page)
        if page["next_offset"] is not None:
            assert page["next_offset"] == offset + len(ids)
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) == 25
    with store.connect(business.entry(library.id)["path"]) as db:
        frozen = store.get(db, "task", work["id"])
        assert seen == [a["id"] for a in frozen["articles"]]
        assert all(len(a["body"]) == 4900 and len(a["summary"]) == 7500 for a in frozen["articles"])
    # Prove that this fixture exercises projection when given the old large shape.
    oversized = dict(business.task_view(frozen), articles=frozen["articles"])
    assert model_visible(native, "news_task", oversized)[0] == 1
    assert len(pages) > 1


@pytest.mark.asyncio
async def test_submission_and_completed_read_are_short_but_full_results_stay_saved(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=12)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    results = [dict(analysis_result(f"a{n}", "完整分析摘要。" * 80), importance_reason="评分依据。" * 60) for n in range(12)]
    await read_articles(provider, agent, library, work["id"], work["article_ids"])
    receipt = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=results)
    changed, visible = model_visible(native, "news_submit_analysis", receipt)
    assert changed == 0 and visible["status"] == "completed"
    assert visible["completed"] == visible["total"] == 12
    assert "results" not in receipt and len(json.dumps(receipt, ensure_ascii=False)) < 2000
    done = await tool(provider, agent, library, "task", task_id=work["id"], limit=20)
    assert model_visible(native, "news_task", done)[0] == 0
    assert done["status"] == "completed" and done["completed"] == 12
    assert done["articles"] == [] and done["next_offset"] is None
    assert len(json.dumps(done, ensure_ascii=False)) < 1000
    replay = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=results)
    assert replay == receipt
    with store.connect(business.entry(library.id)["path"]) as db:
        saved = store.get(db, "task", work["id"])
        assert saved["results"] == {item["article_id"]: item for item in results}
    view = await action(services, library, "view")
    assert view["tasks"][0]["results"] == saved["results"]


@pytest.mark.asyncio
async def test_partial_progress_and_errors_are_scoped_to_returned_page(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=3)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    invalid = dict(analysis_result("a1"), keywords=["重复", "重复"])
    await read_articles(provider, agent, library, work["id"], work["article_ids"])
    for _ in range(3):
        receipt = await tool(provider, agent, library, "submit_analysis", task_id=work["id"],
                             results=[analysis_result("a0"), invalid, {"article_id": "outside"}])
    assert model_visible(native, "news_submit_analysis", receipt)[0] == 0
    assert receipt["status"] == "active" and receipt["completed"] == 1 and receipt["total"] == 3
    assert receipt["requires_review"] and receipt["blocked_article_ids"] == ["a1"]
    assert receipt["analysis_attempts"]["a1"] == 3
    assert receipt["analysis_errors"]["a1"]["fields"] == ["keywords"]
    assert receipt["submission_errors"] == [{"index": 2, "code": "article_outside_task"}]
    assert "outside" not in receipt["remaining_article_ids"]
    with store.connect(business.entry(library.id)["path"]) as db:
        frozen = store.get(db, "task", work["id"])
    for index, article in enumerate(frozen["articles"]):
        page = await tool(provider, agent, library, "task", task_id=work["id"], offset=index, limit=1)
        assert page["requires_review"]
        assert page["articles"][0]["completed"] == (article["id"] == "a0")
        assert page["blocked_article_ids"] == (["a1"] if article["id"] == "a1" else [])
        assert page["remaining_article_ids"] == (["a2"] if article["id"] == "a2" else [])


@pytest.mark.asyncio
async def test_escaped_body_is_absent_from_roster_and_frozen_body_is_readable(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=1)
    original = "\x01\n\"\\正文" * 2000
    with store.connect(business.entry(library.id)["path"]) as db:
        article = store.get(db, "article", "a0")
        article.update(body=original, summary="\x01" * 600)
        store.put(db, "article", article)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    page = await tool(provider, agent, library, "task", task_id=work["id"], limit=20)
    assert len(json.dumps(page, ensure_ascii=False)) <= 7000
    assert model_visible(native, "news_task", page)[0] == 0
    item = page["articles"][0]
    assert "body" not in item and "summary" not in item and item["body_length"] == len(original)
    assert not item["read_complete"] and page["next_offset"] is None
    chunk = await tool(provider, agent, library, "article", task_id=work["id"], article_id="a0", offset=0, length=300)
    assert chunk["body"] == original[:300] and chunk["next_offset"] == 300


@pytest.mark.asyncio
async def test_many_validation_errors_keep_receipt_bounded_and_full_errors_persist(environment, native):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=20)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    results = [dict(analysis_result(f"a{n}"), **{f"unexpected-{i}-" + "x" * 1000: 1 for i in range(12)}) for n in range(20)]
    receipt = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=results)
    assert len(json.dumps(receipt, ensure_ascii=False)) < 7000
    assert model_visible(native, "news_submit_analysis", receipt)[0] == 0
    assert receipt["errors_truncated"] and receipt["completed"] == 0 and receipt["status"] == "active"
    # An omitted diagnostic remains available on its own task page.
    omitted = next(key for key in receipt["remaining_article_ids"] if key not in receipt["analysis_errors"])
    with store.connect(business.entry(library.id)["path"]) as db:
        saved = store.get(db, "task", work["id"])
    assert len(saved["analysis_errors"]) == 20
    index = next(i for i, a in enumerate(saved["articles"]) if a["id"] == omitted)
    page = await tool(provider, agent, library, "task", task_id=work["id"], offset=index, limit=1)
    assert omitted in page["analysis_errors"] and page["analysis_attempts"][omitted] == 1
