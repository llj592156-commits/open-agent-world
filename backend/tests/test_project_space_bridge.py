"""Host model orchestration: direct Markdown, reuse, and recoverable failures."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from backend.api import knowledge_bridge as bridge


@pytest.fixture
def transport(monkeypatch):
    async def check(*args):
        pass
    monkeypatch.setattr(bridge, "_check_node", check)
    monkeypatch.setattr(bridge, "_credentials", lambda *args: ("https://model.invalid", "secret", "model"))
    monkeypatch.setattr(bridge, "_builders", lambda *args: (
        lambda prompt, markdown=None, review=False: [{"role": "user", "content": markdown}], lambda value: value))


@pytest.mark.asyncio
async def test_complete_accepts_fenced_json_and_uses_the_long_extraction_timeout(monkeypatch):
    captured = {}
    class Response:
        status_code = 200
        def json(self):
            return {"choices": [{"message": {"content": "```json\n{\"data\": {\"ok\": true}}\n```"}, "finish_reason": "stop"}]}
    class Client:
        def __init__(self, **kwargs):
            captured["timeout"] = kwargs["timeout"]
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, *args, **kwargs):
            captured["json"] = kwargs["json"]
            return Response()
    monkeypatch.setattr(bridge.httpx, "AsyncClient", Client)
    result = await bridge._complete("https://model.invalid", "secret", "model", [], lambda value: value, max_tokens=32768)
    assert result == {"data": {"ok": True}}
    assert captured["timeout"].read == bridge.MODEL_REQUEST_TIMEOUT_SECONDS == 900
    assert captured["json"]["max_tokens"] == 32768


@pytest.mark.asyncio
async def test_complete_reports_a_timeout_as_an_actionable_gateway_timeout(monkeypatch):
    class Client:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("slow model")
    monkeypatch.setattr(bridge.httpx, "AsyncClient", Client)
    with pytest.raises(HTTPException) as error:
        await bridge._complete("https://model.invalid", "secret", "model", [], lambda value: value)
    assert error.value.status_code == 504
    assert "900 seconds" in error.value.detail


@pytest.mark.asyncio
async def test_complete_reports_output_truncation_instead_of_malformed_json(monkeypatch):
    class Response:
        status_code = 200
        def json(self):
            return {"choices": [{"message": {"content": "{\"data\":"}, "finish_reason": "length"}]}
    class Client:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, *args, **kwargs):
            return Response()
    monkeypatch.setattr(bridge.httpx, "AsyncClient", Client)
    with pytest.raises(HTTPException) as error:
        await bridge._complete("https://model.invalid", "secret", "model", [], lambda value: value)
    assert error.value.status_code == 502
    assert "output-token limit" in error.value.detail


@pytest.mark.asyncio
async def test_batch_only_executes_new_tasks_and_reads_all_markdown_windows(monkeypatch, transport):
    calls, messages = [], []
    async def invoke(services, node, action, request):
        args = request.arguments
        calls.append((action, args))
        if action == "projection_prepare":
            return {"projections": [
                {"id": "new", "project_id": "a", "project_name": "Report A", "disposition": "created"},
                {"id": "old", "project_id": "b", "disposition": "reused"},
                {"id": "busy", "project_id": "c", "disposition": "running"}]}
        if action == "projection_prompt":
            later = bool(args.get("offset"))
            return {"markdown": "Supplement" if later else "Report\n", "has_more": not later,
                    "expected_revision": 1}
        if action == "projection_save":
            assert args == {"projection_id": "new", "data": {"value": 42}, "expected_revision": 1}
            return {"projection": {"id": "new", "status": "completed"}}
        raise AssertionError(action)
    async def complete(base, key, model, prompt, parse, **kwargs):
        messages.extend(prompt)
        return {"value": 42}
    monkeypatch.setattr(bridge, "invoke_resource_action", invoke)
    monkeypatch.setattr(bridge, "_complete", complete)
    result = await bridge.run_project_space("kb", bridge.ProjectSpaceRequest(
        project_ids=["a", "b", "c"], space_id="space", model="model"), None)
    assert messages == [{"role": "user", "content": "Report\nSupplement"}]
    assert [item["id"] for item in result["projections"]] == ["new", "old", "busy"]
    assert [name for name, _ in calls] == ["projection_prepare", "projection_prompt", "projection_prompt", "projection_save"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["oversized", "cancelled"])
async def test_unread_or_cancelled_material_never_saves_a_success(monkeypatch, transport, failure):
    calls = []
    async def invoke(services, node, action, request):
        calls.append((action, request.arguments))
        if action == "projection_prepare":
            return {"projections": [{"id": "new", "project_id": "a", "disposition": "created"}]}
        if action == "projection_prompt":
            return {"markdown": "text", "has_more": failure == "oversized", "expected_revision": 1}
        if action == "projection_fail":
            return {"projection": {"id": "new", "status": "failed", "error": request.arguments["error"]}}
        raise AssertionError(action)
    async def complete(*args, **kwargs):
        assert failure == "cancelled"
        raise asyncio.CancelledError()
    monkeypatch.setattr(bridge, "invoke_resource_action", invoke)
    monkeypatch.setattr(bridge, "_complete", complete)
    monkeypatch.setattr(bridge, "EXTRACT_MAX_CHARS", 4)
    request = bridge.ProjectSpaceRequest(project_ids=["a"], space_id="space", model="model")
    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await bridge.run_project_space("kb", request, None)
    else:
        result = await bridge.run_project_space("kb", request, None)
        assert result["projections"][0]["status"] == "failed"
        assert "all Markdown windows" in result["projections"][0]["error"]
    assert [name for name, _ in calls].count("projection_fail") == 1
    assert not any(name == "projection_save" for name, _ in calls)


@pytest.mark.asyncio
async def test_optional_postprocessing_uses_revision_guard_and_user_instruction(monkeypatch, transport):
    messages = []
    async def invoke(services, node, action, request):
        if action == "projection_review_prompt":
            return {"markdown": "raw measurements", "has_more": False, "expected_revision": 3}
        assert action == "projection_revise"
        assert request.arguments == {"projection_id": "original", "data": {"value": 10},
            "expected_revision": 3, "note": "Normalize units"}
        return {"projection": {"id": "new-version"}}
    async def complete(base, key, model, prompt, parse, **kwargs):
        messages.extend(prompt)
        return {"value": 10}
    monkeypatch.setattr(bridge, "invoke_resource_action", invoke)
    monkeypatch.setattr(bridge, "_complete", complete)
    result = await bridge.run_projection_review("kb", bridge.ProjectionReviewRequest(
        projection_id="original", model="model", instruction="Normalize units"), None)
    assert result["projection"]["id"] == "new-version"
    assert messages[-1] == {"role": "user", "content": "Normalize units"}



@pytest.fixture
def dag_transport(monkeypatch, transport):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "plugins/knowledge_base/src"))
    from oaw_knowledge_base import dag_space

    space_builders = bridge._builders

    def builders(module, *names):
        if module == "dag_space":
            return tuple(getattr(dag_space, name) for name in names)
        return space_builders(module, *names)

    monkeypatch.setattr(bridge, "_builders", builders)
    light = "T0_CPU_SECONDS"
    plans = [
        {"commit_id": f"C{i}", "parent_commits": [f"C{i - 1}"]}
        for i in range(1, 5)
    ]
    debug_plans = [
        {"branch_name": "debug/wrapping", "branched_from_commit": "C2"},
        {"branch_name": "debug/cell-scale", "branched_from_commit": "C1"},
    ]
    blueprint = {
        "repo_metadata": {"repo_id": "relaxation"},
        "global_objective_mode3": {"initial_state_C0": {"files": ["docs/problem_statement.md"]}},
        "multi_horizon_eval_config": {"mode1_atomic_issues": {"full_commit_list": ["C1", "C2", "C3", "C4"]}},
        "software_engineering_translation_guide": "Each commit extends a verified snapshot.",
        "planned_commits": plans, "planned_debug_cases": debug_plans,
    }
    commits = [
        {**plan, "issue": {"title": f"Issue {plan['commit_id']}"}, "difficulty_and_compute": {},
         "verification_assertions": {}, "expected_commit_artifacts": [f"results/{plan['commit_id']}.json"],
         "base_commit_snapshot": {}}
        for plan in plans
    ]
    debug_cases = [
        {**plan, "self_compute_tier": light, "injected_scientific_flaw": "Incorrect periodic coordinate.",
         "agent_prompt": "The trajectory leaves the cell boundaries.",
         "root_cause_explanation": "A box length was omitted.",
         "fix_verification_FAIL_TO_PASS": ["Assert all fractional coordinates are in [0, 1)."]}
        for plan in debug_plans
    ]
    actions = []
    progress = []

    async def invoke(services, node, action, request):
        actions.append((action, request.arguments))
        if action == "projection_prepare":
            return {"projections": [{"id": "dag", "project_id": "paper", "disposition": "created"}]}
        if action == "projection_prompt":
            later = bool(request.arguments.get("offset"))
            return {"space": dag_space.dag_space(), "markdown": "Supplement" if later else "Paper\n",
                    "has_more": not later, "expected_revision": 3}
        if action == "projection_save":
            return {"projection": {"id": "dag", "status": "completed"}}
        if action == "projection_fail":
            return {"projection": {"id": "dag", "status": "failed", "error": request.arguments["error"]}}
        raise AssertionError(action)

    async def report(event):
        progress.append(event)

    monkeypatch.setattr(bridge, "invoke_resource_action", invoke)
    request = bridge.ProjectSpaceRequest(project_ids=["paper"], space_id="dag-space", model="model")

    async def run():
        return await bridge.run_project_space("kb", request, None, progress=report)

    return run, blueprint, commits, debug_cases, actions, progress


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_commit", [False, True], ids=["first-attempt", "transient-502"])
async def test_dag_projection_streams_each_stage_and_saves_full_dag(monkeypatch, dag_transport, retry_commit):
    run, blueprint, commits, debug_cases, actions, progress = dag_transport
    stages = [
        ("Stage 1", "Planning DAG blueprint...", {"data": blueprint}),
        *[
            ("Stage 2a", f"Generating {commit['commit_id']} ({i}/{len(commits)})...", {"commit": commit})
            for i, commit in enumerate(commits, 1)
        ],
        *[
            ("Stage 2b", f"Generating debug case {case['branch_name']} ({i}/{len(debug_cases)})...",
             {"debug_case": case})
            for i, case in enumerate(debug_cases, 1)
        ],
    ]
    attempts = iter(stages)
    if retry_commit:
        attempts = iter([*stages[:2], (stages[2][0], stages[2][1], None), *stages[2:]])
    captured = []

    def respond(request):
        stage, message, answer = next(attempts)
        messages = json.loads(request.content)["messages"]
        captured.append(message)
        assert stage in messages[0]["content"]
        assert messages[1]["content"].endswith("Paper\nSupplement")
        assert progress[-1]["message"] == message
        content = "{" if answer is None else json.dumps(answer)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(bridge.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    result = await run()
    assert result["projections"] == [{"id": "dag", "status": "completed"}]
    assert next(attempts, None) is None
    assert len(captured) == len(stages) + int(retry_commit)
    assert [event["message"] for event in progress if event["step"].startswith("dag_")] == [
        message for _, message, _ in stages
    ]
    assert [name for name, _ in actions] == [
        "projection_prepare", "projection_prompt", "projection_prompt", "projection_save",
    ]
    assert actions[-1][1] == {
        "projection_id": "dag",
        "expected_revision": 3,
        "data": {
            "repo_metadata": blueprint["repo_metadata"],
            "global_objective_mode3": blueprint["global_objective_mode3"],
            "commit_dag": commits,
            "side_branch_debugging_cases": debug_cases,
            "multi_horizon_eval_config": blueprint["multi_horizon_eval_config"],
            "software_engineering_translation_guide": blueprint["software_engineering_translation_guide"],
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "detail", "expected_attempts"), [
    (502, "The model returned malformed JSON", 2),
    (502, bridge.MODEL_TRUNCATED_MESSAGE, 1),
    (504, "The model did not finish within 900 seconds", 1),
])
async def test_dag_projection_stops_after_bounded_model_failure(
    monkeypatch, dag_transport, status, detail, expected_attempts,
):
    run, _, _, _, actions, _ = dag_transport
    calls = []

    async def complete(base, key, model, messages, parse, **kwargs):
        calls.append(messages)
        raise HTTPException(status, detail)

    monkeypatch.setattr(bridge, "_complete", complete)
    result = await run()
    assert len(calls) == expected_attempts
    assert result["projections"] == [{"id": "dag", "status": "failed", "error": detail}]
    assert [name for name, _ in actions] == [
        "projection_prepare", "projection_prompt", "projection_prompt", "projection_fail",
    ]
