"""Regression cases from wechat business behavior, not only happy-path plumbing."""
import pytest
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.errors import ResourceValidationError
from oaw_pack_news_agents import digest, models, store
from test_workflow import action, analysis_result, article, read_articles, seed, setup, task, tool


@pytest.mark.asyncio
async def test_mixed_batch_preserves_valid_items_and_fixed_retry_budget(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    invalid = {**analysis_result("a1"), "keywords": ["重复", "重复", "只有两个"]}
    await read_articles(provider, agent, library, work["id"], work["article_ids"])
    progress = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a0"), invalid, "not-an-object"])
    assert progress["completed"] == 1
    assert progress["analysis_errors"]["a1"]["fields"] == ["keywords"]
    assert progress["submission_errors"] == [{"index": 2, "code": "article_outside_task"}]
    stored = await action(services, library, "view", article_id="a0")
    assert stored["analysis"]["importance_score"] == 4 and stored["analysis"]["importance_reason"]
    assert stored["analysis"]["keywords"] == ["模型", "代码生成", "开放权重"]
    for _ in range(2):
        await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[invalid])
    await action(services, library, "control", task_id=work["id"], operation="pause")
    await action(services, library, "control", task_id=work["id"], operation="resume")
    await read_articles(provider, agent, library, work["id"], ["a2"])
    refused = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a1"), analysis_result("a2")])
    assert refused["completed"] == 2 and refused["blocked_article_ids"] == ["a1"]
    assert refused["analysis_attempts"]["a1"] == 3 and refused["requires_review"]
    assert (await action(services, library, "view", article_id="a1"))["analysis"] is None


@pytest.mark.asyncio
async def test_duplicate_batch_rejects_only_duplicates_and_never_invents_missing_results(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    await read_articles(provider, agent, library, work["id"], work["article_ids"])
    saved = await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[analysis_result("a0"), analysis_result("a0"), analysis_result("a1")])
    assert saved["completed"] == 1 and "results" not in saved
    assert (await action(services, library, "view", article_id="a0"))["analysis"] is None
    assert saved["analysis_errors"]["a0"]["code"] == "model_batch_item_duplicate"
    assert (await tool(provider, agent, library, "task", task_id=work["id"]))["remaining_article_ids"] == ["a2", "a0"]


@pytest.mark.asyncio
async def test_conflicting_replay_does_not_discard_new_valid_siblings(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=2)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    original = analysis_result("a0")
    await read_articles(provider, agent, library, work["id"], work["article_ids"])
    await tool(provider, agent, library, "submit_analysis", task_id=work["id"], results=[original])
    done = await tool(provider, agent, library, "submit_analysis", task_id=work["id"],
                      results=[analysis_result("a1"), analysis_result("a0", "不应覆盖之前已保存结果的不同摘要。")])
    assert done["status"] == "completed" and done["completed"] == 2
    assert "results" not in done
    stored = (await action(services, library, "view", article_id="a0"))["analysis"]
    assert {key: stored[key] for key in original} == original
    assert done["analysis_errors"]["a0"]["code"] == "saved_result_conflict"


@pytest.mark.asyncio
async def test_digest_falls_back_to_source_summary_and_standalone_never_needs_agent_rewrite(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=1, analyzed=False)
    work = await task(services, library, agent, "digest")
    provider = WorldAgentCapabilityProvider(services)
    frozen = await tool(provider, agent, library, "task", task_id=work["id"])
    assert frozen["articles"] == [{"id": "a0", "title": "新闻 0", "summary": "来源已经提供的文章摘要"}]
    grouped = await tool(provider, agent, library, "submit_subjects", task_id=work["id"], subjects=[{"article_id": "a0", "company": "", "model": ""}])
    assert grouped["completed"] == 1
    current = await tool(provider, agent, library, "task", task_id=work["id"])
    assert current["remaining_section_ids"] == []
    with pytest.raises(ResourceValidationError, match="无需 Agent"):
        await tool(provider, agent, library, "submit_section", task_id=work["id"], section_id=grouped["sections"][0]["id"], title="改写独立新闻", summary="这是不应替换掉原摘要的改写结果。", developments=[{"title": "改写新闻", "detail": "这是不应由模型改写的单篇独立新闻。", "article_ids": ["a0"]}])
    report = await tool(provider, agent, library, "finish_digest", task_id=work["id"], headline="独立新闻日报", overview="本次仅收录一篇独立新闻；已有来源摘要之外没有其他可确认的细节。")
    assert "其他新闻" in report["content"] and "来源已经提供的文章摘要" in report["content"]
    assert "<h2>其他新闻</h2>" in report["html"] and "<a href=" in report["html"]


