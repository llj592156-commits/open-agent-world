"""Deterministic HTML and MATTER task exports for Research-as-Repo DAG projections."""

from __future__ import annotations

import base64
import io
import re
import zipfile
from typing import Literal

from pydantic import Field

from mkb.spaces.dag_html import render_html
from mkb.spaces.dag_mab import DEFAULT_MAX_TIER, TIERS, build_question_files

from .actions import Request, _bounded, _client
from .dag_benchmark_compiler import (
    _make_oaw_llm_caller,
    _resolve_blind_solver_caller,
    audit_dag_for_benchmark,
    build_compiled_pack_files,
    compile_dag_tasks,
    load_compiled_benchmark,
    save_compiled_benchmark,
)
from .errors import KnowledgeError


class DagAuditRequest(Request):
    projection_id: str


class DagCompiledGetRequest(Request):
    projection_id: str
    question_id: str | None = None


class DagCompileRequest(Request):
    projection_id: str
    model_ref: str | None = None
    blind_solver_model_ref: str | None = None
    max_tier: Literal[
        "T0_CPU_SECONDS",
        "T1_WORKSTATION_MINUTES",
        "T2_WORKSTATION_HOURS",
        "T3_CLUSTER_HOURS",
        "T4_HPC_DAYS",
    ] = DEFAULT_MAX_TIER
    include_debug: bool = True
    max_repair_rounds: int = Field(default=1, ge=0, le=3)
    max_workers: int = Field(default=5, ge=1, le=8)
    reuse_verified: bool = True
    target_ids: list[str] | None = None


class DagExportRequest(Request):
    projection_id: str
    max_tier: Literal[
        "T0_CPU_SECONDS",
        "T1_WORKSTATION_MINUTES",
        "T2_WORKSTATION_HOURS",
        "T3_CLUSTER_HOURS",
        "T4_HPC_DAYS",
    ] = DEFAULT_MAX_TIER
    include_debug: bool = True
    source: Literal["auto", "compiled", "raw"] = "auto"
    include_drafts: bool = False


def _projection_data(context, projection_id: str) -> dict:
    projection = _client(context).oaw_projections.require(projection_id)
    if projection.get("status") != "completed":
        raise KnowledgeError("Export requires a completed projection")
    data = projection.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("commit_dag"), list):
        raise KnowledgeError("This projection is not a Research-as-Repo DAG result")
    return data


def _repo_id(data: dict) -> str:
    metadata = data.get("repo_metadata")
    raw = metadata.get("repo_id") if isinstance(metadata, dict) else None
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw or "research_repo")).strip("._")
    return value or "research_repo"


def dag_audit(context, arguments):
    request = DagAuditRequest.model_validate(arguments)
    audit = audit_dag_for_benchmark(_projection_data(context, request.projection_id))
    return _bounded({"audit": audit})


def _strip_question_prefix(question_id: str, question_files: dict[str, str]) -> dict[str, str]:
    prefix = f"question_bank/{question_id}/"
    stripped: dict[str, str] = {}
    for rel, content in sorted((question_files or {}).items()):
        key = rel[len(prefix):] if rel.startswith(prefix) else rel
        stripped[key] = content
    return stripped


def compiled_dag_benchmark(context, arguments):
    request = DagCompiledGetRequest.model_validate(arguments)
    storage_path = getattr(context, "storage_path", None)
    compiled = load_compiled_benchmark(storage_path, request.projection_id) if storage_path else None
    if not compiled:
        return _bounded({"projection_id": request.projection_id, "compiled": None})

    tasks = compiled.get("tasks") or []
    if request.question_id:
        match = next((t for t in tasks if t.get("question_id") == request.question_id), None)
        if match is None:
            raise KnowledgeError(f"Compiled task not found: {request.question_id}")
        return _bounded({
            "projection_id": request.projection_id,
            "question_id": request.question_id,
            "files": _strip_question_prefix(request.question_id, match.get("question_files") or {}),
        })

    task_summaries = []
    for task in tasks:
        qid = str(task.get("question_id") or "")
        qfiles = _strip_question_prefix(qid, task.get("question_files") or {})
        summary = {k: v for k, v in task.items() if k != "question_files"}
        summary["files"] = list(qfiles.keys())
        task_summaries.append(summary)

    return _bounded({
        "projection_id": request.projection_id,
        "compiled": {
            "compiled_at": compiled.get("compiled_at"),
            "repo_id": compiled.get("repo_id"),
            "max_tier": compiled.get("max_tier"),
            "candidate_qualified": bool(compiled.get("candidate_qualified", compiled.get("benchmark_ready"))),
            "readiness_stage": compiled.get("readiness_stage") or ("candidate_qualified" if compiled.get("benchmark_ready") else "draft"),
            "benchmark_ready": bool(compiled.get("benchmark_ready")),
            "raw_dag_audit_passed": bool(compiled.get("raw_dag_audit_passed")),
            "compiled_undefined_references": list(compiled.get("compiled_undefined_references") or []),
            "compiled_audit": compiled.get("compiled_audit") or {},
            "blind_solver_summary": compiled.get("blind_solver_summary") or {},
            "verified_ids": list(compiled.get("verified_ids") or []),
            "draft_ids": list(compiled.get("draft_ids") or []),
            "skipped_hpc_ids": list(compiled.get("skipped_hpc_ids") or []),
            "tasks": task_summaries,
        },
    })


