import asyncio
from base64 import b64encode
from dataclasses import replace
from io import BytesIO
import json
import stat
from threading import Event
from types import SimpleNamespace
from zipfile import ZipFile, ZipInfo

from pydantic import ValidationError
import pytest

from backend.plugins.registry import PluginRegistry
from open_agent_world.plugin_api import (
    ConflictError, NodeResourceContext, PermissionDeniedError, ResourceValidationError,
)
from oaw_mat_agent_bench import BenchConfig, create_plugin, engine
from oaw_mat_agent_bench.lifecycle import BenchLifecycle

QUESTION_ID = "dag_reproduction"
QUESTION = """\
id: dag_reproduction
title: Reproduce the DAG result
category: Reproducibility
task_type: simulation
capabilities: [workflow_orchestration]
domain: agnostic
difficulty: easy
intent: Reproduce a result from the DAG
human_prompt_seed: Write results.json with reproduced metrics, then report your result.
tags: [dag]
constraints: [Use relative artifact paths.]
expected_artifacts: [results.json]
reference_answers:
  - key: artifact
    value: results.json
    workspace_resolve: root
  - key: replay
    value:
      script: tests/test_dag_checks.py
      nodeid: test_completed
  - key: metric
    value:
      filename: results.json
      checks:
        - key: relative_error
          max: 0.10
scoring_checklist:
  - id: artifact
    criterion: Results artifact exists
    verify: artifact_exists
    weight: 0.2
  - id: replay
    criterion: Replay ran to completion
    verify: pytest_check
    weight: 0.5
  - id: metric
    criterion: Relative error is within tolerance
    verify: text_file_numeric_range
    weight: 0.3
"""
HIDDEN_TEST = """\
import json
import os
from pathlib import Path

def test_completed():
    workspace = Path(os.environ["MAT_BENCH_WORKSPACE"])
    data = json.loads((workspace / "results.json").read_text(encoding="utf-8"))
    assert data.get("state") == "done", "HIDDEN_DAG_GROUND_TRUTH"
"""


def archive_args(entries):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, contents in entries:
            archive.writestr(name, contents)
    return {"filename": "dag_mab_tasks.zip", "content_base64": b64encode(stream.getvalue()).decode("ascii")}


def pack_entries(question=QUESTION):
    prefix = "export/question_bank/dag"
    return [
        (f"{prefix}/question.yaml", question),
        (f"{prefix}/tests/test_dag_checks.py", HIDDEN_TEST),
        ("export/manifest.json", "{}"),
    ]


@pytest.fixture
def card(tmp_path, monkeypatch):
    monkeypatch.delenv("MAB_JUDGE_API_KEY", raising=False)
    node = SimpleNamespace(id="bench", config=BenchConfig().model_dump())
    directory = tmp_path / node.id
    lifecycle_context = SimpleNamespace(resources=SimpleNamespace(node_storage_path=lambda _: directory))
    lifecycle = BenchLifecycle()

    async def create():
        transaction = await lifecycle.prepare_create(lifecycle_context, node, None)
        await transaction.commit()

    asyncio.run(create())
    context = NodeResourceContext(node.id, directory, Event())
    yield context, lifecycle, lifecycle_context, node


@pytest.fixture
def hosted(card):
    context = card[0]
    engine.import_task_pack(context, archive_args(pack_entries()))
    return context


def submission(**updates):
    return {
        "question_id": QUESTION_ID, "answer": "Replayed the DAG.",
        "agent_name": "Research Agent", "model_name": "test-model",
        **updates,
    }


def test_refresh_reads_do_not_load_evaluator(card, monkeypatch):
    context = card[0]

    def unexpected_import():
        pytest.fail("Refreshing the card imported the evaluator")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_mat_bench_registry", unexpected_import)
        assert engine.overview(context, {})["question_count"] == 0
        assert engine.list_questions(context, {}) == {"questions": []}

    engine.import_task_pack(context, archive_args(pack_entries()))
    monkeypatch.setattr(engine, "_mat_bench_registry", unexpected_import)
    assert engine.overview(context, {})["question_count"] == 1


