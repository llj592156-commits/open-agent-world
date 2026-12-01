"""Deterministic HTML and MATTER task exports for Research-as-Repo DAG projections."""

from __future__ import annotations

import base64
import io
import re
import zipfile
from typing import Literal

from pydantic import Field

from mkb.spaces.dag_html import audit_dag, render_html
from mkb.spaces.dag_mab import DEFAULT_MAX_TIER, TIERS, build_question_files

from .actions import Request, _bounded, _client
from .errors import KnowledgeError


class DagAuditRequest(Request):
    projection_id: str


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
    audit = audit_dag(_projection_data(context, request.projection_id))
    return _bounded({"audit": audit})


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
    files, summary = build_question_files(
        data, max_tier=request.max_tier, include_debug=request.include_debug
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in sorted(files.items()):
            archive.writestr(path, content)
    filename = f"{_repo_id(data)}_mab_tasks.zip"
    return _bounded({
        "format": "mab",
        "filename": filename,
        "media_type": "application/zip",
        "content_base64": base64.b64encode(buffer.getvalue()).decode("ascii"),
        "audit": audit_dag(data),
        "summary": summary,
    })