def compile_dag_benchmark(context, arguments):
    request = DagCompileRequest.model_validate(arguments)
    if request.max_tier not in TIERS:
        raise KnowledgeError(f"max_tier must be one of {', '.join(TIERS)}")
    data = _projection_data(context, request.projection_id)
    llm_caller = _make_oaw_llm_caller(context, request.model_ref)
    blind_solver_caller, blind_solver_model_name = _resolve_blind_solver_caller(
        context,
        primary_model_ref=request.model_ref,
        blind_solver_model_ref=request.blind_solver_model_ref,
        primary_caller=llm_caller,
    )
    storage_path = getattr(context, "storage_path", None)
    existing = load_compiled_benchmark(storage_path, request.projection_id) if storage_path else None

    def _on_progress(snapshot):
        if storage_path:
            save_compiled_benchmark(storage_path, request.projection_id, snapshot)

    compiled = compile_dag_tasks(
        data,
        llm_caller=llm_caller,
        blind_solver_llm_caller=blind_solver_caller,
        blind_solver_model_name=blind_solver_model_name,
        max_tier=request.max_tier,
        include_debug=request.include_debug,
        max_repair_rounds=request.max_repair_rounds,
        target_ids=request.target_ids,
        max_workers=request.max_workers,
        existing_compiled=existing,
        reuse_verified=request.reuse_verified,
        on_progress=_on_progress,
    )
    if storage_path:
        save_compiled_benchmark(storage_path, request.projection_id, compiled)
    task_summaries = [
        {k: v for k, v in task.items() if k != "question_files"}
        for task in compiled.get("tasks", [])
    ]
    return _bounded({
        "projection_id": request.projection_id,
        "compiled_at": compiled["compiled_at"],
        "candidate_qualified": bool(compiled.get("candidate_qualified")),
        "readiness_stage": compiled.get("readiness_stage") or "draft",
        "benchmark_ready": bool(compiled.get("benchmark_ready")),
        "raw_dag_audit_passed": bool(compiled.get("raw_dag_audit_passed")),
        "compiled_undefined_references": list(compiled.get("compiled_undefined_references") or []),
        "compiled_audit": compiled.get("compiled_audit") or {},
        "blind_solver_summary": compiled.get("blind_solver_summary") or {},
        "verified_ids": compiled["verified_ids"],
        "draft_ids": compiled["draft_ids"],
        "skipped_hpc_ids": compiled["skipped_hpc_ids"],
        "audit": compiled["audit"],
        "tasks": task_summaries,
    })


def export_dag_html(context, arguments):
    request = DagExportRequest.model_validate(arguments)
    data = _projection_data(context, request.projection_id)
    html, audit = render_html(data)
    filename = f"{_repo_id(data)}_dag_explorer.html"
    return _bounded({
        "format": "html",
        "filename": filename,
        "media_type": "text/html;charset=utf-8",
        "content_base64": base64.b64encode(html.encode("utf-8")).decode("ascii"),
        "audit": audit,
    })


def export_dag_mab(context, arguments):
    request = DagExportRequest.model_validate(arguments)
    if request.max_tier not in TIERS:
        raise KnowledgeError(f"max_tier must be one of {', '.join(TIERS)}")
    data = _projection_data(context, request.projection_id)
    storage_path = getattr(context, "storage_path", None)
    compiled = (
        load_compiled_benchmark(storage_path, request.projection_id)
        if request.source in ("auto", "compiled") and storage_path
        else None
    )
    use_compiled = bool(
        compiled and (compiled.get("verified_ids") or (request.include_drafts and compiled.get("tasks")))
    )
    if request.source == "compiled" and not use_compiled:
        raise KnowledgeError("No compiled verified benchmark tasks found for this projection; run Compile Benchmark first.")

    if use_compiled and compiled is not None:
        files, summary = build_compiled_pack_files(compiled, include_drafts=request.include_drafts)
        filename = f"{_repo_id(data)}_verified_benchmark.zip"
    else:
        files, summary = build_question_files(
            data, max_tier=request.max_tier, include_debug=request.include_debug
        )
        summary = {**summary, "source": "raw_uncompiled", "verified_ids": []}
        filename = f"{_repo_id(data)}_mab_tasks.zip"

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in sorted(files.items()):
            archive.writestr(path, content)
    return _bounded({
        "format": "mab",
        "filename": filename,
        "media_type": "application/zip",
        "content_base64": base64.b64encode(buffer.getvalue()).decode("ascii"),
        "audit": audit_dag_for_benchmark(data),
        "summary": summary,
    })