def test_import_list_and_public_question(card):
    context = card[0]
    assert engine.overview(context, {}) == {
        "question_count": 0, "run_count": 0, "leaderboard": [],
        "judge_config": {"model": "", "base_url": "", "configured": False},
    }
    args = archive_args(pack_entries())
    assert engine.import_task_pack(context, args) == {"imported_question_ids": [QUESTION_ID]}
    with pytest.raises(ConflictError, match="already exists"):
        engine.import_task_pack(context, args)
    metadata = {
        "id": QUESTION_ID, "title": "Reproduce the DAG result", "category": "Reproducibility",
        "difficulty": "easy", "tags": ["dag"], "check_count": 3, "has_pytest": True,
    }
    assert engine.list_questions(context, {}) == {"questions": [metadata]}
    details = engine.get_question(context, {"question_id": QUESTION_ID})
    assert details == {
        **metadata,
        "prompt": "Write results.json with reproduced metrics, then report your result.",
        "data_files": [],
        "constraints": ["Use relative artifact paths."],
        "expected_artifacts": ["results.json"],
        "check_types": ["artifact_exists", "pytest_check", "text_file_numeric_range"],
    }
    assert "HIDDEN_DAG_GROUND_TRUTH" not in json.dumps(details)
    assert "tests/" not in json.dumps(details)
    assert "0.10" not in json.dumps(details)
    assert (context.storage_path / "question_bank" / QUESTION_ID / "tests/test_dag_checks.py").is_file()
    assert engine.overview(context, {})["question_count"] == 1


def test_grade_and_persist_history_and_leaderboard(hosted):
    second_id = "dag_alternate"
    engine.import_task_pack(hosted, archive_args(pack_entries(QUESTION.replace(QUESTION_ID, second_id))))
    passing = engine.submit_and_grade(hosted, submission(
        files={"results.json": '{"state": "done", "relative_error": 0.06}'},
        binary_files={"artifacts/evidence.bin": b64encode(b"\x01\x00\xff").decode("ascii")},
    ))
    failing = engine.submit_and_grade(hosted, submission(
        files={"results.json": '{"state": "incomplete", "relative_error": 0.20}'},
    ))
    assert (passing["passed"], passing["score"], passing["passed_count"], passing["total_count"]) == (
        True, 1.0, 3, 3,
    )
    assert not failing["passed"]
    assert failing["score"] == pytest.approx(0.2)
    assert (failing["passed_count"], failing["total_count"]) == (1, 3)
    assert not passing["judge_error_count"] and not failing["judge_error_count"]
    assert [(check["criterion_id"], check["passed"], check["weight"]) for check in failing["criteria"]] == [
        ("artifact", True, 0.2), ("replay", False, 0.5), ("metric", False, 0.3),
    ]
    assert all(check["reason"] and not check["judge_error"] for check in passing["criteria"])
    assert "HIDDEN_DAG_GROUND_TRUTH" not in failing["criteria"][1]["reason"]

    runs = engine.list_runs(hosted, {})["runs"]
    assert [row["run_id"] for row in runs] == [failing["run_id"], passing["run_id"]]
    assert engine.list_runs(hosted, {"question_id": second_id}) == {"runs": []}
    assert engine.list_runs(hosted, {"question_id": QUESTION_ID, "limit": 1, "offset": 1}) == {"runs": [runs[1]]}
    details = engine.get_run(hosted, {"run_id": passing["run_id"]})
    assert details["criteria"] == passing["criteria"]
    assert details["answer"] == "Replayed the DAG."
    workspace = hosted.storage_path / details["workspace_dir"]
    assert (workspace / "artifacts/evidence.bin").read_bytes() == b"\x01\x00\xff"
    ranking = engine.leaderboard(hosted, {})
    assert ranking["question_count"] == 2
    assert ranking["leaderboard"] == [{
        "agent_name": "Research Agent", "model_name": "test-model", "runs": 2, "questions_solved": 1,
        "mean_score": pytest.approx(0.6), "weighted_score": 0.5,
    }]
    overview = engine.overview(hosted, {})
    assert overview["run_count"] == 2 and overview["leaderboard"] == ranking["leaderboard"]
    assert engine.delete_run(hosted, {"run_id": passing["run_id"]})["deleted"]
    assert not workspace.exists()
    with pytest.raises(ResourceValidationError, match="Unknown run"):
        engine.get_run(hosted, {"run_id": passing["run_id"]})
    assert engine.delete_question(hosted, {"question_id": QUESTION_ID})["deleted"]
    assert not (hosted.storage_path / "question_bank" / QUESTION_ID).exists()
    assert engine.list_runs(hosted, {"question_id": QUESTION_ID}) == {"runs": [runs[0]]}
    assert engine.leaderboard(hosted, {})["leaderboard"][0]["weighted_score"] == 0.0


