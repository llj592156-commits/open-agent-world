"""Execution observation through the pre-existing public execution-source SDK."""
import asyncio
import pytest
from backend.agents.mock import MockAgentRuntime
from backend.capabilities.provider import WorldAgentCapabilityProvider
from backend.errors import PermissionDeniedError, ResourceValidationError
from backend.node_resources import ResourceActionRequest, invoke_resource_action
from backend.world.models import CardCreate, EdgeCreate
from oaw_pack_news_agents import store
from test_workflow import action, analysis_result, read_articles, seed, setup, task, tool

async def connect(services, library, agent):
    return await services.create_edge(EdgeCreate(source=library.id, target=agent.id, relationship='core.execution-source'))

def observed(run_id, status='failed', start='2026-10-24T00:00:00Z', end='2026-10-24T00:01:00Z'):
    return dict(run_id=run_id, status=status, started_at=start, finished_at=end, detail='model timeout')

def touch(business, library, work):
    entry = business.entry(library.id)
    with entry['lock'], store.connect(entry['path']) as db:
        current = store.get(db, 'task', work['id'])
        current['agent_activity_at'] = '2026-10-24T00:00:30Z'
        store.put(db, 'task', current)
    return dict(task_id=work['id'], attempt=work['attempt'], agent_activity_at=current['agent_activity_at'])

async def saved(services, library, task_id):
    return next(t for t in (await action(services, library, 'view'))['tasks'] if t['id'] == task_id)

async def sync(services, library, agent, tasks, runs, complete=True):
    return await action(services, library, 'sync_execution', agent_id=agent.id, tasks=tasks, runs=runs,
                        complete=complete, allow_automatic=True)

@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['failed', 'cancelled', 'interrupted', 'succeeded'])
async def test_unique_observed_terminal_run_interrupts_unfinished_work_and_resume_invalidates_the_binding(environment, status):
    services, business, library, _, agent, _ = await setup(environment)
    await connect(services, library, agent)
    seed(business, library)
    work = await task(services, library, agent)
    activity = touch(business, library, work)
    await sync(services, library, agent, [activity], [observed('actual', status), observed('unrelated', start='2026-10-24T01:00:00Z', end='2026-10-24T01:01:00Z')])
    current = await saved(services, library, work['id'])
    assert current['status'] == 'interrupted' and current['execution']['run_id'] == 'actual'
    assert current['execution']['status'] == status and current['completed'] == 0
    resumed = await action(services, library, 'control', task_id=work['id'], operation='resume')
    assert resumed['attempt'] == work['attempt'] + 1 and 'execution' not in resumed
    await sync(services, library, agent, [activity], [observed('actual', status)])
    assert (await saved(services, library, work['id']))['status'] == 'active'

@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['no_tool', 'overlap', 'partial', 'late_tool'])
async def test_uncertain_associations_are_never_guessed(environment, case):
    services, business, library, _, agent, _ = await setup(environment)
    await connect(services, library, agent)
    seed(business, library)
    work = await task(services, library, agent)
    activity = dict(task_id=work['id'], attempt=work['attempt'], agent_activity_at=None)
    if case != 'no_tool':
        touched = touch(business, library, work)
        if case != 'late_tool':
            activity = touched
    runs = [observed('one')]
    if case == 'overlap':
        runs.append(observed('two'))
    await sync(services, library, agent, [activity], runs, complete=case != 'partial')
    current = await saved(services, library, work['id'])
    assert current['status'] == 'active' and 'execution' not in current

@pytest.mark.asyncio
async def test_manual_association_before_tools_preserves_partial_results_and_requires_live_observation(environment):
    services, business, library, _, agent, _ = await setup(environment)
    edge = await connect(services, library, agent)
    seed(business, library)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    await read_articles(provider, agent, library, work['id'], ['a0'])
    result = await tool(provider, agent, library, 'submit_analysis', task_id=work['id'], results=[analysis_result('a0')])
    bound = await action(services, library, 'bind_execution', task_id=work['id'], attempt=work['attempt'], run=observed('chosen'))
    assert bound['status'] == 'interrupted' and bound['completed'] == 1
    assert bound['analysis_attempts'] == result['analysis_attempts']
    await services.delete_edge(edge.id)
    with pytest.raises(PermissionDeniedError):
        await sync(services, library, agent, [], [])
    await connect(services, library, agent)
    resumed = await action(services, library, 'control', task_id=work['id'], operation='resume')
    with pytest.raises(ResourceValidationError, match='已过期'):
        await action(services, library, 'bind_execution', task_id=work['id'], attempt=work['attempt'], run=observed('old'))
    assert resumed['results'] == bound['results']

