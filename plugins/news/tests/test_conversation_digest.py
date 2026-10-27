import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import PrivateAttr

from backend.agents import GoogleAdkAgentRuntime
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.conversations import ConversationPost, ConversationSessionCreate
from backend.errors import PermissionDeniedError, ResourceValidationError
from backend.tests.conversation_helpers import wait_for_conversation_delivery
from backend.world.models import CardCreate, CardPatch, EdgeCreate
from oaw_pack_news_agents import store
from oaw_pack_news_agents.service import WORK
from test_workflow import action, article, seed, setup, tool


@pytest.mark.asyncio
async def test_prepare_digest_scopes_identity_reuses_progress_and_respects_pause(environment):
    services, business, library, source, agent, edge = await setup(environment)
    seed(business, library, analyzed=True)
    provider = WorldAgentCapabilityProvider(services)
    async def prepare(who=agent):
        return await tool(provider, who, library, 'prepare_digest', start='2026-10-24', end='2026-10-24')
    first = await prepare()
    assert first['agent_id'] == agent.id and first['kind'] == 'digest' and first['total'] == 3
    assert (await prepare())['id'] == first['id']
    read = await tool(provider, agent, library, 'task', task_id=first['id'])
    assert all('body' not in item for item in read['articles'])
    await action(services, library, 'control', task_id=first['id'], operation='pause')
    assert (await prepare())['status'] == 'paused'
    peer = await services.create_card(CardCreate(type='agent', name=agent.name))
    await services.create_edge(EdgeCreate(source=peer.id, target=library.id, relationship=WORK))
    theirs = await prepare(peer)
    assert theirs['id'] != first['id'] and theirs['agent_id'] == peer.id
    with pytest.raises(PermissionDeniedError):
        await tool(provider, peer, library, 'task', task_id=first['id'])
    stale = next(t for t in await provider.list_tools(agent.id) if t.name == 'news_prepare_digest')
    await services.delete_edge(edge.id)
    with pytest.raises(PermissionDeniedError):
        await provider.invoke_tool(agent.id, stale.capability_id, {'target': library.id, 'start': '2026-10-24', 'end': '2026-10-24'})
    with pytest.raises(PermissionDeniedError):
        await action(services, library, 'prepare_digest', start='2026-10-24', end='2026-10-24')


@pytest.mark.asyncio
@pytest.mark.parametrize('extra', [{'agent_id': 'other'}, {'kind': 'analysis'}, {'request_id': 'bypass-id'}])
@pytest.mark.parametrize('name', ['prepare_digest', 'prepare_analysis'])
async def test_prepare_tools_reject_model_supplied_identity_and_controls(environment, extra, name):
    services, business, library, source, agent, edge = await setup(environment)
    provider = WorldAgentCapabilityProvider(services)
    with pytest.raises(ResourceValidationError):
        await tool(provider, agent, library, name, start='2026-10-24', end='2026-10-24', **extra)
    with store.connect(business.entry(library.id)['path']) as db:
        assert not store.all_records(db, 'task')


@pytest.mark.asyncio
async def test_prepare_digest_reuses_saved_report_and_refreshes_changed_inputs(environment):
    services, business, library, source, agent, edge = await setup(environment)
    provider = WorldAgentCapabilityProvider(services)
    async def prepare():
        return await tool(provider, agent, library, 'prepare_digest', start='2026-10-24', end='2026-10-24')
    empty = await prepare()
    assert empty['status'] == 'completed' and empty['report']['content']
    assert (await prepare())['report']['id'] == empty['report']['id']
    seed(business, library, count=1)
    next_task = await prepare()
    assert next_task['id'] != empty['id'] and next_task['total'] == 1
    with store.connect(business.entry(library.id)['path']) as db:
        changed = store.get(db, 'article', 'a0')
        changed['summary'] = '后续更新的来源摘要'
        store.put(db, 'article', changed)
    latest = await prepare()
    assert latest['id'] != next_task['id']
    frozen = await tool(provider, agent, library, 'task', task_id=next_task['id'])
    assert frozen['articles'][0]['summary'] == article(0)['summary']