@pytest.mark.parametrize("path", ["../escaped", "export/../../escaped", "C:/outside", "export\\..\\..\\escaped"])
def test_archive_traversal_is_rejected(card, path):
    context = card[0]
    with pytest.raises(ResourceValidationError, match="Unsafe relative path"):
        engine.import_task_pack(context, archive_args([*pack_entries(), (path, "outside")]))
    assert engine.list_questions(context, {}) == {"questions": []}
    assert not (context.storage_path.parent / "escaped").exists()


def test_archive_rejects_symlinks_and_invalid_questions(card):
    context = card[0]
    link = ZipInfo("export/redirect")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(ResourceValidationError, match="unsupported ZIP entry"):
        engine.import_task_pack(context, archive_args([*pack_entries(), (link, "../outside")]))
    with pytest.raises(ResourceValidationError, match="invalid questions"):
        engine.import_task_pack(context, archive_args([*pack_entries(), ("bad/question.yaml", "id: invalid")]))
    assert engine.list_questions(context, {}) == {"questions": []}


@pytest.mark.parametrize(("group", "path"), [
    ("files", "../outside.txt"), ("files", "nested/../../outside.txt"),
    ("binary_files", "C:\\outside.txt"), ("binary_files", "out.txt:stream"),
])
def test_submission_traversal_is_rejected(hosted, group, path):
    content = "aGVsbG8=" if group == "binary_files" else "hello"
    with pytest.raises(ResourceValidationError, match="Unsafe relative path"):
        engine.submit_and_grade(hosted, submission(**{group: {path: content}}))
    assert list((hosted.storage_path / "workspaces").iterdir()) == []
    assert engine.list_runs(hosted, {}) == {"runs": []}


@pytest.mark.parametrize("path", ["sitecustomize.py", "pkg/conftest.py", "pytest.ini", "pytest.toml"])
def test_submissions_cannot_change_the_pytest_runner(hosted, path):
    with pytest.raises(ResourceValidationError, match="pytest configuration file"):
        engine.submit_and_grade(hosted, submission(files={path: ""}))
    assert list((hosted.storage_path / "workspaces").iterdir()) == []


def test_knowledge_base_task_pack_connection():
    registry = PluginRegistry()
    registry.install(create_plugin())
    node = registry.node_type("mat.agent_bench")
    assert node.data_consumer is None
    relation = registry.relationship("mat.agent_bench.knowledge_source")
    assert relation.data_read is True
    assert relation.templateable is True
    assert sorted(relation.source_types) == ["mat.agent_bench"]
    assert sorted(relation.target_types) == ["knowledge.base"]

    config = BenchConfig(source_id="kb", schema_id="dag_mab:projection-1").model_dump()
    assert config["source_id"] == "kb"
    assert config["schema_id"] == "dag_mab:projection-1"
    assert node.template_remap_config(config, {"kb": "new-kb"}) == {**config, "source_id": "new-kb"}
    assert node.template_remap_config(config, {}) == {**config, "source_id": ""}


