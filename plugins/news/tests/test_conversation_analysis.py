import asyncio
import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import PrivateAttr

from backend.agents import GoogleAdkAgentRuntime
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.conversations import ConversationPost, ConversationSessionCreate
from backend.errors import PermissionDeniedError, ResourceValidationError
from backend.world.models import CardCreate, CardPatch, EdgeCreate
from oaw_pack_news_agents import store
from oaw_pack_news_agents.service import WORK
from test_workflow import action, analysis_result, read_articles, seed, setup, tool


@pytest.mark.asyncio
async def test_prepare_analysis_reuses_progress_and_attempt_budget_after_partial_save(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    with store.connect(business.entry(library.id)['path']) as db:
        prior = store.get(db, 'article', 'a0')
        prior['analysis'] = analysis_result('a0')
        store.put(db, 'article', prior)
    provider = WorldAgentCapabilityProvider(services)
    async def prepare():
        return await tool(provider, agent, library, 'prepare_analysis', start='2026-10-24', end='2026-10-24')
    first = await prepare()
    assert first['kind'] == 'analysis' and first['total'] == 2
    assert set(first['article_ids']) == {'a1', 'a2'}
    frozen = await tool(provider, agent, library, 'task', task_id=first['id'])
    assert 'body' not in frozen['articles'][0] and not frozen['articles'][0]['read_complete']
    await read_articles(provider, agent, library, first['id'], first['article_ids'])
    invalid = dict(analysis_result('a2'), keywords=['只有一个'])
    saved = await tool(provider, agent, library, 'submit_analysis', task_id=first['id'], results=[analysis_result('a1'), invalid])
    assert saved['completed'] == 1 and saved['analysis_attempts']['a2'] == 1
    again = await prepare()
    assert again['id'] == first['id'] and again['completed'] == 1 and again['analysis_attempts']['a2'] == 1
    for _ in range(2):
        await tool(provider, agent, library, 'submit_analysis', task_id=first['id'], results=[invalid])
    blocked = await prepare()
    assert blocked['id'] == first['id'] and blocked['blocked_article_ids'] == ['a2']
    assert blocked['analysis_attempts']['a2'] == 3
    await action(services, library, 'control', task_id=first['id'], operation='pause')
    assert (await prepare())['status'] == 'paused'


@pytest.mark.asyncio
async def test_analysis_digest_type_recovery_ownership_and_revocation(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library)
    provider = WorldAgentCapabilityProvider(services)
    digest = await tool(provider, agent, library, 'prepare_digest', start='2026-10-24', end='2026-10-24')
    with pytest.raises(ResourceValidationError, match='news_prepare_analysis'):
        await tool(provider, agent, library, 'submit_analysis', task_id=digest['id'], results=[analysis_result('a0')])
    analysis = await tool(provider, agent, library, 'prepare_analysis', start='2026-10-24', end='2026-10-24')
    assert analysis['kind'] == 'analysis' and analysis['id'] != digest['id']
    peer = await services.create_card(CardCreate(type='agent', name=agent.name))
    await services.create_edge(EdgeCreate(source=peer.id, target=library.id, relationship=WORK))
    with pytest.raises(PermissionDeniedError):
        await tool(provider, peer, library, 'article', task_id=analysis['id'], article_id='a0')
    stale = next(t for t in await provider.list_tools(agent.id) if t.name == 'news_prepare_analysis')
    await services.delete_edge(edge.id)
    with pytest.raises(PermissionDeniedError):
        await provider.invoke_tool(agent.id, stale.capability_id, {'target': library.id, 'start': '2026-10-24', 'end': '2026-10-24'})
    with pytest.raises(PermissionDeniedError):
        await action(services, library, 'prepare_analysis', start='2026-10-24', end='2026-10-24')


@pytest.mark.asyncio
@pytest.mark.parametrize('already_analyzed', [False, True])
async def test_analysis_no_pending_articles_does_not_create_digest_or_fake_task(environment, already_analyzed):
    services, business, library, source, agent, edge = await setup(environment)
    if already_analyzed:
        seed(business, library, analyzed=True)
    provider = WorldAgentCapabilityProvider(services)
    result = await tool(provider, agent, library, 'prepare_analysis', start='2026-10-24', end='2026-10-24')
    assert result['status'] == 'no_work' and result['kind'] == 'analysis' and 'id' not in result
    with store.connect(business.entry(library.id)['path']) as db:
        assert not store.all_records(db, 'task') and not store.all_records(db, 'report')


class ConversationAnalysisModel(BaseLlm):
    model: str = 'openai/conversation-analysis-test'
    _step: int = PrivateAttr(default=0)
    _task: str = PrivateAttr(default='')
    _library: str = PrivateAttr(default='')
    _article_ids: list[str] = PrivateAttr(default_factory=list)

    async def generate_content_async(self, request, stream=False):
        def response(name):
            for content in reversed(request.contents):
                for part in content.parts or []:
                    if part.function_response and part.function_response.name == name:
                        return part.function_response.response
            raise AssertionError('Missing tool response: ' + name)
        if self._step == 0:
            assert 'news_prepare_analysis' in str(request.config.tools)
            name, args = 'news_prepare_analysis', {'start': '2026-10-24', 'end': '2026-10-24'}
        elif self._step == 1:
            prepared = response('news_prepare_analysis')
            assert prepared['kind'] == 'analysis'
            self._task = prepared['id']
            name, args = 'news_task', {'task_id': self._task}
        elif self._step == 2:
            current = response('news_task')
            assert current['kind'] == 'analysis' and all('body' not in a for a in current['articles'])
            assert current['next_action'] == 'read_articles'
            self._article_ids = [a['id'] for a in current['articles']]
            self._step += 1
            yield LlmResponse(content=types.Content(role='model', parts=[types.Part.from_function_call(
                name='news_article', args={'target': self._library, 'task_id': self._task, 'article_id': key}) for key in self._article_ids]))
            return
        elif self._step == 3:
            assert response('news_article')['read_complete']
            name, args = 'news_submit_analysis', {'task_id': self._task, 'results': [analysis_result(key) for key in self._article_ids]}
        else:
            assert response('news_submit_analysis')['completed'] == 2 and response('news_submit_analysis')['status'] == 'completed'
            yield LlmResponse(content=types.Content(role='model', parts=[types.Part.from_text(text='两篇文章的分析结果已保存到新闻库。')]))
            return
        self._step += 1
        yield LlmResponse(content=types.Content(role='model', parts=[types.Part.from_function_call(name=name, args={'target': self._library, **args})]))


@pytest.mark.asyncio
async def test_conversation_article_analysis_uses_analysis_task_and_persists_results(environment, monkeypatch):
    services, business, library, source, agent, edge = await setup(environment)
    await services.update_card(agent.id, CardPatch(config={'model': 'openai/conversation-analysis-test', 'system_instruction': '用户原有分析指令'}))
    seed(business, library, count=2)
    provider = WorldAgentCapabilityProvider(services)
    runtime = GoogleAdkAgentRuntime(provider, context_store=services.contexts)
    model = ConversationAnalysisModel()
    model._library = library.id
    monkeypatch.setattr(runtime, '_adk_model', lambda _: model)
    services.install_runtime_provider('google.adk', runtime, default=True)
    room = await services.create_card(CardCreate(type='conversation'))
    await services.create_edge(EdgeCreate(source=agent.id, target=room.id, relationship='participate'))
    session = await services.create_conversation_session(room.id, ConversationSessionCreate(participant_ids=[agent.id]))
    try:
        await services.post_conversation_message(room.id, session.id,
            ConversationPost(content='请分析 2026-10-24 的新闻文章并保存分析结果。', mention_agent_ids=[agent.id]))
        # A cold ADK/tokenizer initialization can exceed the host test helper's
        # five-second budget; wait on durable delivery with a bounded timeout.
        async with asyncio.timeout(20):
            while services.conversations.page_messages(room.id, session.id).deliveries:
                await asyncio.sleep(.01)
        runs = services.run_manager.list_runs(agent_id=agent.id)
        assert len(runs) == 1 and runs[0].status == 'succeeded', runs
        state = await action(services, library, 'view')
        assert len(state['tasks']) == 1 and state['tasks'][0]['kind'] == 'analysis'
        assert state['tasks'][0]['status'] == 'completed' and state['tasks'][0]['completed'] == 2
        assert not state['reports'] and all(a['analysis']['importance_reason'] for a in state['articles'])
        assert services.world.get_card(agent.id).config['system_instruction'] == '用户原有分析指令'
        assert services.conversations.page_messages(room.id, session.id).items[-1].content == '两篇文章的分析结果已保存到新闻库。'
        replay = await tool(provider, agent, library, 'prepare_analysis', start='2026-10-24', end='2026-10-24')
        assert replay['id'] == state['tasks'][0]['id'] and replay['status'] == 'completed'
    finally:
        await services.shutdown()
