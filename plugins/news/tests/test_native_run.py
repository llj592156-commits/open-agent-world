"""Exercise the real native Run lifecycle; replace only the mock model response.

No news runtime or Agent type is registered by production code or this test.
"""
import asyncio
import pytest
from backend.agents.mock import MockAgentRuntime
from backend.world.models import CardPatch
from test_workflow import action, analysis_result, read_articles, seed, setup, task, tool


@pytest.mark.asyncio
async def test_native_run_executes_analysis_and_digest_tools_in_run_context(environment, monkeypatch):
    environment[0].run_manager.default_runtime_provider_id = "core.mock"
    services, business, library, source, agent, edge = await setup(environment)
    await services.update_card(agent.id, CardPatch(config={"system_instruction": "用户自己的角色提示词，插件不得覆盖"}))
    seed(business, library)
    observed_runs = []
    original = MockAgentRuntime.execute

    async def scripted_response(self, config, context, runtime_input):
        observed_runs.append(context.run_id)
        assert services.run_manager.current_context.run_id == context.run_id
        current = await tool(self._provider, agent, library, "task", task_id=runtime_input.prompt)
        if current["kind"] == "analysis":
            await read_articles(self._provider, agent, library, current["id"], [a["id"] for a in current["articles"]])
            await tool(self._provider, agent, library, "submit_analysis", task_id=current["id"],
                       results=[analysis_result(a["id"]) for a in current["articles"]])
        else:
            grouped = await tool(self._provider, agent, library, "submit_subjects", task_id=current["id"],
                subjects=[{"article_id": a["id"], "company": "NVIDIA" if a["id"] in {"a0", "a1"} else "", "model": ""} for a in current["articles"]])
            for section in grouped["sections"]:
                if section["kind"] != "topic":
                    continue
                await tool(self._provider, agent, library, "submit_section", task_id=current["id"], section_id=section["id"],
                    title="公司产品动态", summary="公司发布多项进展，分别列出各篇报道明确支持的事实。",
                    developments=[{"title": "具体事件" + key, "detail": "此事件的具体报道内容来自对应输入摘要，不补充材料以外的信息。", "article_ids": [key]} for key in section["article_ids"]])
            await tool(self._provider, agent, library, "finish_digest", task_id=current["id"], headline="模型产品与独立新闻日报",
                       overview="本次新闻涉及同公司两项产品进展与一篇独立报道；各项内容只依据已保存摘要整理，不推测未提供的事实。")
        async for event in original(self, config, context, runtime_input):
            yield event

    monkeypatch.setattr(MockAgentRuntime, "execute", scripted_response)
    for kind in ("analysis", "digest"):
        work = await task(services, library, agent, kind)
        receipt = await services.run_agent(agent.id, work["id"])
        settled = await asyncio.wait_for(services.run_manager.wait_settled(receipt["run_id"]), timeout=8)
        assert str(settled.status) == "succeeded"
        saved = next(t for t in (await action(services, library, "view"))["tasks"] if t["id"] == work["id"])
        assert saved["status"] == "completed"
    assert len(set(observed_runs)) == 2
    assert services.world.get_card(agent.id).config["system_instruction"] == "用户自己的角色提示词，插件不得覆盖"