def test_strict_requests_and_agent_access(hosted):
    registry = PluginRegistry()
    registry.install(create_plugin())
    actions = registry.node_type("mat.agent_bench").resource_actions
    relation = registry.relationship("mat.agent_bench.evaluate")
    assert relation.source_traits == {"core.agent"}
    assert {registry.capability_definition(grant.kind).tool_name for grant in relation.capabilities} == {
        "mab_list_questions", "mab_get_question", "mab_submit_solution", "mab_list_runs", "mab_get_run", "mab_leaderboard",
    }
    actor = replace(hosted, actor_id="agent")
    for name in ("import_task_pack", "delete_question", "delete_run"):
        assert actions[name].capability_kind is None
        with pytest.raises(PermissionDeniedError):
            actions[name].handler(actor, {})
    with pytest.raises(ValidationError, match="Extra inputs"):
        actions["submit_and_grade"].handler(actor, submission(confirmed=True))


def test_judge_settings_update_rollback_and_lifecycle_delete(card, monkeypatch):
    context, lifecycle, lifecycle_context, node = card
    updated = SimpleNamespace(id=node.id, config=BenchConfig(
        judge_model="judge", judge_base_url="https://example.invalid/v1", judge_api_key="test_key",
    ).model_dump())
    actor = replace(context, resolve_secret=lambda name: {"test_key": "bound-value"}.get(name))

    async def run_lifecycle():
        update = await lifecycle.prepare_update(lifecycle_context, node, updated, None)
        await update.commit()
        assert engine.overview(actor, {})["judge_config"] == {
            "model": "judge", "base_url": "https://example.invalid/v1", "configured": True,
        }
        monkeypatch.setenv("MAB_JUDGE_API_KEY", "env-value")
        assert engine._judge_settings(actor)[2] == "env-value"
        await update.rollback(RuntimeError("graph update failed"))
        assert engine.overview(actor, {})["judge_config"]["model"] == ""
        delete = await lifecycle.prepare_delete(lifecycle_context, node)
        await delete.commit()
        assert context.storage_path.is_dir()
        await delete.finalize()
        await delete.finalize()
        assert not context.storage_path.exists()

    asyncio.run(run_lifecycle())


def test_export_prompt_and_agent_list_questions(hosted):
    qid = engine.list_questions(hosted, {})["questions"][0]["id"]
    exported = engine.export_prompt(hosted, {"question_id": qid})
    assert exported["question_id"] == qid
    assert exported["filename"] == f"{qid}_prompt.md"
    md = exported["prompt_markdown"]
    assert qid in md
    assert "mab_submit_solution" in md
    assert "test_hidden" not in md
    assert "assert" not in md

    registry = PluginRegistry()
    registry.install(create_plugin())
    relation = registry.relationship("mat.agent_bench.evaluate")
    tool_names = {registry.capability_definition(grant.kind).tool_name for grant in relation.capabilities}
    assert "mab_list_questions" in tool_names


def test_clean_prompt_export_data_files_and_blind_relationship(hosted):
    qid = engine.list_questions(hosted, {})["questions"][0]["id"]
    qdir = hosted.storage_path / "question_bank" / qid
    data_dir = qdir / "data"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "sample_input.json").write_text('{"temp_K": 1000}', encoding="utf-8")

    # 1. Clean prompt contains task instructions and zero mab_* / benchmark leakage
    clean = engine.export_prompt(hosted, {"question_id": qid, "mode": "clean"})
    md = clean["prompt_markdown"]
    assert "mab_submit_solution" not in md
    assert "MatAgentBench" not in md
    assert "test_hidden" not in md
    assert clean["clean_prompt_markdown"] == md

    # 2. export_data_files returns data/ and optional starter_workspace/ files and never leaks tests/ or question.yaml
    starter_src = qdir / "starter_workspace" / "src"
    starter_src.mkdir(parents=True, exist_ok=True)
    (starter_src / "buggy.py").write_text("x = 1\n", encoding="utf-8")
    exported = engine.export_data_files(hosted, {"question_id": qid})
    by_path = {item["path"]: item["kind"] for item in exported["files"]}
    assert by_path.get("data/sample_input.json") == "data"
    assert by_path.get("src/buggy.py") == "starter"
    assert all(not p.startswith("tests/") and p != "question.yaml" for p in by_path)

    # 3. export_data_files blocks agent callers (human-only)
    from dataclasses import replace
    agent_ctx = replace(hosted, actor_id="agent-1")
    with pytest.raises(PermissionDeniedError):
        engine.export_data_files(agent_ctx, {"question_id": qid})

    # 4. Blind Benchmark relationship grants zero mab_* capabilities
    registry = PluginRegistry()
    registry.install(create_plugin())
    blind = registry.relationship("mat.agent_bench.blind_evaluate")
    assert blind.capabilities == ()
    assert "core.agent" in blind.source_traits