class ConversationDigestModel(BaseLlm):
    model: str = 'openai/conversation-digest-test'
    _step: int = PrivateAttr(default=0)
    _task: str = PrivateAttr(default='')
    _section: dict = PrivateAttr(default_factory=dict)
    _library: str = PrivateAttr(default='')

    async def generate_content_async(self, request, stream=False):
        def response(name):
            for content in reversed(request.contents):
                for part in content.parts or []:
                    if part.function_response and part.function_response.name == name:
                        return part.function_response.response
            raise AssertionError('Missing tool response: ' + name)
        if self._step == 0:
            assert 'news_prepare_digest' in str(request.config.tools)
            assert '2026-10-24' in str(request.contents)
            name, args = 'news_prepare_digest', {'start': '2026-10-24', 'end': '2026-10-24'}
        elif self._step == 1:
            self._task = response('news_prepare_digest')['id']
            name, args = 'news_task', {'task_id': self._task}
        elif self._step == 2:
            saved = response('news_task')
            assert saved['kind'] == 'digest' and len(saved['articles']) == 3
            name, args = 'news_submit_subjects', {'task_id': self._task, 'subjects': [
                {'article_id': a['id'], 'company': 'NVIDIA' if a['id'] in {'a0', 'a1'} else '', 'model': ''}
                for a in saved['articles']]}
        elif self._step == 3:
            self._section = next(s for s in response('news_submit_subjects')['sections'] if s['kind'] == 'topic')
            name, args = 'news_submit_section', {'task_id': self._task, 'section_id': self._section['id'],
                'title': '公司产品动态', 'summary': '公司发布多项进展，分别保留每篇报道的事实边界。',
                'developments': [{'title': '产品进展', 'detail': '此项具体进展仅依据相应文章摘要整理，未混入其他文章的事实。',
                                  'article_ids': [key]} for key in self._section['article_ids']]}
        elif self._step == 4:
            name, args = 'news_finish_digest', {'task_id': self._task, 'headline': '今日 IT 新闻日报',
                'overview': '今日新闻包含公司产品的两项进展，以及一篇独立报道；各项内容均依据新闻库保存的摘要整理。'}
        else:
            assert response('news_finish_digest')['content']
            yield LlmResponse(content=types.Content(role='model', parts=[types.Part.from_text(text='日报已保存到新闻库。')]))
            return
        self._step += 1
        yield LlmResponse(content=types.Content(role='model', parts=[types.Part.from_function_call(name=name, args={'target': self._library, **args})]))


@pytest.mark.asyncio
async def test_real_conversation_adk_loop_creates_task_without_user_task_id_and_saves_report(environment, monkeypatch):
    services, business, library, source, agent, edge = await setup(environment)
    await services.update_card(agent.id, CardPatch(config={'model': 'openai/conversation-digest-test', 'system_instruction': '用户自己的日报角色指令'}))
    seed(business, library, analyzed=True)
    provider = WorldAgentCapabilityProvider(services)
    runtime = GoogleAdkAgentRuntime(provider, context_store=services.contexts)
    model = ConversationDigestModel()
    model._library = library.id
    monkeypatch.setattr(runtime, '_adk_model', lambda _: model)
    services.install_runtime_provider('google.adk', runtime, default=True)
    room = await services.create_card(CardCreate(type='conversation'))
    await services.create_edge(EdgeCreate(source=agent.id, target=room.id, relationship='participate'))
    session = await services.create_conversation_session(room.id, ConversationSessionCreate(participant_ids=[agent.id]))
    try:
        await services.post_conversation_message(room.id, session.id,
            ConversationPost(content='请把 2026-10-24 的新闻整理成日报并保存。', mention_agent_ids=[agent.id]))
        await wait_for_conversation_delivery(services, room.id, session.id)
        runs = services.run_manager.list_runs(agent_id=agent.id)
        assert len(runs) == 1 and runs[0].status == 'succeeded', runs
        assert runs[0].caller_kind == 'conversation'
        state = await action(services, library, 'view')
        assert len(state['reports']) == 1 and state['tasks'][0]['status'] == 'completed'
        report = await action(services, library, 'view', report_id=state['reports'][0]['id'])
        assert set(report['article_ids']) == {'a0', 'a1', 'a2'}
        assert services.world.get_card(agent.id).config['system_instruction'] == '用户自己的日报角色指令'
        messages = services.conversations.page_messages(room.id, session.id).items
        assert messages[-1].content == '日报已保存到新闻库。'
        replay = await tool(provider, agent, library, 'prepare_digest', start='2026-10-24', end='2026-10-24')
        assert replay['report']['id'] == report['id'] and replay['report']['content'] == report['content']
    finally:
        await services.shutdown()