@pytest.mark.asyncio
async def test_model_cannot_submit_execution_observations_and_completed_business_is_not_downgraded(environment):
    services, business, library, _, agent, _ = await setup(environment)
    await connect(services, library, agent)
    seed(business, library, count=1)
    work = await task(services, library, agent)
    provider = WorldAgentCapabilityProvider(services)
    await read_articles(provider, agent, library, work['id'], ['a0'])
    await tool(provider, agent, library, 'submit_analysis', task_id=work['id'], results=[analysis_result('a0')])
    bound = await action(services, library, 'bind_execution', task_id=work['id'], attempt=work['attempt'], run=observed('failed-after-save'))
    assert bound['status'] == 'completed'
    grant = services.capabilities.derive(agent.id).capabilities[0]
    with pytest.raises(PermissionDeniedError):
        await invoke_resource_action(services, library.id, 'sync_execution', ResourceActionRequest(arguments={}), capability=grant)

@pytest.mark.asyncio
async def test_real_native_run_failure_is_read_via_existing_execution_source_and_associated_by_tool_visit(environment, monkeypatch):
    environment[0].run_manager.default_runtime_provider_id = 'core.mock'
    services, business, library, _, agent, _ = await setup(environment)
    await connect(services, library, agent)
    seed(business, library)
    work = await task(services, library, agent)
    async def fail(self, config, context, runtime_input):
        await tool(self._provider, agent, library, 'task', task_id=work['id'])
        raise RuntimeError('deterministic connection failure')
        yield
    monkeypatch.setattr(MockAgentRuntime, 'execute', fail)
    receipt = await services.run_agent(agent.id, 'Analyze the assigned task')
    run = await asyncio.wait_for(services.run_manager.wait_settled(receipt['run_id']), 8)
    assert str(run.status) == 'failed'
    current = await saved(services, library, work['id'])
    assert current['agent_activity_at']
    snapshot = await invoke_resource_action(services, agent.id, 'execution', ResourceActionRequest(), execution_reader=library.id)
    nodes = [n for n in snapshot['nodes'] if n['role'] == 'run' and n['actor_id'] == agent.id]
    runs = [dict(run_id=n['id'], status=n['status'], started_at=n['started_at'], finished_at=n['finished_at'], detail=n['detail'][:1200]) for n in nodes]
    await sync(services, library, agent, [dict(task_id=work['id'], attempt=work['attempt'], agent_activity_at=current['agent_activity_at'])], runs)
    current = await saved(services, library, work['id'])
    assert current['execution']['run_id'] == receipt['run_id'] and current['status'] == 'interrupted'

@pytest.mark.asyncio
async def test_parallel_agent_requires_explicit_binding_and_missing_records_do_not_mean_failure(environment):
    services, business, library, _, agent, _ = await setup(environment)
    await connect(services, library, agent)
    seed(business, library)
    work = await task(services, library, agent)
    activity = touch(business, library, work)
    await action(services, library, 'sync_execution', agent_id=agent.id, tasks=[activity], runs=[observed('one')], complete=True, allow_automatic=False)
    assert 'execution' not in await saved(services, library, work['id'])
    running = observed('chosen', status='running', end=None)
    await action(services, library, 'bind_execution', task_id=work['id'], attempt=work['attempt'], run=running)
    await sync(services, library, agent, [activity], [])
    assert (await saved(services, library, work['id']))['status'] == 'active'
    with pytest.raises(ResourceValidationError, match='尚未结束'):
        await action(services, library, 'control', task_id=work['id'], operation='resume')
    await sync(services, library, agent, [activity], [observed('chosen')])
    await sync(services, library, agent, [activity], [running])
    assert (await saved(services, library, work['id']))['execution']['status'] == 'failed'
    replayed = await action(services, library, 'bind_execution', task_id=work['id'], attempt=work['attempt'], run=running)
    assert replayed['execution']['status'] == 'failed'

@pytest.mark.asyncio
async def test_library_observation_uses_host_selected_conversation_session_without_splitting_business_storage(environment):
    from backend.card_state import state_session
    from backend.runs import RunStatus
    services, business, library, _, agent, _ = await setup(environment)
    await connect(services, library, agent)
    seed(business, library)
    work = await task(services, library, agent)
    sessions=[]
    runs=[]
    for index in range(2):
        conversation = await services.create_card(CardCreate(type='conversation'))
        session = services.conversations.list_sessions(conversation.id)[0].id
        sessions.append(session)
        run = services.run_manager.store.create(agent_id=agent.id, runtime_provider_id='core.mock', caller_kind='conversation',
            caller_id=conversation.id, context_id=session)
        services.run_manager.store.update_status(run.run_id, RunStatus.SUCCEEDED)
        runs.append(run.run_id)
    for index, session in enumerate(sessions):
        with state_session(session):
            projection = await invoke_resource_action(services, agent.id, 'execution', ResourceActionRequest(), execution_reader=library.id)
            assert [n['id'] for n in projection['nodes']] == [runs[index]]
            assert (await saved(services, library, work['id']))['id'] == work['id']