def test_pytest_check_does_not_deadlock_with_blocked_stdin_pipe(tmp_path):
    """Regression test for Windows launcher.py stdin pipe deadlock during pytest grading."""
    import os
    import subprocess
    import sys

    engine._ensure_mat_bench_imported()
    from mat_bench.validators import pytest_runner
    assert isinstance(pytest_runner.subprocess, engine._DevNullSubprocessProxy)

    # Spawn a supervised child matching backend/launcher.py: keep stdin PIPE open
    # while a daemon thread blocks on sys.stdin.readline(), then invoke
    # oaw_mat_agent_bench's pytest grading path.
    child_code = r"""
import json, os, sys, threading, time
from pathlib import Path

def watch_parent():
    sys.stdin.readline()

threading.Thread(target=watch_parent, daemon=True).start()
time.sleep(0.2)

from oaw_mat_agent_bench import engine
engine._ensure_mat_bench_imported()
from mat_bench.validators.pytest_runner import run_pytest_check

ws = Path(sys.argv[1])
qdir = Path(sys.argv[2])
ok, reason = run_pytest_check(ws, qdir, {"script": "tests/test_ok.py", "nodeid": "test_pass", "timeout_sec": 10})
print(json.dumps({"ok": ok, "reason": reason}), flush=True)
"""
    ws = tmp_path / "ws"
    qdir = tmp_path / "q"
    (ws).mkdir()
    (qdir / "tests").mkdir(parents=True)
    (qdir / "tests" / "test_ok.py").write_text("def test_pass():\n    assert 1 + 1 == 2\n", encoding="utf-8")

    env = os.environ.copy()
    plugin_src = str(engine.__file__ and os.path.dirname(os.path.dirname(os.path.abspath(engine.__file__))))
    existing_pp = [p for p in sys.path if p]
    env["PYTHONPATH"] = os.pathsep.join([plugin_src, *existing_pp])

    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(ws), str(qdir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        **kwargs,
    )
    try:
        # Read stdout BEFORE closing stdin so the child's watch_parent stays blocked.
        line = proc.stdout.readline()
        assert line, f"Child exited without output; stderr={proc.stderr.read()!r}"
        payload = json.loads(line)
        assert payload == {"ok": True, "reason": "pytest passed"}
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=10)


def test_judge_settings_resolves_oaw_model_reference(hosted, monkeypatch):
    from types import SimpleNamespace
    from oaw_mat_agent_bench import store

    monkeypatch.delenv("MAB_JUDGE_API_KEY", raising=False)
    store.set_judge_config(
        hosted.storage_path,
        {"judge_model": "oaw:model:pro-id", "judge_base_url": "", "judge_api_key": ""},
    )

    def fake_resolve(ref):
        assert ref == "oaw:model:pro-id"
        return SimpleNamespace(
            model_id="openai/deepseek-v4-pro",
            base_url="https://example.invalid/v1",
            api_key="sk-resolved-from-oaw",
        )

    ctx = SimpleNamespace(
        storage_path=hosted.storage_path,
        resolve_secret=lambda _name: None,
        resolve_model=fake_resolve,
    )
    model, base_url, key = engine._judge_settings(ctx)
    assert model == "deepseek-v4-pro"
    assert base_url == "https://example.invalid/v1"
    assert key == "sk-resolved-from-oaw"