@pytest.mark.asyncio
async def test_empty_digest_is_saved_without_model_execution(environment):
    services, business, library, source, agent, edge = await setup(environment)
    work = await task(services, library, agent, "digest")
    assert work["status"] == "completed" and work["total"] == 0
    report = await action(services, library, "view", report_id=work["report_id"])
    assert "没有收录" in report["overview"] and report["article_ids"] == []


@pytest.mark.asyncio
async def test_digest_model_input_matches_title_summary_scoping(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, count=2, analyzed=True)
    with store.connect(business.entry(library.id)["path"]) as db:
        for n in range(2):
            value = store.get(db, "article", f"a{n}")
            value["analysis"].update(summary="长" * 600, keywords=["不要作为分组输入"])
            store.put(db, "article", value)
    work = await task(services, library, agent, "digest")
    provider = WorldAgentCapabilityProvider(services)
    before = await tool(provider, agent, library, "task", task_id=work["id"])
    assert all(set(a) == {"id", "title", "summary"} and len(a["summary"]) == 300 for a in before["articles"])
    await tool(provider, agent, library, "submit_subjects", task_id=work["id"], subjects=[{"article_id": f"a{n}", "company": "同公司", "model": ""} for n in range(2)])
    after = await tool(provider, agent, library, "task", task_id=work["id"])
    assert all(len(a["summary"]) == 600 for a in after["articles"])


def test_original_lengths_whitespace_keywords_and_scoring_are_enforced():
    original = analysis_result("example")
    assert models.Analysis(**{**original, "summary": " 摘要 ", "importance_reason": " 理由 "}).summary == "摘要"
    for changes in ({"keywords": ["只有", "两个"]}, {"keywords": ["重复", "重复", "同样"]}, {"keywords": ["a" * 31, "b", "c"]},
                    {"summary": "a" * 601}, {"importance_reason": "a" * 301}, {"importance_reason": "  "}, {"importance_score": 6}):
        with pytest.raises(ValueError):
            models.Analysis(**{**original, **changes})
    section = {"task_id": "task", "section_id": "section-1", "title": "专题", "summary": "摘" * 150,
               "developments": [{"title": "进展", "detail": "文" * 300, "article_ids": [str(n)]} for n in range(5)]}
    with pytest.raises(ValueError, match="1600"):
        models.SubmitSection(**section)
    for changes in ({"headline": "标" * 81, "overview": "概" * 120}, {"headline": "日报", "overview": "概" * 801}):
        with pytest.raises(ValueError):
            models.FinishDigest(task_id="task", **changes)


def test_html_mail_escapes_untrusted_text_and_unsafe_links():
    value = article(0)
    value.update(title='<script>alert("x")</script>', url="javascript:alert(1)", summary="<img src=x onerror=alert(1)>")
    work = {"input": {"start": "2026-10-24", "end": "2026-10-24"}, "articles": [value],
            "sections": [{"id": "one", "kind": "standalone", "article_ids": [value["id"]]}]}
    work["section_results"] = digest.standalone_results(work)
    html = digest.render_html(work, "<script>bad</script>", "<img src=x onerror=bad>")
    assert "<script>" not in html and "<img " not in html and "javascript:" not in html
    assert "&lt;script&gt;" in html and "&lt;img" in html
