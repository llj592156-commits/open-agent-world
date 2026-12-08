"""Stage 3 Research-as-Repo DAG Benchmark Compiler & Automated Meta-Validator.

Compiles eligible local-CPU DAG commits and debug branches into self-contained,
deterministic MatAgentBench question packs (data/ fixtures, optional
starter_workspace/, behavioral pytest suites with >=85% deterministic weight,
and 0% LLM judge) and gates promotion behind automated Gold / Buggy / Shortcut
subprocess execution.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import io
import json
import logging
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any, Callable
import yaml

from mkb.spaces.dag_html import audit_dag
from mkb.spaces.dag_mab import DEFAULT_MAX_TIER, TIERS

from .errors import KnowledgeError

logger = logging.getLogger(__name__)

LOCAL_CPU_TIERS = {TIERS[0], TIERS[1]}
COMPILED_DIR = "compiled_benchmarks"
BEHAVIORAL_TEST_SCRIPT = "tests/test_behavioral.py"
BLOCKED_SUBMISSION_FILES = {
    "conftest.py", "sitecustomize.py", "usercustomize.py",
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
}
BLOCKED_BINARY_SUFFIXES = {".pyc", ".pyo", ".pyd", ".so", ".dll", ".pth", ".exe"}


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip()).strip("_-") or "task"


def _safe_rel_path(raw: str) -> str:
    cleaned = str(raw or "").strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or cleaned.endswith("/"):
        raise ValueError(f"Unsafe relative path: {raw!r}")
    rel = PurePosixPath(cleaned)
    if rel.is_absolute() or any(part in {"", ".", ".."} for part in rel.parts):
        raise ValueError(f"Path escapes root: {raw!r}")
    if any(ch in '<>:"|?*\x00' for ch in cleaned):
        raise ValueError(f"Invalid path characters: {raw!r}")
    if rel.name.lower() in BLOCKED_SUBMISSION_FILES or rel.suffix.lower() in BLOCKED_BINARY_SUFFIXES:
        raise ValueError(f"Blocked artifact filename: {raw!r}")
    return rel.as_posix()


def audit_dag_for_benchmark(data: dict[str, Any]) -> dict[str, Any]:
    """Extend MKB's static audit_dag with benchmark-readiness semantic checks."""
    base = dict(audit_dag(data))
    commits = data.get("commit_dag") or []
    debugs = data.get("side_branch_debugging_cases") or []
    c0_protocols = " ".join(
        str(x) for x in (((data.get("global_objective_mode3") or {}).get("initial_state_C0") or {})
                         .get("problem_statement_md") or {}).get("mandatory_global_protocols", [])
    )
    c0_weighted = bool(re.search(r"\bweighted\b", c0_protocols, re.I)) and not bool(
        re.search(r"\bunweighted\b", c0_protocols, re.I)
    )

    protocol_conflicts: list[str] = []
    undefined_references: list[str] = []
    local_runnable_ids: list[str] = []
    hpc_only_ids: list[str] = []

    for commit in commits:
        cid = str(commit.get("commit_id") or "?")
        tier = ((commit.get("difficulty_and_compute") or {}).get("self_compute_tier") or "")
        contract_tier = ((commit.get("benchmark_contract") or {}).get("execution_tier") or "")
        if contract_tier == "hpc_only" or tier not in LOCAL_CPU_TIERS:
            hpc_only_ids.append(cid)
        else:
            local_runnable_ids.append(cid)

        prompt = str((commit.get("issue") or {}).get("agent_prompt") or "")
        if c0_weighted and re.search(r"\bunweighted\b", prompt, re.I):
            protocol_conflicts.append(f"{cid}: C0 specifies weighted fit but commit prompt specifies unweighted")

        assertions_blob = json.dumps(commit.get("verification_assertions") or {}, ensure_ascii=False)
        for ref_token in sorted(set(re.findall(r"\breference_[A-Za-z0-9_]+\b", assertions_blob))):
            if ref_token not in prompt:
                undefined_references.append(f"{cid}:{ref_token}")

    for dbg in debugs:
        bname = str(dbg.get("branch_name") or "?")
        tier = str(dbg.get("self_compute_tier") or "")
        contract_tier = ((dbg.get("benchmark_contract") or {}).get("execution_tier") or "")
        if contract_tier == "hpc_only" or tier not in LOCAL_CPU_TIERS:
            hpc_only_ids.append(bname)
        else:
            local_runnable_ids.append(bname)

    base.update({
        "protocol_conflicts": protocol_conflicts,
        "undefined_references": undefined_references,
        "local_runnable_ids": local_runnable_ids,
        "hpc_only_ids": hpc_only_ids,
        "benchmark_ready_structure": (
            bool(base.get("all_passed"))
            and not protocol_conflicts
            and not undefined_references
        ),
    })
    return base


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
        raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("Model response did not contain a JSON object")
    parsed = json.loads(raw[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Model response root must be a JSON object")
    return parsed


def _compiler_trace_log(line: str) -> None:
    """Append a single-line diagnostic trace entry to %TEMP%/oaw_dag_compiler_trace.log."""
    try:
        trace_path = Path(tempfile.gettempdir()) / "oaw_dag_compiler_trace.log"
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with trace_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {line}\n")
    except OSError:
        pass


def _parse_sse_stream(resp, *, stats: dict[str, int] | None = None) -> tuple[str, str | None]:
    """Consume an OpenAI-compatible SSE stream, returning (content, finish_reason)."""
    content_type = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" not in content_type:
        if hasattr(resp, "read"):
            resp.read()
        body = resp.json()
        choice = body["choices"][0]
        msg = choice.get("message") or {}
        content = str(msg.get("content") or "")
        if stats is not None:
            stats["content_chars"] = len(content)
            stats["reasoning_chars"] = len(str(msg.get("reasoning_content") or ""))
        return content, choice.get("finish_reason")

    parts: list[str] = []
    reasoning_chars = 0
    finish_reason: str | None = None
    for raw_line in resp.iter_lines():
        line = raw_line.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except ValueError:
            continue
        choices = chunk.get("choices") or []
        if not choices:
            continue
        choice = choices[0]
        delta = choice.get("delta") or {}
        text = delta.get("content")
        if isinstance(text, str) and text:
            parts.append(text)
        rtext = delta.get("reasoning_content")
        if isinstance(rtext, str) and rtext:
            reasoning_chars += len(rtext)
        fr = choice.get("finish_reason")
        if fr:
            finish_reason = str(fr)
    joined = "".join(parts)
    if stats is not None:
        stats["content_chars"] = len(joined)
        stats["reasoning_chars"] = reasoning_chars
    return joined, finish_reason


DEFAULT_BLIND_SOLVER_MODEL_REF = "qwen4-max"


def _make_oaw_llm_caller(
    context,
    model_ref: str | None = None,
    *,
    fallback_model_ref: str | None = None,
) -> Callable[[list[dict[str, str]]], dict[str, Any]]:
    resolver = getattr(context, "resolve_model", None)
    if resolver is None:
        raise KnowledgeError("This card cannot resolve an OAW model connection for benchmark compilation")
    requested = (model_ref or "oaw:default").strip()
    model_id_override: str | None = None
    try:
        conn = resolver(requested)
    except Exception as exc:
        # Allow bare model IDs (e.g. "qwen4-max") to reuse the primary OAW connection's
        # base_url + api_key when the model is served on the same OpenAI-compatible endpoint
        # without requiring a separate connection entry first.
        is_bare_model_id = bool(requested) and not requested.startswith("oaw:")
        if is_bare_model_id and fallback_model_ref is not None:
            try:
                conn = resolver(fallback_model_ref or "oaw:default")
                model_id_override = requested
                logger.info(
                    "[compile_dag] model_ref=%r not registered in OAW settings; reusing connection from %r with model override",
                    requested,
                    fallback_model_ref or "oaw:default",
                )
            except Exception as fallback_exc:
                raise KnowledgeError(
                    f"Could not resolve model {requested!r} (nor fallback {fallback_model_ref!r}): {fallback_exc}"
                ) from fallback_exc
        else:
            raise KnowledgeError(f"Could not resolve model {requested}: {exc}") from exc

    base_url = (getattr(conn, "base_url", None) or "https://api.openai.com/v1").rstrip("/")
    api_key = getattr(conn, "api_key", None) or ""
    model_id = (model_id_override or str(getattr(conn, "model_id", "") or "")).removeprefix("openai/")
    configured_max = int(getattr(conn, "max_output_tokens", None) or 16384)
    initial_max_tokens = max(16384, min(65536, configured_max))
    escalated_max_tokens = max(initial_max_tokens, min(131072, configured_max))
    thinking_budget_env = os.environ.get("OAW_COMPILER_THINKING_BUDGET", "4096").strip()
    thinking_budget = int(thinking_budget_env) if thinking_budget_env.isdigit() and int(thinking_budget_env) > 0 else None

    def _call(messages: list[dict[str, str]]) -> dict[str, Any]:
        import httpx

        stage_label = "unknown"
        qid_label = ""
        try:
            u = json.loads(messages[-1].get("content") or "{}")
            if isinstance(u, dict):
                stage_label = str(u.get("stage") or ("Repair" if "errors" in u else "A"))
                qid_label = str(u.get("question_id") or "")
        except Exception:
            pass

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if api_key and api_key != "oaw-no-auth":
            headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": initial_max_tokens,
            "stream": True,
        }
        if thinking_budget is not None:
            payload["thinking_budget"] = thinking_budget
        last_exc: Exception | None = None
        timeout = httpx.Timeout(connect=30.0, read=180.0, write=30.0, pool=30.0)
        with httpx.Client(timeout=timeout) as client:
            for attempt in range(1, 4):
                t0 = time.monotonic()
                stats: dict[str, int] = {}
                _compiler_trace_log(
                    f"START model={model_id} stage={stage_label} qid={qid_label} attempt={attempt} "
                    f"max_tokens={payload['max_tokens']} thinking_budget={payload.get('thinking_budget')}"
                )
                try:
                    with client.stream("POST", f"{base_url}/chat/completions", headers=headers, json=payload) as resp:
                        if resp.status_code == 400:
                            err_text = resp.read().decode("utf-8", errors="replace")
                            _compiler_trace_log(f"HTTP400 model={model_id} stage={stage_label} elapsed={time.monotonic()-t0:.1f}s err={err_text[:160]}")
                            if "thinking_budget" in payload and ("thinking" in err_text.lower() or "unknown" in err_text.lower() or "extra" in err_text.lower() or "invalid" in err_text.lower()):
                                payload.pop("thinking_budget", None)
                                continue
                            if "max_tokens" in err_text:
                                payload["max_tokens"] = 32768 if payload["max_tokens"] > 32768 else min(configured_max, 8192)
                                continue
                            raise KnowledgeError(f"Compiler model ({model_id}) HTTP 400: {err_text[:300]}")
                        if resp.status_code != 200:
                            err_text = resp.read().decode("utf-8", errors="replace")
                            _compiler_trace_log(f"HTTP{resp.status_code} model={model_id} stage={stage_label} elapsed={time.monotonic()-t0:.1f}s err={err_text[:160]}")
                            raise KnowledgeError(f"Compiler model ({model_id}) HTTP {resp.status_code}: {err_text[:300]}")
                        content, finish = _parse_sse_stream(resp, stats=stats)
                    elapsed = time.monotonic() - t0
                    _compiler_trace_log(
                        f"DONE model={model_id} stage={stage_label} qid={qid_label} attempt={attempt} "
                        f"elapsed={elapsed:.1f}s finish={finish} content={stats.get('content_chars', 0)} reasoning={stats.get('reasoning_chars', 0)}"
                    )
                    if finish == "length":
                        if payload["max_tokens"] < escalated_max_tokens:
                            payload["max_tokens"] = escalated_max_tokens
                        raise ValueError(
                            f"Compiler model ({model_id}) hit max_tokens ({payload.get('max_tokens')}) and truncated JSON"
                        )
                    return _extract_json_object(content)
                except (httpx.TransportError, ValueError, KeyError) as exc:
                    last_exc = exc
                    _compiler_trace_log(f"ERR model={model_id} stage={stage_label} attempt={attempt} elapsed={time.monotonic()-t0:.1f}s err={str(exc)[:160]}")
                    logger.warning("[compile_dag] LLM stream (%s) attempt %d failed: %s", model_id, attempt, str(exc)[:200])
                    if attempt == 3:
                        break
                    time.sleep(0.8 * attempt)
        raise KnowledgeError(f"Benchmark compiler model ({model_id}) call failed: {last_exc}")

    setattr(_call, "model_name", model_id)
    return _call


def _resolve_blind_solver_caller(
    context,
    *,
    primary_model_ref: str | None,
    blind_solver_model_ref: str | None,
    primary_caller: Callable[[list[dict[str, str]]], dict[str, Any]],
) -> tuple[Callable[[list[dict[str, str]]], dict[str, Any]], str]:
    """Resolve the Step C Blind Solver caller (defaulting to qwen4-max or OAW_BLIND_SOLVER_MODEL)."""
    raw = blind_solver_model_ref
    if raw is None:
        raw = os.environ.get("OAW_BLIND_SOLVER_MODEL", DEFAULT_BLIND_SOLVER_MODEL_REF)
    cleaned = str(raw or "").strip()
    primary_name = str(getattr(primary_caller, "model_name", None) or primary_model_ref or "primary")
    if not cleaned or cleaned.lower() in {"same", "primary", "default"}:
        return primary_caller, primary_name
    caller = _make_oaw_llm_caller(
        context,
        cleaned,
        fallback_model_ref=primary_model_ref or "oaw:default",
    )
    return caller, str(getattr(caller, "model_name", None) or cleaned)


def _normalize_weights(expected_artifacts: list[str], test_criteria: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Assign deterministic weights: 10% artifact_exists, 90% behavioral pytest_check (0% LLM)."""
    if not expected_artifacts:
        raise ValueError("Compiled task must declare at least one expected_artifact")
    if not test_criteria:
        raise ValueError("Compiled task must declare at least one behavioral pytest criterion")

    # 1000 basis points for artifacts (0.10), 9000 basis points for behavioral pytest (0.90)
    art_base, art_rem = divmod(1000, len(expected_artifacts))
    artifact_items = []
    for idx, path in enumerate(expected_artifacts, 1):
        artifact_items.append({
            "id": f"artifact_{idx}",
            "path": _safe_rel_path(path),
            "weight": (art_base + (idx - 1 < art_rem)) / 10_000,
        })

    raw_weights = []
    for item in test_criteria:
        w = float(item.get("weight") or 1.0)
        raw_weights.append(w if math.isfinite(w) and w > 0 else 1.0)
    total_raw = sum(raw_weights) or float(len(test_criteria))
    scaled = [9000.0 * (w / total_raw) for w in raw_weights]
    floors = [int(math.floor(x)) for x in scaled]
    rem = 9000 - sum(floors)
    order = sorted(range(len(scaled)), key=lambda i: -(scaled[i] - floors[i]))
    for i in order[:rem]:
        floors[i] += 1

    pytest_items = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(test_criteria):
        raw_nodeid = str(item.get("nodeid") or "").strip()
        # Strip optional leading file path prefix (e.g. "tests/test_behavioral.py::...")
        if "::" in raw_nodeid and raw_nodeid.split("::", 1)[0].endswith(".py"):
            raw_nodeid = raw_nodeid.split("::", 1)[1].strip()
        nodeid = raw_nodeid
        if not nodeid or not re.match(r"^(?:[A-Za-z_][A-Za-z0-9_]*::)?test_[A-Za-z0-9_]+$", nodeid):
            raise ValueError(f"Invalid pytest nodeid: {item.get('nodeid')!r}")
        cid = _slug(str(item.get("id") or f"pytest_{nodeid.split('::')[-1]}"))
        if cid in seen_ids:
            cid = f"{cid}_{idx + 1}"
        seen_ids.add(cid)
        criterion = str(item.get("criterion") or f"Behavioral test {nodeid} passes.").strip()
        pytest_items.append({
            "id": cid,
            "nodeid": nodeid,
            "criterion": criterion,
            "weight": floors[idx] / 10_000,
        })
    return artifact_items, pytest_items


def _validate_test_source(test_source: str, pytest_items: list[dict[str, Any]]) -> None:
    if not isinstance(test_source, str) or len(test_source.strip()) < 100:
        raise ValueError("test_file_content is too short to be a behavioral test suite")
    if "assert " not in test_source:
        raise ValueError("test_file_content must contain real assert statements")
    for item in pytest_items:
        nodeid = item["nodeid"]
        if "::" in nodeid:
            cls_name, fn_name = nodeid.split("::", 1)
            if not re.search(rf"class\s+{re.escape(cls_name)}\b", test_source):
                raise ValueError(f"test_file_content is missing class {cls_name} for {nodeid}")
            if not re.search(rf"def\s+{re.escape(fn_name)}\s*\(", test_source):
                raise ValueError(f"test_file_content is missing method {fn_name} for {nodeid}")
        else:
            pattern = rf"def\s+{re.escape(nodeid)}\s*\("
            if not re.search(pattern, test_source):
                raise ValueError(f"test_file_content is missing function {nodeid}")


def _write_file_map(root: Path, files: dict[str, str], *, allow_prefix: str | None = None) -> dict[str, str]:
    written: dict[str, str] = {}
    root_resolved = root.resolve()
    for raw_path, content in (files or {}).items():
        rel = _safe_rel_path(raw_path)
        if allow_prefix and not rel.startswith(allow_prefix):
            raise ValueError(f"File {rel!r} must live under {allow_prefix!r}")
        if rel.startswith("tests/") or rel == "question.yaml":
            raise ValueError(f"Protected path cannot be written by task files: {rel!r}")
        target = (root_resolved / rel).resolve()
        if not target.is_relative_to(root_resolved):
            raise ValueError(f"Path escapes workspace: {rel!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        text = str(content)
        target.write_text(text, encoding="utf-8")
        written[rel] = text
    return written


def _run_subprocess(cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 30) -> subprocess.CompletedProcess:
    # Always pass stdin=subprocess.DEVNULL to avoid Windows launcher.py stdin pipe deadlocks.
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


def _materialize_data_files(spec: dict[str, Any]) -> dict[str, str]:
    """Produce deterministic data/* files from inline data_files and/or fixture_generator_py."""
    data_files: dict[str, str] = {}
    raw_inline = spec.get("data_files") or {}
    if isinstance(raw_inline, dict):
        for raw_path, content in raw_inline.items():
            rel = _safe_rel_path(raw_path)
            if not rel.startswith("data/"):
                rel = f"data/{rel}"
            data_files[rel] = str(content)

    gen_script = str(spec.get("fixture_generator_py") or "").strip()
    if gen_script:
        with TemporaryDirectory() as tmp:
            tmp_root = Path(tmp).resolve()
            (tmp_root / "data").mkdir(parents=True, exist_ok=True)
            script_path = tmp_root / "_gen_fixture.py"
            script_path.write_text(gen_script, encoding="utf-8")
            env = {
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            result = _run_subprocess([sys.executable, "-I", str(script_path)], cwd=tmp_root, env=env, timeout=30)
            if result.returncode != 0:
                raise ValueError(
                    f"fixture_generator_py failed (exit {result.returncode}): "
                    f"{(result.stderr or result.stdout)[-400:]}"
                )
            for generated in sorted((tmp_root / "data").rglob("*")):
                if generated.is_file() and not generated.is_symlink():
                    rel = _safe_rel_path(generated.relative_to(tmp_root).as_posix())
                    raw_bytes = generated.read_bytes()
                    try:
                        text = raw_bytes.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise ValueError(
                            f"fixture_generator_py wrote non-UTF-8 binary file {rel!r} ({exc}). "
                            "All data/* fixtures MUST be plain UTF-8 text (JSON/CSV/TXT/CIF/POSCAR), "
                            "NEVER binary pickle/pt files! Replace binary serialization with UTF-8 JSON."
                        ) from exc
                    if "\x00" in text:
                        raise ValueError(
                            f"fixture_generator_py wrote NUL-containing binary file {rel!r}. "
                            "All data/* fixtures MUST be plain UTF-8 text (JSON/CSV/TXT/CIF/POSCAR)."
                        )
                    data_files[rel] = text

    if not data_files:
        raise ValueError("Compiled task must produce at least one fixed input file under data/")
    return data_files


def _classify_pytest_outcome(returncode: int, output: str) -> str:
    """Distinguish behavioral assertion failures from collection/import/runtime errors."""
    if returncode == 0:
        return "passed"
    if returncode in {2, 3, 4, 5}:
        return "collection_error"
    low = output.lower()
    if "error collecting" in low or "no tests ran" in low:
        return "collection_error"
    # If pytest ran the test (returncode == 1) and raised an assertion failure (`AssertionError`
    # or pytest's `E   assert ...`), do NOT misclassify it as collection_error just because a
    # subprocess stderr message embedded in the assertion text mentions ImportError/ModuleNotFoundError.
    if "assertionerror" in low or re.search(r"(?m)^\s*e\s+assert\b", low):
        return "assertion_failed"
    if (
        "syntaxerror" in low
        or "indentationerror" in low
        or "importerror" in low
        or "modulenotfounderror" in low
    ):
        return "collection_error"
    if "assert " in low:
        return "assertion_failed"
    return "runtime_error"


def _collect_submission_files(build_ws: Path, readonly_data_paths: set[str]) -> dict[str, bytes]:
    """Collect non-input files from build_ws matching MatAgentBench sandbox collection."""
    skip_dirs = {"__pycache__", ".pytest_cache", ".git", "node_modules", ".venv", "venv"}
    submitted: dict[str, bytes] = {}
    for entry in sorted(build_ws.rglob("*")):
        if not entry.is_file() or entry.is_symlink():
            continue
        rel_parts = entry.relative_to(build_ws).parts
        if any(part in skip_dirs for part in rel_parts):
            continue
        rel = entry.relative_to(build_ws).as_posix()
        if rel in readonly_data_paths:
            continue
        if entry.name.lower() in BLOCKED_SUBMISSION_FILES or entry.suffix.lower() in BLOCKED_BINARY_SUFFIXES:
            continue
        submitted[rel] = entry.read_bytes()
    return submitted


def _run_solution_and_grade(
    *,
    data_files: dict[str, str],
    starter_files: dict[str, str],
    solution_files: dict[str, str],
    run_command: list[str] | None,
    test_source: str,
    artifact_items: list[dict[str, Any]],
    pytest_items: list[dict[str, Any]],
    timeout_sec: int = 30,
) -> dict[str, Any]:
    """Execute one candidate solution in a build workspace, then grade a clean OAW-parity submission workspace."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        build_ws = root / "build_workspace"
        grade_ws = root / "grade_workspace"
        qdir = root / "question"
        build_ws.mkdir()
        grade_ws.mkdir()
        (qdir / "tests").mkdir(parents=True)
        (qdir / "data").mkdir(parents=True)

        _write_file_map(qdir, data_files, allow_prefix="data/")
        _write_file_map(build_ws, data_files, allow_prefix="data/")
        if starter_files:
            _write_file_map(build_ws, starter_files)
        if solution_files:
            _write_file_map(build_ws, solution_files)

        test_file = qdir / BEHAVIORAL_TEST_SCRIPT
        test_file.write_text(test_source, encoding="utf-8")

        def _make_env(ws_path: Path) -> dict[str, str]:
            env = os.environ.copy()
            env.pop("PYTEST_ADDOPTS", None)
            env.pop("PYTEST_PLUGINS", None)
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            env["MAT_BENCH_WORKSPACE"] = str(ws_path)
            env["MAT_BENCH_QUESTION_DIR"] = str(qdir)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            py_paths = [str(p) for p in (ws_path / "src", ws_path) if p.is_dir()]
            if env.get("PYTHONPATH"):
                py_paths.append(env["PYTHONPATH"])
            env["PYTHONPATH"] = os.pathsep.join(py_paths)
            return env

        # Phase 1: Execute candidate in build_ws (mirrors Agent running inside Sandbox)
        run_error = ""
        run_timed_out = False
        if run_command and isinstance(run_command, list):
            cmd = [str(tok) for tok in run_command if str(tok).strip()]
            if cmd:
                if cmd[0].lower() in {"python", "python3", "py"}:
                    cmd = [sys.executable, *cmd[1:]]
                elif not cmd[0].endswith(".py"):
                    raise ValueError(f"Unsupported run_command executable: {cmd[0]!r}")
                else:
                    cmd = [sys.executable, *cmd]
                try:
                    proc = _run_subprocess(cmd, cwd=build_ws, env=_make_env(build_ws), timeout=timeout_sec)
                    if proc.returncode != 0:
                        run_error = f"run_command exit {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}"
                except subprocess.TimeoutExpired:
                    run_timed_out = True
                    run_error = f"run_command timed out after {timeout_sec}s"

        # Phase 2: Collect submitted files & reconstruct a clean grading workspace
        # (mirrors MatAgentBench engine.py: question data/* + submitted files ONLY)
        submitted_bytes = _collect_submission_files(build_ws, set(data_files.keys()))
        _write_file_map(grade_ws, data_files, allow_prefix="data/")
        for rel, raw in submitted_bytes.items():
            dst = (grade_ws / rel).resolve()
            if not dst.is_relative_to(grade_ws):
                raise ValueError(f"Submitted path escapes grading workspace: {rel!r}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw)

        grade_env = _make_env(grade_ws)
        criteria_results = []
        missing_artifact_ids: list[str] = []
        total_score = 0.0
        for item in artifact_items:
            exists = item["path"] in submitted_bytes
            if exists:
                total_score += item["weight"]
            else:
                missing_artifact_ids.append(item["id"])
            criteria_results.append({
                "id": item["id"],
                "passed": exists,
                "failure_kind": "passed" if exists else "missing_artifact",
                "weight": item["weight"],
                "detail": "found" if exists else f"missing {item['path']} (not in submitted non-baseline artifacts)",
            })

        assertion_failed_ids: list[str] = []
        collection_error_ids: list[str] = []
        timeout_ids: list[str] = []
        runtime_error_ids: list[str] = []

        for item in pytest_items:
            target = f"{test_file}::{item['nodeid']}"
            try:
                res = _run_subprocess(
                    [
                        sys.executable, "-m", "pytest", target,
                        "-q", "--tb=short", "-o", "addopts=", "-p", "no:cacheprovider",
                    ],
                    cwd=grade_ws,
                    env=grade_env,
                    timeout=timeout_sec,
                )
                combined_out = (res.stdout + "\n" + res.stderr).strip()
                fkind = _classify_pytest_outcome(res.returncode, combined_out)
                passed = fkind == "passed"
                detail = "passed" if passed else combined_out[-350:]
            except subprocess.TimeoutExpired:
                fkind = "timeout"
                passed = False
                detail = f"pytest timed out after {timeout_sec}s"
            if passed:
                total_score += item["weight"]
            elif fkind == "assertion_failed":
                assertion_failed_ids.append(item["id"])
            elif fkind == "collection_error":
                collection_error_ids.append(item["id"])
            elif fkind == "timeout":
                timeout_ids.append(item["id"])
            else:
                runtime_error_ids.append(item["id"])
            criteria_results.append({
                "id": item["id"],
                "nodeid": item["nodeid"],
                "passed": passed,
                "failure_kind": fkind,
                "weight": item["weight"],
                "detail": detail,
            })

        return {
            "score": round(total_score, 4),
            "passed": all(c["passed"] for c in criteria_results),
            "passed_count": sum(1 for c in criteria_results if c["passed"]),
            "total_count": len(criteria_results),
            "run_error": run_error,
            "run_timed_out": run_timed_out,
            "submitted_files": sorted(submitted_bytes.keys()),
            "missing_artifact_ids": missing_artifact_ids,
            "assertion_failed_ids": assertion_failed_ids,
            "collection_error_ids": collection_error_ids,
            "timeout_ids": timeout_ids,
            "runtime_error_ids": runtime_error_ids,
            "criteria": criteria_results,
        }


def _is_symbol_declared_in_prompt(symbol: str, prompt_markdown: str) -> bool:
    """Return True if `symbol` is explicitly declared as a code API in `prompt_markdown`.

    Avoids false matches against English prose (e.g. 'Build periodic...') or filenames
    (e.g. 'build_graphs.py') by requiring code-style declaration syntax.
    """
    if not symbol or not prompt_markdown:
        return False
    esc = re.escape(symbol)
    patterns = (
        rf"`{esc}`",                                   # `build`
        rf"`[^`\n]*\b{esc}\s*\(",                      # `build(...)` or `src/x.py: build(...)`
        rf"\b(?:def|class)\s+{esc}\b",                 # def build( / class Model
        rf"(?<![A-Za-z0-9_/.-]){esc}\s*\(",            # build( in prose or code block
        rf"\.{esc}\b",                                 # mod.build / obj.forward
    )
    return any(re.search(pat, prompt_markdown) for pat in patterns)


def _starter_defined_symbols(starter_files: dict[str, str]) -> set[str]:
    """Return top-level function/class names already visible to the agent in starter_workspace."""
    defined: set[str] = set()
    for rel, content in (starter_files or {}).items():
        if not str(rel).endswith(".py"):
            continue
        try:
            tree = ast.parse(str(content))
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(node.name)
    return defined


def _check_public_api_contract(
    prompt_markdown: str,
    test_file_content: str,
    solution_files: dict[str, str],
    starter_files: dict[str, str] | None = None,
) -> list[str]:
    """AST gate ensuring tests/test_behavioral.py only calls agent APIs declared in prompt_markdown."""
    try:
        tree = ast.parse(test_file_content)
    except SyntaxError:
        return []

    agent_mod_names: set[str] = set()
    for rel in solution_files:
        p = PurePosixPath(rel)
        if p.suffix == ".py" and p.stem != "__init__":
            agent_mod_names.add(p.stem)
            parts = list(p.with_suffix("").parts)
            if parts and parts[0] == "src":
                parts = parts[1:]
            if parts:
                agent_mod_names.add(".".join(parts))

    def _is_dynamic_loader_call(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        attr = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
        return attr in {"import_module", "module_from_spec"}

    # Pass 1: find helper functions in test_behavioral.py that load and return the agent module
    loader_funcs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            if any(_is_dynamic_loader_call(sub) for sub in ast.walk(node)):
                loader_funcs.add(node.name)

    # Pass 2: collect module variable bindings and directly imported/called agent symbols
    module_vars: set[str] = set()
    called_symbols: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if alias.name in agent_mod_names or root in agent_mod_names:
                    module_vars.add(alias.asname or root)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if node.module in agent_mod_names or root in agent_mod_names:
                for alias in node.names:
                    if alias.name != "*" and not alias.name.startswith("_"):
                        called_symbols.add(alias.name)
        elif isinstance(node, ast.Assign):
            is_mod_val = _is_dynamic_loader_call(node.value) or (
                isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id in loader_funcs
            )
            if is_mod_val:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        module_vars.add(target.id)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in module_vars
                and not node.func.attr.startswith("_")
            ):
                called_symbols.add(node.func.attr)
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in module_vars
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and not node.args[1].value.startswith("_")
            ):
                called_symbols.add(node.args[1].value)

    starter_syms = _starter_defined_symbols(starter_files or {})
    missing = sorted(
        sym for sym in called_symbols
        if sym not in starter_syms and not _is_symbol_declared_in_prompt(sym, prompt_markdown)
    )
    if not missing:
        return []
    joined = ", ".join(repr(s) for s in missing)
    return [
        f"Hidden API leak: tests/test_behavioral.py calls undeclared agent symbol(s) {joined} "
        "that are not explicitly declared as Python APIs in prompt_markdown. "
        "Add their exact signatures to a `## Required Python API` section in prompt_markdown, "
        "or rewrite tests to use only prompt-declared APIs / CLI outputs."
    ]


_ID_COLUMNS = {"id", "sample_id", "material_id", "row", "row_id", "index", "idx", "name", "uid"}


def _check_training_fixture_diversity(prompt_markdown: str, data_files: dict[str, str]) -> list[str]:
    """Detect degenerate training/fitting fixtures where effective (feature, target) rows are all identical."""
    if not re.search(r"\b(train(?:ing)?|epochs?|mini-?batch|regression|fit(?:ting)?)\b", prompt_markdown, re.I):
        return []
    errors: list[str] = []
    for rel, content in sorted(data_files.items()):
        rows: list[dict[str, Any]] = []
        if rel.endswith(".csv"):
            try:
                rows = list(csv.DictReader(io.StringIO(content)))
            except csv.Error:
                continue
        elif rel.endswith(".json"):
            try:
                parsed = json.loads(content)
            except ValueError:
                continue
            if isinstance(parsed, list) and parsed and all(isinstance(r, dict) for r in parsed):
                rows = parsed
        if len(rows) < 8:
            continue
        effective_keys = [k for k in rows[0].keys() if str(k or "").strip().lower() not in _ID_COLUMNS]
        if not effective_keys:
            continue
        distinct = {
            tuple(json.dumps(r.get(k), sort_keys=True) for k in effective_keys)
            for r in rows
        }
        if len(distinct) <= 1:
            errors.append(
                f"Degenerate training fixture {rel!r}: {len(rows)} rows collapse to only "
                f"{len(distinct)} unique effective feature/target row after excluding ID columns "
                f"({', '.join(effective_keys)}). Provide non-degenerate variation across samples."
            )
    return errors


def _check_unit_and_formula_contract(
    prompt_markdown: str,
    unit_contract: dict[str, Any] | None,
    formula_checks: list[str] | None,
) -> list[str]:
    """Check structured unit_contract / formula_checks consistency against prompt_markdown.

    Catches dimensional contradictions such as declaring Ea_eV in eV with k_B in J/K while writing
    `Ea_eV = -slope * k_B * ln(10)` without dividing by elementary charge `q` / `e`.
    """
    errors: list[str] = []
    uc = {str(k).strip(): str(v).strip() for k, v in (unit_contract or {}).items() if str(k).strip()}
    formulas = [str(f).strip() for f in (formula_checks or []) if str(f).strip()]
    if not uc and not formulas:
        return errors

    _math_funcs = {"cos", "sin", "tan", "log", "ln", "exp", "sqrt", "abs", "sum", "mean", "std", "min", "max"}
    for formula in formulas:
        if "=" in formula:
            lhs = formula.split("=", 1)[0].strip()
            m_ident = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)", lhs)
            base_ident = m_ident.group(1) if m_ident else ""
            if base_ident and base_ident.lower() not in _math_funcs:
                if not re.search(rf"\b{re.escape(base_ident)}\b", prompt_markdown):
                    errors.append(
                        f"Formula contract target {base_ident!r} (from {lhs!r}) in formula_checks is missing from prompt_markdown"
                    )

    # Check explicit J/K -> eV conversion consistency when unit_contract declares both
    kb_is_joule = any(
        k.lower() in {"k_b", "kb"} and "j" in v.lower() and "ev" not in v.lower()
        for k, v in uc.items()
    )
    if kb_is_joule:
        ev_targets = [k for k, v in uc.items() if v.lower() == "ev" or k.lower().endswith("_ev")]
        for target in ev_targets:
            # Find any inline assignment in prompt_markdown assigning target using k_B
            for m in re.finditer(
                rf"\b{re.escape(target)}\s*=\s*([^\n.;,`]+)",
                prompt_markdown,
            ):
                rhs = m.group(1)
                if re.search(r"\bk_?[bB]\b", rhs) and not re.search(r"(/\s*(?:q|e|e_charge|q_e|1\.602)\b|/\s*\([^)]*(?:q|e)\b)", rhs):
                    errors.append(
                        f"Dimensional unit mismatch in prompt_markdown: {target!r} is declared in eV "
                        f"with k_B in J/K, but formula `{m.group(0).strip()}` omits dividing by elementary charge q/e"
                    )
    return errors


def _check_cli_isolation_antipattern(test_source: str) -> list[str]:
    """Detect CLI isolation false-negative antipattern in test_behavioral.py.

    Flags test functions that run an original workspace script (e.g. `WS / 'scripts/...'`
    or `WS / 'src/...'`) with `cwd=tmp_path` WITHOUT copying the script/repo into `tmp_path`
    AND WITHOUT passing an explicit output-path CLI flag (`--out`, `--output`, etc.).
    Such tests break any legitimate agent solution that resolves paths relative to
    `Path(__file__).resolve().parents[1]` instead of `Path.cwd()`.
    """
    errors: list[str] = []
    try:
        tree = ast.parse(test_source)
    except SyntaxError:
        return errors

    ws_names = {"WS", "WORKSPACE", "REPO_ROOT"}
    out_flags = ("--out", "--output", "-o", "--results", "--dest", "--dir")

    def _mentions_ws_script(node: ast.AST) -> bool:
        try:
            src = ast.unparse(node)
        except Exception:
            return False
        if not any(re.search(rf"\b{name}\b", src) for name in ws_names):
            return False
        return bool(re.search(r"['\"](?:scripts|src)/[^'\"]+\.py['\"]|\.py['\"]", src))

    def _mentions_tmp_path(node: ast.AST) -> bool:
        try:
            src = ast.unparse(node)
        except Exception:
            return False
        return "tmp_path" in src

    def _copies_code_into_tmp(fn_node: ast.AST) -> bool:
        try:
            fn_src = ast.unparse(fn_node)
        except Exception:
            return False
        # Full-repo copytree or copying scripts/src into tmp_path
        if re.search(r"copytree\(\s*(?:WS|WORKSPACE|REPO_ROOT)\b\s*,", fn_src):
            return True
        if re.search(r"copy(?:tree|2)?\([^)]*(?:scripts|src)[^)]*tmp_path", fn_src):
            return True
        return False

    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
            continue
        if _copies_code_into_tmp(node):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            func_name = ""
            if isinstance(sub.func, ast.Attribute):
                func_name = sub.func.attr
            elif isinstance(sub.func, ast.Name):
                func_name = sub.func.id
            if func_name not in {"run", "check_call", "check_output", "Popen"}:
                continue
            cwd_kw = next((kw.value for kw in sub.keywords if kw.arg == "cwd"), None)
            if cwd_kw is None or not _mentions_tmp_path(cwd_kw):
                continue
            cmd_node = sub.args[0] if sub.args else next((kw.value for kw in sub.keywords if kw.arg == "args"), None)
            if cmd_node is None or not _mentions_ws_script(cmd_node):
                continue
            cmd_src = ""
            try:
                cmd_src = ast.unparse(cmd_node)
            except Exception:
                pass
            if any(flag in cmd_src for flag in out_flags):
                continue
            errors.append(
                f"CLI isolation antipattern in {node.name}: subprocess invokes original workspace script "
                f"with cwd=tmp_path without copying the repository into tmp_path or passing an explicit "
                f"output-path flag. Copy the repo into tmp_path (excluding results/ and caches) and run "
                f"the copied script inside tmp_path so solutions using Path(__file__).resolve() are not falsely rejected."
            )
            break
    return errors


def verify_compiled_spec(
    spec: dict[str, Any],
    *,
    is_debug: bool = False,
    require_alternative_gold: bool = False,
    require_shortcut_partial: bool = False,
) -> dict[str, Any]:
    """Run the Meta-Validation Gate (Gold==1.0, optional/required Alt Gold==1.0, Buggy/Shortcut/Shortcut_Partial behavioral rejection)."""
    errors: list[str] = []
    expected_artifacts = [str(p) for p in (spec.get("expected_artifacts") or []) if str(p).strip()]
    test_criteria = list(spec.get("test_criteria") or [])
    test_source = str(spec.get("test_file_content") or "")
    prompt_markdown = str(spec.get("prompt_markdown") or "")

    artifact_items, pytest_items = _normalize_weights(expected_artifacts, test_criteria)
    _validate_test_source(test_source, pytest_items)
    errors.extend(_check_cli_isolation_antipattern(test_source))
    data_files = _materialize_data_files(spec)

    readonly_overlap = sorted({item["path"] for item in artifact_items} & set(data_files))
    if readonly_overlap:
        errors.append(
            "expected_artifacts must ONLY list agent-produced deliverables, NOT read-only input "
            f"files from data_files (MatAgentBench excludes data/* baseline files from artifact_exists): {readonly_overlap}"
        )

    # Enforce exact `data/...` path parity across data_files, prompt_markdown, and tests.
    for data_rel in sorted(data_files):
        bare_rel = data_rel[len("data/"):] if data_rel.startswith("data/") else data_rel
        if "/" not in bare_rel:
            continue
        bare_pat = rf"(?<![A-Za-z0-9_/.-]){re.escape(bare_rel)}(?![A-Za-z0-9_.-])"
        if re.search(bare_pat, prompt_markdown):
            errors.append(
                f"Data path mismatch in prompt_markdown: {data_rel!r} is staged under data/, "
                f"so prompt_markdown MUST reference {data_rel!r}, NOT bare {bare_rel!r}"
            )
        if re.search(bare_pat, test_source):
            errors.append(
                f"Data path mismatch in test_file_content: {data_rel!r} is staged under data/, "
                f"so tests MUST reference {data_rel!r}, NOT bare {bare_rel!r}"
            )

    raw_starter = spec.get("starter_workspace") or {}
    starter_files: dict[str, str] = {}
    if isinstance(raw_starter, dict):
        for k, v in raw_starter.items():
            starter_files[_safe_rel_path(k)] = str(v)

    if is_debug and not starter_files:
        raise ValueError("Debug benchmark task must include non-empty buggy starter_workspace files")

    gold = spec.get("gold_solution") or {}
    gold_files = {_safe_rel_path(k): str(v) for k, v in (gold.get("files") or {}).items()}
    gold_cmd = gold.get("run_command") if isinstance(gold.get("run_command"), list) else None
    if not gold_files:
        raise ValueError("Compiled task must provide gold_solution.files")

    errors.extend(_check_public_api_contract(prompt_markdown, test_source, {**starter_files, **gold_files}, starter_files))
    errors.extend(_check_training_fixture_diversity(prompt_markdown, data_files))
    errors.extend(
        _check_unit_and_formula_contract(
            prompt_markdown,
            spec.get("unit_contract") if isinstance(spec.get("unit_contract"), dict) else None,
            spec.get("formula_checks") if isinstance(spec.get("formula_checks"), list) else None,
        )
    )

    gold_report = _run_solution_and_grade(
        data_files=data_files,
        starter_files=starter_files,
        solution_files=gold_files,
        run_command=gold_cmd,
        test_source=test_source,
        artifact_items=artifact_items,
        pytest_items=pytest_items,
    )
    if gold_report["run_error"]:
        errors.append(f"Gold solution run_command failed: {gold_report['run_error']}")
    if not gold_report["passed"] or gold_report["score"] < 0.999:
        failed = [
            f"{c['id']} ({c.get('failure_kind')}): {c['detail']}"
            for c in gold_report["criteria"] if not c["passed"]
        ]
        errors.append(f"Gold solution failed (score={gold_report['score']}): " + "; ".join(failed)[:600])

    alt_gold_report: dict[str, Any] | None = None
    alt_gold = spec.get("alternative_gold_solution")
    if isinstance(alt_gold, dict) and alt_gold.get("files"):
        alt_files = {_safe_rel_path(k): str(v) for k, v in (alt_gold.get("files") or {}).items()}
        alt_cmd = alt_gold.get("run_command") if isinstance(alt_gold.get("run_command"), list) else gold_cmd
        alt_gold_report = _run_solution_and_grade(
            data_files=data_files,
            starter_files=starter_files,
            solution_files=alt_files,
            run_command=alt_cmd,
            test_source=test_source,
            artifact_items=artifact_items,
            pytest_items=pytest_items,
        )
        if alt_gold_report["run_error"]:
            errors.append(f"Alternative valid solution run_command failed: {alt_gold_report['run_error']}")
        if not alt_gold_report["passed"] or alt_gold_report["score"] < 0.999:
            failed = [
                f"{c['id']} ({c.get('failure_kind')}): {c['detail']}"
                for c in alt_gold_report["criteria"] if not c["passed"]
            ]
            errors.append(
                f"Alternative valid solution rejected (over-specified tests or prompt gap, score={alt_gold_report['score']}): "
                + "; ".join(failed)[:600]
            )
    elif require_alternative_gold:
        errors.append("Missing required alternative_gold_solution (independent valid implementation must pass 1.0)")

    counterexamples = list(spec.get("counterexamples") or [])
    if is_debug and starter_files:
        # Automatically verify that the unmodified buggy starter_workspace fails before fixing.
        counterexamples = [
            {
                "name": "unmodified_buggy_starter",
                "kind": "buggy",
                "files": {},
                "run_command": gold_cmd,
                "allow_runtime_failure": True,
            },
            *counterexamples,
        ]

    if len(counterexamples) < 2:
        errors.append("At least 2 counterexamples (domain buggy + shortcut/fake) are required")

    has_shortcut = any(str(ce.get("kind") or "").lower() == "shortcut" for ce in counterexamples)
    if not has_shortcut:
        errors.append("Missing at least one kind='shortcut' anti-reward-hacking counterexample")
    has_shortcut_partial = any(str(ce.get("kind") or "").lower() == "shortcut_partial" for ce in counterexamples)
    if require_shortcut_partial and not has_shortcut_partial:
        errors.append("Missing required kind='shortcut_partial' surgical integration-cheat counterexample")

    pytest_weight_by_id = {item["id"]: float(item["weight"]) for item in pytest_items}
    pytest_id_by_nodeid = {item["nodeid"]: item["id"] for item in pytest_items}

    def _resolve_pytest_id(token: str) -> str | None:
        if token in pytest_weight_by_id:
            return token
        return pytest_id_by_nodeid.get(token)

    ce_reports = []
    for idx, ce in enumerate(counterexamples):
        name = str(ce.get("name") or f"counterexample_{idx + 1}")
        kind = str(ce.get("kind") or "buggy").lower()
        ce_files = {_safe_rel_path(k): str(v) for k, v in (ce.get("files") or {}).items()}
        ce_cmd = ce.get("run_command") if isinstance(ce.get("run_command"), list) else gold_cmd
        allow_runtime_failure = bool(ce.get("allow_runtime_failure")) or name == "unmodified_buggy_starter"
        must_fail = [str(m).strip() for m in (ce.get("must_fail_criteria") or []) if str(m).strip()]
        raw_allowed = ce.get("allowed_failure_criteria")
        allowed_fail = (
            [str(a).strip() for a in raw_allowed if str(a).strip()]
            if isinstance(raw_allowed, list) else None
        )

        rep = _run_solution_and_grade(
            data_files=data_files,
            starter_files=starter_files,
            solution_files=ce_files,
            run_command=ce_cmd,
            test_source=test_source,
            artifact_items=artifact_items,
            pytest_items=pytest_items,
        )
        ce_reasons: list[str] = []
        target_weight = 0.0

        if rep["collection_error_ids"]:
            ce_reasons.append(f"pytest collection/import error on {rep['collection_error_ids']}")
        if rep["timeout_ids"] or rep["run_timed_out"]:
            ce_reasons.append(f"timed out (run={rep['run_timed_out']}, pytest={rep['timeout_ids']})")
        if rep["run_error"] and not allow_runtime_failure:
            ce_reasons.append(f"run_command crashed instead of failing behavioral assertions: {rep['run_error'][:160]}")

        if kind == "shortcut_partial":
            threshold = 0.85
            if rep["runtime_error_ids"]:
                ce_reasons.append(f"pytest runtime_error on {rep['runtime_error_ids']} (must fail via assertion)")
            if rep["missing_artifact_ids"]:
                ce_reasons.append(f"missing_artifact_ids={rep['missing_artifact_ids']} (surgical cheat must produce all artifacts)")
            if not must_fail:
                ce_reasons.append("shortcut_partial MUST declare non-empty must_fail_criteria targeting pytest_check criteria")
            else:
                resolved_must: list[str] = []
                unknown_must: list[str] = []
                for m in must_fail:
                    rid = _resolve_pytest_id(m)
                    if rid is None:
                        unknown_must.append(m)
                    elif rid not in resolved_must:
                        resolved_must.append(rid)
                if unknown_must:
                    ce_reasons.append(f"must_fail_criteria not valid pytest_check criteria: {unknown_must}")
                target_weight = round(sum(pytest_weight_by_id[cid] for cid in resolved_must), 4)
                if target_weight < 0.15 - 1e-9:
                    ce_reasons.append(f"target pytest weight {target_weight} < 0.15 (must target a core behavioral test)")
                max_allowed_score = round(1.0 - max(0.15, target_weight), 4)
                threshold = max_allowed_score
                if rep["passed"] or rep["score"] > max_allowed_score + 1e-6:
                    ce_reasons.append(f"scored {rep['score']} (must be FAIL and <= {max_allowed_score})")
                missed = [cid for cid in resolved_must if cid not in rep["assertion_failed_ids"]]
                if missed:
                    ce_reasons.append(f"must_fail_criteria not caught via assertion failure: {missed}")
                if allowed_fail is not None:
                    resolved_allowed = {
                        rid for a in allowed_fail if (rid := _resolve_pytest_id(a)) is not None
                    }
                    unexpected = [
                        cid for cid in rep["assertion_failed_ids"]
                        if cid not in set(resolved_must) and cid not in resolved_allowed
                    ]
                    if unexpected:
                        ce_reasons.append(
                            f"triggered unrelated assertion failures outside must_fail/allowed_failure_criteria: {unexpected}"
                        )
        else:
            threshold = 0.60 if kind == "shortcut" else 0.75
            if rep["passed"] or rep["score"] >= threshold:
                ce_reasons.append(f"scored {rep['score']} (must be < {threshold} and FAIL)")
            if not rep["assertion_failed_ids"] and not (allow_runtime_failure and (rep["run_error"] or rep["runtime_error_ids"])):
                ce_reasons.append("did not fail any behavioral pytest assertion (only execution/missing-artifact failure)")
            if must_fail:
                failed_assert_keys = set(rep["assertion_failed_ids"]) | {
                    c["nodeid"] for c in rep["criteria"]
                    if c.get("nodeid") and c.get("failure_kind") == "assertion_failed"
                }
                missed = [m for m in must_fail if m not in failed_assert_keys]
                if missed:
                    ce_reasons.append(f"must_fail_criteria not caught via assertion failure: {missed}")

        rejected_properly = len(ce_reasons) == 0
        if not rejected_properly:
            errors.append(f"Counterexample {name!r} ({kind}) invalid: " + "; ".join(ce_reasons))

        ce_reports.append({
            "name": name,
            "kind": kind,
            "score": rep["score"],
            "passed": rep["passed"],
            "threshold": threshold,
            "target_weight": target_weight,
            "run_error": rep["run_error"],
            "missing_artifact_ids": rep["missing_artifact_ids"],
            "assertion_failed_ids": rep["assertion_failed_ids"],
            "collection_error_ids": rep["collection_error_ids"],
            "timeout_ids": rep["timeout_ids"],
            "runtime_error_ids": rep["runtime_error_ids"],
            "must_fail_criteria": must_fail,
            "allowed_failure_criteria": allowed_fail,
            "rejected_properly": rejected_properly,
        })

    return {
        "verified": len(errors) == 0,
        "errors": errors,
        "gold_report": gold_report,
        "alternative_gold_report": alt_gold_report,
        "counterexample_reports": ce_reports,
        "data_files": data_files,
        "starter_files": starter_files,
        "artifact_items": artifact_items,
        "pytest_items": pytest_items,
    }


def _preview_gold_run(spec_a: dict[str, Any]) -> dict[str, Any]:
    """Materialize data/* and run gold_solution once so Step B sees exact runtime outputs."""
    data_files = _materialize_data_files(spec_a)
    raw_starter = spec_a.get("starter_workspace") or {}
    starter_files = {_safe_rel_path(k): str(v) for k, v in raw_starter.items()} if isinstance(raw_starter, dict) else {}
    gold = spec_a.get("gold_solution") or {}
    gold_files = {_safe_rel_path(k): str(v) for k, v in (gold.get("files") or {}).items()}
    gold_cmd = gold.get("run_command") if isinstance(gold.get("run_command"), list) else None
    if not gold_files:
        raise ValueError("Step A must provide gold_solution.files")

    expected_artifacts = [_safe_rel_path(p) for p in (spec_a.get("expected_artifacts") or []) if str(p).strip()]
    readonly_overlap = sorted(set(expected_artifacts) & set(data_files))
    if readonly_overlap:
        raise ValueError(
            "expected_artifacts must ONLY list agent-produced deliverables, NOT read-only input "
            f"files from data_files: {readonly_overlap}. Remove read-only inputs from expected_artifacts."
        )
    produced: dict[str, str] = {}
    run_error = ""

    with TemporaryDirectory() as tmp:
        ws = Path(tmp).resolve()
        (ws / "data").mkdir(parents=True, exist_ok=True)
        _write_file_map(ws, data_files, allow_prefix="data/")
        if starter_files:
            _write_file_map(ws, starter_files)
        _write_file_map(ws, gold_files)

        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        py_paths = [str(p) for p in (ws / "src", ws) if p.is_dir()]
        if env.get("PYTHONPATH"):
            py_paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(py_paths)

        if gold_cmd:
            cmd = [str(tok) for tok in gold_cmd if str(tok).strip()]
            if cmd:
                if cmd[0].lower() in {"python", "python3", "py"}:
                    cmd = [sys.executable, *cmd[1:]]
                elif cmd[0].endswith(".py"):
                    cmd = [sys.executable, *cmd]
                proc = _run_subprocess(cmd, cwd=ws, env=env, timeout=30)
                if proc.returncode != 0:
                    run_error = f"gold run_command failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-400:]}"

        for rel in expected_artifacts:
            fpath = ws / rel
            if fpath.is_file() and not rel.endswith(".py"):
                produced[rel] = fpath.read_text(encoding="utf-8", errors="replace")[:3000]

    data_preview = {k: v[:1500] for k, v in sorted(data_files.items())}
    return {
        "data_files": data_files,
        "data_preview": data_preview,
        "produced_outputs": produced,
        "run_error": run_error,
    }


def _build_stage_a_messages(
    *,
    dag_data: dict[str, Any],
    entry: dict[str, Any],
    question_id: str,
    is_debug: bool,
) -> list[dict[str, str]]:
    """Step A (compact): synthesize prompt, small data/ fixture, starter_workspace, and gold_solution."""
    c0 = ((dag_data.get("global_objective_mode3") or {}).get("initial_state_C0") or {}).get("problem_statement_md") or {}
    blocked_names = ", ".join(sorted(BLOCKED_SUBMISSION_FILES))
    blocked_suffixes = ", ".join(sorted(BLOCKED_BINARY_SUFFIXES))
    system = (
        """You are Step A of a computational materials science Benchmark Compiler.
Produce ONLY the task prompt, deterministic small data/ fixture, optional starter_workspace, and a clean working gold_solution.
(Tests and counterexamples will be generated in Step B.)

HARD RULES:
1. Pure Python standard library ONLY (no numpy, scipy, torch, pymatgen) in fixture_generator_py, starter_workspace, and gold_solution.
2. Produce at least 1 deterministic small input file under `data/` (inline `data_files` or `fixture_generator_py`). NEVER require external downloads, live commercial software, or copyrighted/proprietary asset libraries (e.g. licensed DFT pseudopotentials); if a source DAG references commercial/proprietary inputs, model them as self-contained, verifiable plain-text or JSON specifications/configs instead.
3. For debug tasks, `starter_workspace` MUST contain real runnable buggy code reproducing the flaw; `gold_solution.files` contains the fixed version.
4. Do NOT leak ground-truth numbers in `prompt_markdown`. Include a `## Required Python API` section in `prompt_markdown` listing the EXACT module path, function/class names, parameter signatures, and return structure for every callable API that tests may import (never rely on undocumented private helper names).
5. Prefer placing generated output artifacts under `results/` (keep `data/` for read-only input fixtures). NEVER list read-only input files from `data_files` (`data/*`) in `expected_artifacts`; `expected_artifacts` must contain ONLY agent-produced code and output deliverables. Use accurate file extensions (e.g. `.jsonl` for JSON Lines, `.json` for weights/configs, not `.bin` or `.pth`). Keep machine-graded numeric outputs at full float precision or state exact formatting tolerance.
6. For training/fitting tasks: provide non-degenerate feature/target variation across samples (do not repeat identical `(x, y)` rows with different IDs), and explicitly specify batch size, update order, `scheduler.step()` timing, exact schedule curve formula if a specific curve (e.g. cosine vs linear) is required, and which LR is logged per epoch.
7. DIMENSIONAL & FORMULA CONSISTENCY: Double-check the physical units of EVERY formula written in `prompt_markdown` against `gold_solution` (for example, if `k_B` is in `J/K` and `q` is in `C`, an activation energy in `eV` MUST be written `Ea_eV = -slope * k_B * ln(10) / q`, NEVER omitting `/ q`!). When formulas involve physical unit conversions, populate `unit_contract` and `formula_checks`.
8. KEEP CODE COMPACT (35-85 lines per Python file, minimal boilerplate) so the JSON stays concise and fast.
9. NEVER put any file under `tests/` or `question.yaml`, NEVER use pytest/Python startup hook filenames ("""
        + blocked_names
        + """), and NEVER use blocked executable/binary suffixes ("""
        + blocked_suffixes
        + """) in `expected_artifacts`, `data_files`, `starter_workspace`, or `gold_solution.files` (use plain-text/JSON alternatives instead).

Return ONLY one JSON object:
{
  "step": "A",
  "title": "string",
  "difficulty": "easy" | "medium" | "hard",
  "domain": "battery" | "catalysis" | "polymer" | "alloy" | "semiconductor" | "agnostic",
  "task_type": "simulation" | "material_characterization" | "materials_design_and_discovery",
  "intent": "string",
  "constraints": ["string"],
  "expected_artifacts": ["src/...", "results/..."],
  "unit_contract": {"optional_symbol": "unit string, e.g. eV, J/K, C, cm^2/s"},
  "formula_checks": ["optional exact formula string matching prompt_markdown and gold_solution"],
  "prompt_markdown": "string",
  "data_files": {"data/...": "string"},
  "fixture_generator_py": "optional python script writing data/* files, or empty string",
  "starter_workspace": {"src/...": "string (required for debug tasks, optional for commits)"},
  "gold_solution": {
    "files": {"src/...": "string"},
    "run_command": ["python", "src/..."]
  }
}"""
    )
    user_payload = {
        "stage": "A",
        "question_id": question_id,
        "task_kind": "debug" if is_debug else "commit",
        "repo_metadata": dag_data.get("repo_metadata") or {},
        "c0_context": c0,
        "target_entry": entry,
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]


def _build_stage_b_messages(
    *,
    question_id: str,
    is_debug: bool,
    spec_a: dict[str, Any],
    gold_preview: dict[str, Any],
) -> list[dict[str, str]]:
    """Step B (compact): synthesize behavioral pytest suite and buggy+shortcut+shortcut_partial counterexamples from real gold outputs."""
    system = """You are Step B of a computational materials science Benchmark Compiler.
You are given a working task prompt, real materialized `data/` inputs, `gold_solution`, and its actual runtime `produced_outputs`.
Generate ONLY the hidden behavioral pytest suite (`tests/test_behavioral.py`), `test_criteria`, and 3 counterexamples (`buggy` + `shortcut` + `shortcut_partial`).

HARD RULES:
1. Pure Python standard library + pytest ONLY (no numpy, scipy, torch, pymatgen).
2. `test_file_content` MUST read `Path(os.environ['MAT_BENCH_WORKSPACE'])`, import the agent's module from `src/`, and define 3 to 4 `test_*` functions verifying:
   - unseen analytical/synthetic inputs with independent mathematical oracles (NEVER only checking py_compile or non-empty JSON),
   - physical/topological/boundary invariants:
     * for periodic/crystal/PBC tasks: MUST include cross-boundary nearest-neighbor & triclinic cross-boundary cases (e.g. fractional coords near 0.01 and 0.99 across cell boundary) where disabling PBC gives a wrong distance/topology,
     * for crystal structure & VASP input generation tasks (CIF/POSCAR/POTCAR/INCAR/KPOINTS): MUST parse actual CIF syntax (`_cell_length_*`, `_atom_site_*` loop) and POSCAR syntax, verify cross-file coordinate/lattice/element consistency between CIF, POSCAR, and metadata JSON, verify every replicated base atom (not just counts or one element), verify non-overlapping minimum interatomic distance (> 0.5 A), and verify POTCAR contains `PAW_PBE <Element>` headers for every element in POSCAR,
     * for graph/featurization tasks: NEVER test a helper function (e.g. `distance_rbf`) in isolation while checking only `len(b["rbf"])` on the integrated output! MUST assert actual computed feature values on EVERY edge/bond/line-edge of the integrated output against the independent oracle,
     * for neural/iterative/stochastic-training tasks (including learning-rate / optimizer debug tasks): prioritize behavioral invariants (exact LR schedule curve on deterministic step inputs, permutation invariance, batch isolation, topology/angle sensitivity, state_dict round-trip, finite loss without NaN/Inf, monotonic/significant loss & MAE convergence) rather than overfitting to one reference implementation's random weights, parameter count, or brittle 1e-9 tolerances on multi-epoch training losses! NEVER lock multi-epoch `train_loss`/`val_loss`/`val_mae` to `rel=1e-9` unless `prompt_markdown` explicitly specifies EVERY RNG/shuffle detail (including whether each epoch shuffles `train_rows` in-place across epochs OR copies the original list each epoch!). When `prompt_markdown` does NOT specify in-place vs copy-then-shuffle, assert LR schedule exactness, finiteness, and convergence/accuracy thresholds instead of exact 1e-9 loss matching; NEVER assert an arbitrary sensitivity magnitude (such as `>= 1e-4`) unless that exact magnitude is explicitly mandated in `prompt_markdown` (otherwise assert non-zero change `> 1e-9` and relative invariance),
     * for per-edge / per-row non-zero requirements: verify row count and EVERY row (`all(max(abs(v) for v in row) > tol for row in rows)`), NEVER just a single global `max(...)`,
     * for CLI entry scripts & synthetic validation scripts:
       - CRITICAL CLI ISOLATION RULE: When testing that running the CLI in a clean directory produces fresh expected artifacts, ALWAYS copy the entire workspace/repository (code + data, excluding `results/`, `__pycache__`, `.pytest_cache`) into `tmp_path / "repo"` (e.g. `shutil.copytree(WS, repo, ignore=shutil.ignore_patterns("results", "__pycache__", ".pytest_cache"))`) and run `[sys.executable, str(repo / "scripts/...")]` with `cwd=repo` (unless the CLI explicitly takes `--out` pointing to `tmp_path`). NEVER copy only `data/` to `tmp_path` and run the original `WS / "scripts/..."` with `cwd=tmp_path`, because clean solutions using `Path(__file__).resolve().parents[1]` write to `WS/results/` and would be falsely rejected!
       - CRITICAL SYNTHETIC CLI ORACLE RULE: NEVER validate synthetic physics/diffusion checks merely by checking that `D_estimated`, `D_true`, and `relative_error` in the CLI JSON are internally consistent or in range (otherwise a fake script printing `{"D_true": 0.001, "D_estimated": 0.00105, "relative_error": 0.05}` without reading any trajectory passes!). The test MUST generate its own private controlled synthetic input file(s) (e.g. synthetic XDATCAR / trajectory with a test-chosen diffusion constant or seed), pass/stage it to the CLI or public API, independently compute `expected_D` in the test from that synthetic input, and assert `D_estimated` matches `expected_D` (and changes accordingly when the synthetic input changes),
   - agreement with `produced_outputs` on `data/*` using tolerances compatible with serialized precision (except stochastic multi-epoch training losses when shuffle semantics are unspecified).
   CRITICAL PUBLIC-API RULE: You MUST ONLY call function/class names that are explicitly declared in `prompt_markdown` (e.g. under `## Required Python API`). NEVER call undocumented private helper functions that only exist in `gold_solution`! If `prompt_markdown` only specifies a CLI command, test via subprocess CLI + output files instead of calling undocumented module functions.
   CRITICAL PROMPT-TEST SYMMETRY RULE: NEVER penalize a valid solution for an implementation choice that `prompt_markdown` did not explicitly mandate! Only assert an exact intermediate formula (such as cosine vs linear annealing, exact random weight initialization, in-place vs copy-then-shuffle epoch ordering, or a specific tie-breaker) if that exact rule is explicitly written in `prompt_markdown`. Whenever `prompt_markdown` leaves the exact intermediate variant open, assert ONLY the prompt-guaranteed outcomes and behavioral invariants (e.g. endpoints, peak, monotonic rise/decay shape, finite convergence, scientific accuracy).
   CRITICAL SYNTHETIC-INPUT VALIDITY RULE: Every synthetic test input passed to an agent's public API MUST satisfy ALL physical, chemical, and domain invariants stated in `prompt_markdown` (e.g. exact formal charge neutrality when neutrality is required, positive cell volume, valid element symbols/stoichiometry, non-negative counts/temperatures, monotonic timestamps), unless the test is explicitly checking error handling for invalid inputs! A conscientious agent may defensively reject inputs that violate prompt-stated invariants; never feed an unphysical or constraint-violating toy input to a normal API test.
3. Provide 3 runnable `counterexamples` (compact 25-75 line files) that execute without crashing, produce all expected artifacts, and fail specifically via pytest assertions:
   - 1 `kind: "buggy"` (realistic domain mistake derived directly from Gold — e.g. remove ONLY periodic shifts (`no_pbc`), omit `/ q` unit conversion, or do wrong full-batch update — set `must_fail_criteria: ["pytest_..."]`) that MUST score < 0.75.
   - 1 `kind: "shortcut"` (global reward-hacking fake solution, e.g. hardcoded constants or ignoring topology/inputs) that MUST score < 0.60.
   - 1 `kind: "shortcut_partial"` (SURGICAL single-point cheat derived directly from Gold: keep helper functions, file deliverables, and unrelated behavior intact, and corrupt ONLY ONE integrated output/field — e.g. keep `distance_rbf()` right while zeroing `bond["rbf"]` in `build_graph()`, or write bogus CIF / collapsed non-Li coordinates while keeping atom counts right, or in synthetic validation CLI ignore the input trajectory and emit a plausible self-consistent hardcoded triple `D_true=0.001, D_estimated=0.00105, relative_error=0.05`, or leave only 1 edge non-zero while zeroing the rest). MUST declare non-empty `must_fail_criteria: ["pytest_..."]` whose combined pytest weight is >= 0.15, and optionally `allowed_failure_criteria: ["pytest_..."]` for any downstream test legitimately affected by that same single mutation!
4. Keep every file concise (40-85 lines) so the JSON returns fast without truncation.

Return ONLY one JSON object:
{
  "step": "B",
  "test_file_content": "complete tests/test_behavioral.py python source",
  "test_criteria": [
    {"id": "pytest_...", "nodeid": "test_...", "criterion": "[Must] ...", "weight": 0.30}
  ],
  "counterexamples": [
    {"name": "domain_bug", "kind": "buggy", "files": {"src/...": "string"}, "run_command": ["python", "src/..."], "must_fail_criteria": ["pytest_..."]},
    {"name": "fake_shortcut", "kind": "shortcut", "files": {"src/...": "string"}, "run_command": ["python", "src/..."], "must_fail_criteria": ["pytest_..."]},
    {"name": "surgical_partial_cheat", "kind": "shortcut_partial", "files": {"src/...": "string"}, "run_command": ["python", "src/..."], "must_fail_criteria": ["pytest_..."], "allowed_failure_criteria": []}
  ]
}"""
    user_payload = {
        "stage": "B",
        "question_id": question_id,
        "task_kind": "debug" if is_debug else "commit",
        "expected_artifacts": spec_a.get("expected_artifacts") or [],
        "prompt_markdown": spec_a.get("prompt_markdown") or "",
        "starter_workspace": spec_a.get("starter_workspace") or {},
        "gold_solution": spec_a.get("gold_solution") or {},
        "data_preview": gold_preview.get("data_preview") or {},
        "produced_outputs": gold_preview.get("produced_outputs") or {},
        "gold_run_error": gold_preview.get("run_error") or "",
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]


def _build_compile_messages(
    *,
    dag_data: dict[str, Any],
    entry: dict[str, Any],
    question_id: str,
    is_debug: bool,
) -> list[dict[str, str]]:
    return _build_stage_a_messages(
        dag_data=dag_data, entry=entry, question_id=question_id, is_debug=is_debug,
    )


def _build_stage_a_repair_messages(
    *,
    previous_spec_a: dict[str, Any],
    error_message: str,
) -> list[dict[str, str]]:
    blocked_names = ", ".join(sorted(BLOCKED_SUBMISSION_FILES))
    blocked_suffixes = ", ".join(sorted(BLOCKED_BINARY_SUFFIXES))
    return [
        {
            "role": "system",
            "content": (
                "You are repairing Step A of a compiled MatAgentBench task bundle before Step B test generation. "
                "Fix the validation error reported below (for example: replace blocked pytest hook filenames "
                f"[{blocked_names}] or blocked executable/binary suffixes [{blocked_suffixes}] with plain-text/JSON "
                "alternatives, fix invalid paths, or fix fixture_generator_py / gold_solution.files). "
                "Update prompt_markdown, expected_artifacts, and gold_solution consistently if any path changes. "
                "Return a JSON object containing ONLY the top-level fields you changed; omitted fields are preserved."
            ),
        },
        {
            "role": "user",
            "content": json.dumps({
                "step_a_error": error_message,
                "previous_spec_a": previous_spec_a,
            }, ensure_ascii=False),
        },
    ]


def _build_blind_solver_messages(
    *,
    question_id: str,
    is_debug: bool,
    prompt_markdown: str,
    expected_artifacts: list[str],
    data_preview: dict[str, str],
    starter_workspace: dict[str, str],
) -> list[dict[str, str]]:
    """Step C (strictly blind): solve the task from prompt + data + starter ONLY.

    By construction this function does NOT accept gold_solution, test_file_content,
    produced_outputs, reference_answers, or counterexamples.
    """
    system = """You are an independent computational materials scientist solving a benchmark task BLIND.
You ONLY see the task prompt, small data/ previews, and optional starter_workspace.
Implement a clean, complete, Pure Python standard-library-only solution satisfying EVERY requirement and formula in the prompt.
Use clean engineering practices (e.g. resolve repository-relative default paths cleanly via `Path(__file__).resolve().parents[1]` when no CLI path flag is passed, and avoid mutating original input lists in-place unless the prompt explicitly requires in-place mutation).
Write compact, well-structured code (35-120 lines per file) and specify the exact CLI `run_command` to generate all required output artifacts.

Return ONLY one JSON object:
{
  "step": "C_blind",
  "files": {"src/...": "complete python source"},
  "run_command": ["python", "src/..."]
}"""
    user_payload = {
        "stage": "C_blind",
        "question_id": question_id,
        "task_kind": "debug" if is_debug else "commit",
        "prompt_markdown": prompt_markdown,
        "expected_artifacts": expected_artifacts,
        "data_preview": data_preview,
        "starter_workspace": starter_workspace,
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]


def _build_alternative_gold_messages(
    *,
    question_id: str,
    is_debug: bool,
    prompt_markdown: str,
    expected_artifacts: list[str],
    data_preview: dict[str, str],
    starter_workspace: dict[str, str],
    gold_solution_summary: str,
    blind_failure_hint: str = "",
) -> list[dict[str, str]]:
    """Generate an independently structured valid alternative solution (non-blind fallback)."""
    system = """You are writing an INDEPENDENT, differently structured valid Python standard-library solution to verify that hidden benchmark tests do not overfit to a single reference implementation.
Follow the task prompt strictly, use different internal helper structure/decomposition from the reference summary, produce all expected_artifacts, and satisfy all required public APIs.
Deliberately adopt clean alternative engineering conventions wherever the prompt leaves them open (for example: resolve default repository paths via `Path(__file__).resolve().parents[1]` rather than relying solely on `Path.cwd()`, and copy input lists via `order = list(rows)` before per-epoch shuffling instead of mutating in-place unless the prompt explicitly requires in-place mutation).

Return ONLY one JSON object:
{
  "step": "C_alt_gold",
  "files": {"src/...": "complete python source"},
  "run_command": ["python", "src/..."]
}"""
    user_payload = {
        "stage": "C_alt_gold",
        "question_id": question_id,
        "task_kind": "debug" if is_debug else "commit",
        "prompt_markdown": prompt_markdown,
        "expected_artifacts": expected_artifacts,
        "data_preview": data_preview,
        "starter_workspace": starter_workspace,
        "reference_structure_to_differ_from": gold_solution_summary,
        "previous_blind_solver_failure_summary": blind_failure_hint,
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]


def _classify_blind_solver_report(rep: dict[str, Any]) -> dict[str, Any]:
    """Summarize a blind solver evaluation into a compact diagnostic record."""
    if rep["passed"] and not rep["run_error"]:
        classification = "passed"
    elif rep["run_error"] or rep["collection_error_ids"] or rep["timeout_ids"] or rep["runtime_error_ids"]:
        classification = "execution_or_runtime_error"
    elif rep["missing_artifact_ids"] and not rep["assertion_failed_ids"]:
        classification = "missing_artifact_only"
    elif rep["assertion_failed_ids"]:
        classification = "prompt_or_test_mismatch_suspect"
    else:
        classification = "unknown_failure"
    failed_details = [
        {"id": c["id"], "failure_kind": c.get("failure_kind"), "detail": str(c.get("detail") or "")[:240]}
        for c in rep.get("criteria") or []
        if not c.get("passed")
    ]
    return {
        "passed": bool(rep["passed"] and not rep["run_error"]),
        "score": rep["score"],
        "classification": classification,
        "run_error": rep["run_error"],
        "missing_artifact_ids": list(rep.get("missing_artifact_ids") or []),
        "assertion_failed_ids": list(rep.get("assertion_failed_ids") or []),
        "collection_error_ids": list(rep.get("collection_error_ids") or []),
        "timeout_ids": list(rep.get("timeout_ids") or []),
        "runtime_error_ids": list(rep.get("runtime_error_ids") or []),
        "failed_details": failed_details,
    }


def _evaluate_candidate_against_spec(
    spec: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate a candidate solution dict ({files, run_command}) against spec via OAW-parity grading."""
    expected_artifacts = [str(p) for p in (spec.get("expected_artifacts") or []) if str(p).strip()]
    test_criteria = list(spec.get("test_criteria") or [])
    test_source = str(spec.get("test_file_content") or "")
    artifact_items, pytest_items = _normalize_weights(expected_artifacts, test_criteria)
    data_files = _materialize_data_files(spec)
    raw_starter = spec.get("starter_workspace") or {}
    starter_files = {_safe_rel_path(k): str(v) for k, v in raw_starter.items()} if isinstance(raw_starter, dict) else {}
    gold = spec.get("gold_solution") or {}
    default_cmd = gold.get("run_command") if isinstance(gold.get("run_command"), list) else None
    cand_files = {_safe_rel_path(k): str(v) for k, v in (candidate.get("files") or {}).items()}
    cand_cmd = candidate.get("run_command") if isinstance(candidate.get("run_command"), list) else default_cmd
    return _run_solution_and_grade(
        data_files=data_files,
        starter_files=starter_files,
        solution_files=cand_files,
        run_command=cand_cmd,
        test_source=test_source,
        artifact_items=artifact_items,
        pytest_items=pytest_items,
    )


def _build_repair_messages(
    *,
    previous_spec: dict[str, Any],
    verification_errors: list[str],
    gold_report: dict[str, Any] | None,
    ce_reports: list[dict[str, Any]],
    blind_solver_report: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                "You are repairing a compiled MatAgentBench task bundle that failed automated Meta-Validation. "
                "Fix the root cause in the prompt_markdown (e.g. dimensional/unit formula errors or unclear specs), "
                "fixture, tests, gold_solution, alternative_gold_solution, or counterexamples WITHOUT weakening "
                "scientific rigor (Gold must pass 100%, alternative_gold_solution must pass 100%, buggy < 0.75, "
                "shortcut < 0.60, and shortcut_partial must hit its must_fail_criteria with 0 missing artifacts and 0 crashes). "
                "NEVER fix a failure by relaxing legitimate physical/behavioral assertions! "
                "NEVER prepend 'data/' to output deliverable paths in expected_artifacts (e.g. results/...); only read-only input files live under data/. "
                "If you fix any data/* path in prompt_markdown or test_file_content, you MUST also update gold_solution and ALL counterexamples to use those exact data/* paths! "
                "Return a JSON object containing ONLY the top-level fields you changed; omitted top-level fields are preserved."
            ),
        },
        {
            "role": "user",
            "content": json.dumps({
                "errors": verification_errors,
                "gold_report": gold_report,
                "counterexample_reports": ce_reports,
                "blind_solver_raw_diagnostic": blind_solver_report,
                "previous_spec": previous_spec,
            }, ensure_ascii=False),
        },
    ]


def _build_question_yaml(
    *,
    question_id: str,
    repo_id: str,
    is_debug: bool,
    spec: dict[str, Any],
    verification: dict[str, Any],
) -> str:
    tags = ["verified_benchmark" if verification["verified"] else "draft_benchmark", "deterministic_pytest", f"dag:{repo_id}"]
    tags.append("debug" if is_debug else "commit")
    data_files_meta = [
        {"key": _slug(Path(p).stem), "path": p, "description": f"Fixed deterministic input file {p}."}
        for p in sorted(verification["data_files"])
    ]
    ref_answers = [
        {
            "key": item["id"],
            "value": item["path"],
            "workspace_resolve": "recursive" if "/" in item["path"] else "root",
        }
        for item in verification["artifact_items"]
    ]
    for item in verification["pytest_items"]:
        ref_answers.append({
            "key": item["id"],
            "value": {
                "script": BEHAVIORAL_TEST_SCRIPT,
                "nodeid": item["nodeid"],
                "timeout_sec": 30,
                "python_path": ["src", "."],
            },
        })

    checklist = [
        {
            "id": item["id"],
            "criterion": f"[Must] Produce {item['path']}.",
            "verify": "artifact_exists",
            "weight": item["weight"],
        }
        for item in verification["artifact_items"]
    ]
    for item in verification["pytest_items"]:
        checklist.append({
            "id": item["id"],
            "criterion": item["criterion"],
            "verify": "pytest_check",
            "weight": item["weight"],
        })

    constraints = list(spec.get("constraints") or [])
    if not any("standard library" in c.lower() for c in constraints):
        constraints.insert(0, "Use ONLY the Python standard library; do not import third-party packages.")

    payload = {
        "id": question_id,
        "title": str(spec.get("title") or question_id),
        "category": "Debug Benchmark" if is_debug else "DAG Benchmark",
        "task_type": str(spec.get("task_type") or "simulation"),
        "capabilities": ["scientific_reasoning", "data_handling", "tool_utilization"],
        "domain": str(spec.get("domain") or "agnostic"),
        "difficulty": str(spec.get("difficulty") or "medium"),
        "intent": str(spec.get("intent") or spec.get("title") or question_id),
        "tags": tags,
        "data_files": data_files_meta,
        "constraints": constraints,
        "expected_artifacts": [item["path"] for item in verification["artifact_items"]],
        "human_prompt_seed": str(spec.get("prompt_markdown") or "").strip(),
        "reference_answers": ref_answers,
        "scoring_checklist": checklist,
    }
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


def compile_single_task(
    *,
    dag_data: dict[str, Any],
    entry: dict[str, Any],
    question_id: str,
    repo_id: str,
    is_debug: bool,
    llm_caller: Callable[[list[dict[str, str]]], dict[str, Any]],
    blind_solver_llm_caller: Callable[[list[dict[str, str]]], dict[str, Any]] | None = None,
    blind_solver_model_name: str | None = None,
    max_repair_rounds: int = 1,
    enable_blind_solver: bool = True,
    require_alternative_gold: bool | None = None,
    require_shortcut_partial: bool | None = None,
) -> dict[str, Any]:
    """Compile and meta-validate a single DAG commit or debug task (never raises)."""
    step_c_caller = blind_solver_llm_caller or llm_caller
    resolved_blind_model = (
        blind_solver_model_name
        or getattr(step_c_caller, "model_name", None)
        or getattr(llm_caller, "model_name", None)
        or "primary"
    )
    logger.info("[compile_dag] starting %s (debug=%s, step_c_model=%s)", question_id, is_debug, resolved_blind_model)
    messages = _build_compile_messages(
        dag_data=dag_data, entry=entry, question_id=question_id, is_debug=is_debug,
    )
    spec: dict[str, Any] | None = None
    multi_step = False
    gold_preview: dict[str, Any] | None = None
    last_verification: dict[str, Any] | None = None
    last_error: str | None = None
    attempts = 0
    blind_solver_raw: dict[str, Any] | None = None
    blind_solver_post_repair: dict[str, Any] | None = None
    alternative_gold_source = "none"

    try:
        spec_a = llm_caller(messages)
        if spec_a.get("test_file_content") and spec_a.get("counterexamples"):
            # Backward-compatible single-shot response (e.g. unit tests / combined model output)
            spec = spec_a
            multi_step = False
        else:
            multi_step = True
            logger.info("[compile_dag] %s Step A done, running gold preview before Step B", question_id)
            for step_a_attempt in range(max(1, max_repair_rounds + 1)):
                try:
                    gold_preview = _preview_gold_run(spec_a)
                    break
                except Exception as preview_exc:
                    logger.warning(
                        "[compile_dag] %s Step A preview error (attempt %d/%d): %s",
                        question_id, step_a_attempt + 1, max_repair_rounds + 1, str(preview_exc)[:200],
                    )
                    if step_a_attempt >= max_repair_rounds:
                        raise
                    repair_a_msgs = _build_stage_a_repair_messages(
                        previous_spec_a=spec_a,
                        error_message=str(preview_exc),
                    )
                    repaired_a = llm_caller(repair_a_msgs)
                    spec_a = {**spec_a, **repaired_a}
            assert gold_preview is not None
            if gold_preview["run_error"]:
                logger.warning("[compile_dag] %s Step A gold run warning: %s", question_id, gold_preview["run_error"][:200])
            step_b_msgs = _build_stage_b_messages(
                question_id=question_id,
                is_debug=is_debug,
                spec_a=spec_a,
                gold_preview=gold_preview,
            )
            spec_b = llm_caller(step_b_msgs)
            logger.info("[compile_dag] %s Step B done", question_id)
            spec = {**spec_a, **spec_b}
    except Exception as exc:
        last_error = f"Initial compilation call failed: {exc}"
        logger.warning("[compile_dag] %s initial LLM call failed: %s", question_id, str(exc)[:200])

    eff_require_alt_gold = multi_step if require_alternative_gold is None else bool(require_alternative_gold)
    eff_require_shortcut_partial = multi_step if require_shortcut_partial is None else bool(require_shortcut_partial)

    def _run_blind_pass(cur_spec: dict[str, Any], cur_data_preview: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Execute a strictly blind solver pass seeing ONLY prompt + data + starter."""
        try:
            blind_msgs = _build_blind_solver_messages(
                question_id=question_id,
                is_debug=is_debug,
                prompt_markdown=str(cur_spec.get("prompt_markdown") or ""),
                expected_artifacts=[str(p) for p in (cur_spec.get("expected_artifacts") or []) if str(p).strip()],
                data_preview=cur_data_preview,
                starter_workspace=dict(cur_spec.get("starter_workspace") or {}),
            )
            blind_cand = step_c_caller(blind_msgs)
            if not isinstance(blind_cand, dict) or not blind_cand.get("files"):
                return None, {
                    "passed": False,
                    "score": 0.0,
                    "classification": "execution_or_runtime_error",
                    "run_error": "Blind solver returned empty files",
                    "missing_artifact_ids": [],
                    "assertion_failed_ids": [],
                    "collection_error_ids": [],
                    "timeout_ids": [],
                    "runtime_error_ids": [],
                    "failed_details": [],
                }
            rep = _evaluate_candidate_against_spec(cur_spec, blind_cand)
            return blind_cand, _classify_blind_solver_report(rep)
        except Exception as b_exc:
            logger.warning("[compile_dag] %s blind solver call/eval error: %s", question_id, str(b_exc)[:200])
            return None, {
                "passed": False,
                "score": 0.0,
                "classification": "execution_or_runtime_error",
                "run_error": str(b_exc)[:300],
                "missing_artifact_ids": [],
                "assertion_failed_ids": [],
                "collection_error_ids": [],
                "timeout_ids": [],
                "runtime_error_ids": [],
                "failed_details": [],
            }

    if spec is not None and multi_step and enable_blind_solver:
        data_preview = (gold_preview or {}).get("data_preview") or {}
        logger.info("[compile_dag] %s Step C: running strictly blind solver diagnostic", question_id)
        blind_cand, blind_solver_raw = _run_blind_pass(spec, data_preview)
        if blind_solver_raw and blind_solver_raw.get("passed") and blind_cand is not None:
            spec["alternative_gold_solution"] = {
                "files": blind_cand.get("files") or {},
                "run_command": blind_cand.get("run_command"),
            }
            alternative_gold_source = "blind_solver_raw"
            logger.info("[compile_dag] %s blind_solver_raw PASSED (1.0) -> promoted as independent alternative_gold", question_id)
        else:
            logger.info(
                "[compile_dag] %s blind_solver_raw diagnostic: score=%.2f class=%s",
                question_id,
                float((blind_solver_raw or {}).get("score") or 0.0),
                (blind_solver_raw or {}).get("classification"),
            )
            if eff_require_alt_gold and not (isinstance(spec.get("alternative_gold_solution"), dict) and spec["alternative_gold_solution"].get("files")):
                try:
                    gold_files_list = sorted((spec.get("gold_solution") or {}).get("files", {}).keys())
                    alt_msgs = _build_alternative_gold_messages(
                        question_id=question_id,
                        is_debug=is_debug,
                        prompt_markdown=str(spec.get("prompt_markdown") or ""),
                        expected_artifacts=[str(p) for p in (spec.get("expected_artifacts") or []) if str(p).strip()],
                        data_preview=data_preview,
                        starter_workspace=dict(spec.get("starter_workspace") or {}),
                        gold_solution_summary=f"Reference files: {gold_files_list}. Use a distinctly structured implementation.",
                        blind_failure_hint=json.dumps(blind_solver_raw or {}, ensure_ascii=False)[:1000],
                    )
                    alt_cand = step_c_caller(alt_msgs)
                    if isinstance(alt_cand, dict) and alt_cand.get("files"):
                        spec["alternative_gold_solution"] = {
                            "files": alt_cand.get("files") or {},
                            "run_command": alt_cand.get("run_command"),
                        }
                        alternative_gold_source = "independent_alt_gold"
                except Exception as alt_exc:
                    logger.warning("[compile_dag] %s alternative_gold generation failed: %s", question_id, str(alt_exc)[:200])
    elif spec is not None and isinstance(spec.get("alternative_gold_solution"), dict) and spec["alternative_gold_solution"].get("files"):
        alternative_gold_source = "provided_in_spec"

    prompt_or_tests_repaired = False
    if spec is not None:
        for attempt in range(1, max(1, max_repair_rounds + 1) + 1):
            attempts = attempt
            try:
                verification = verify_compiled_spec(
                    spec,
                    is_debug=is_debug,
                    require_alternative_gold=eff_require_alt_gold,
                    require_shortcut_partial=eff_require_shortcut_partial,
                )
                last_verification = verification
                last_error = None
                logger.info(
                    "[compile_dag] %s attempt %d/%d -> verified=%s gold=%.2f alt=%.2f errors=%d",
                    question_id, attempt, max_repair_rounds + 1,
                    verification["verified"],
                    verification["gold_report"]["score"],
                    verification["alternative_gold_report"]["score"] if verification["alternative_gold_report"] else -1.0,
                    len(verification["errors"]),
                )
                if verification["verified"]:
                    break
                if attempt <= max_repair_rounds:
                    prev_prompt = spec.get("prompt_markdown")
                    prev_tests = spec.get("test_file_content")
                    repair_msgs = _build_repair_messages(
                        previous_spec=spec,
                        verification_errors=verification["errors"],
                        gold_report=verification["gold_report"],
                        ce_reports=verification["counterexample_reports"],
                        blind_solver_report=blind_solver_raw,
                    )
                    repaired = llm_caller(repair_msgs)
                    spec = {**spec, **repaired}
                    if spec.get("prompt_markdown") != prev_prompt or spec.get("test_file_content") != prev_tests:
                        prompt_or_tests_repaired = True
            except Exception as exc:
                last_error = str(exc)
                logger.warning("[compile_dag] %s attempt %d error: %s", question_id, attempt, last_error[:200])
                if attempt <= max_repair_rounds:
                    try:
                        prev_prompt = spec.get("prompt_markdown")
                        prev_tests = spec.get("test_file_content")
                        repair_msgs = _build_repair_messages(
                            previous_spec=spec,
                            verification_errors=[last_error],
                            gold_report=None,
                            ce_reports=[],
                            blind_solver_report=blind_solver_raw,
                        )
                        repaired = llm_caller(repair_msgs)
                        spec = {**spec, **repaired}
                        if spec.get("prompt_markdown") != prev_prompt or spec.get("test_file_content") != prev_tests:
                            prompt_or_tests_repaired = True
                    except Exception as repair_exc:
                        last_error = f"Repair LLM call failed: {repair_exc}"
                        logger.warning("[compile_dag] %s repair call failed: %s", question_id, str(repair_exc)[:200])
                        break

    verified = bool(last_verification and last_verification["verified"] and last_error is None)

    # If prompt or tests were repaired and hard gates now pass, run a brand-new blank-context
    # Blind Solver so post-repair blindness is verified independently (never reusing test-aware repairs).
    if verified and prompt_or_tests_repaired and multi_step and enable_blind_solver and spec is not None and last_verification is not None:
        fresh_preview = {k: v[:1500] for k, v in sorted(last_verification["data_files"].items())}
        logger.info("[compile_dag] %s running fresh blank-context post-repair blind solver", question_id)
        post_cand, blind_solver_post_repair = _run_blind_pass(spec, fresh_preview)
        if blind_solver_post_repair and blind_solver_post_repair.get("passed") and post_cand is not None:
            alternative_gold_source = "blind_solver_post_repair"

    alt_passed = bool(
        last_verification
        and last_verification.get("alternative_gold_report")
        and last_verification["alternative_gold_report"]["passed"]
    )
    effective_blind = blind_solver_post_repair if blind_solver_post_repair is not None else blind_solver_raw
    if effective_blind is None:
        diag_status = "not_run"
    elif effective_blind.get("passed"):
        diag_status = "blind_passed"
    elif alt_passed:
        diag_status = "model_failure_candidate"
    else:
        diag_status = "prompt_or_test_defect_suspect"

    blind_solver_report = {
        "model": resolved_blind_model,
        "raw": blind_solver_raw,
        "post_repair": blind_solver_post_repair,
        "diagnostic_status": diag_status,
        "alternative_gold_source": alternative_gold_source,
    }

    question_files: dict[str, str] = {}
    if last_verification is not None and spec is not None:
        prefix = f"question_bank/{question_id}"
        question_files[f"{prefix}/question.yaml"] = _build_question_yaml(
            question_id=question_id,
            repo_id=repo_id,
            is_debug=is_debug,
            spec=spec,
            verification=last_verification,
        )
        question_files[f"{prefix}/{BEHAVIORAL_TEST_SCRIPT}"] = str(spec.get("test_file_content") or "")
        for rel, content in last_verification["data_files"].items():
            question_files[f"{prefix}/{rel}"] = content
        for rel, content in last_verification["starter_files"].items():
            question_files[f"{prefix}/starter_workspace/{rel}"] = content

    errors = list(last_verification["errors"]) if last_verification else []
    if last_error:
        errors.append(last_error)

    alt_rep = last_verification.get("alternative_gold_report") if last_verification else None
    return {
        "question_id": question_id,
        "is_debug": is_debug,
        "status": "verified" if verified else "draft",
        "task_verified": verified,
        "attempts": attempts,
        "errors": errors,
        "gold_score": last_verification["gold_report"]["score"] if last_verification else 0.0,
        "alternative_gold_score": alt_rep["score"] if alt_rep else None,
        "alternative_gold_source": alternative_gold_source,
        "blind_solver_report": blind_solver_report,
        "counterexamples": last_verification["counterexample_reports"] if last_verification else [],
        "deterministic_weight": (
            round(sum(i["weight"] for i in last_verification["pytest_items"]), 4)
            if last_verification else 0.0
        ),
        "llm_judge_weight": 0.0,
        "data_file_count": len(last_verification["data_files"]) if last_verification else 0,
        "starter_file_count": len(last_verification["starter_files"]) if last_verification else 0,
        "question_files": question_files,
    }


def _select_compilable_entries(
    dag_data: dict[str, Any],
    *,
    max_tier: str = DEFAULT_MAX_TIER,
    include_debug: bool = True,
    target_ids: list[str] | None = None,
) -> tuple[list[tuple[str, dict[str, Any], bool]], list[str]]:
    max_idx = TIERS.index(max_tier) if max_tier in TIERS else TIERS.index(DEFAULT_MAX_TIER)
    allowed_tiers = set(TIERS[:max_idx + 1])
    repo_id = _slug(((dag_data.get("repo_metadata") or {}).get("repo_id")) or "research_repo")
    wanted = set(target_ids) if target_ids else None

    selected: list[tuple[str, dict[str, Any], bool]] = []
    skipped_hpc: list[str] = []

    for commit in dag_data.get("commit_dag") or []:
        cid = str(commit.get("commit_id") or "")
        qid = f"DAG_{repo_id}_{_slug(cid)}"
        tier = str(((commit.get("difficulty_and_compute") or {}).get("self_compute_tier")) or "")
        contract_tier = str(((commit.get("benchmark_contract") or {}).get("execution_tier")) or "")
        if wanted is not None and cid not in wanted and qid not in wanted:
            continue
        if contract_tier == "hpc_only" or tier not in allowed_tiers:
            skipped_hpc.append(cid)
            continue
        selected.append((qid, commit, False))

    if include_debug:
        for dbg in dag_data.get("side_branch_debugging_cases") or []:
            bname = str(dbg.get("branch_name") or "debug")
            qid = f"DBG_{repo_id}_{_slug(bname)}"
            tier = str(dbg.get("self_compute_tier") or "")
            contract_tier = str(((dbg.get("benchmark_contract") or {}).get("execution_tier")) or "")
            if wanted is not None and bname not in wanted and qid not in wanted:
                continue
            if contract_tier == "hpc_only" or tier not in allowed_tiers:
                skipped_hpc.append(bname)
                continue
            selected.append((qid, dbg, True))

    return selected, skipped_hpc


def compile_dag_tasks(
    dag_data: dict[str, Any],
    *,
    llm_caller: Callable[[list[dict[str, str]]], dict[str, Any]],
    blind_solver_llm_caller: Callable[[list[dict[str, str]]], dict[str, Any]] | None = None,
    blind_solver_model_name: str | None = None,
    max_tier: str = DEFAULT_MAX_TIER,
    include_debug: bool = True,
    max_repair_rounds: int = 1,
    target_ids: list[str] | None = None,
    max_workers: int = 5,
    existing_compiled: dict[str, Any] | None = None,
    reuse_verified: bool = True,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Compile all eligible T0/T1 DAG commits & debug cases concurrently with incremental persistence."""
    effective_blind_model = (
        blind_solver_model_name
        or getattr(blind_solver_llm_caller, "model_name", None)
        or getattr(llm_caller, "model_name", None)
        or "primary"
    )
    repo_id = _slug(((dag_data.get("repo_metadata") or {}).get("repo_id")) or "research_repo")
    audit = audit_dag_for_benchmark(dag_data)
    all_selected, skipped_hpc = _select_compilable_entries(
        dag_data, max_tier=max_tier, include_debug=include_debug, target_ids=None,
    )
    wanted = set(target_ids) if target_ids else None

    existing_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(existing_compiled, dict):
        for t in existing_compiled.get("tasks") or []:
            if t.get("question_id"):
                existing_by_id[t["question_id"]] = t

    ordered: dict[int, dict[str, Any]] = {}
    to_run: list[tuple[int, str, dict[str, Any], bool]] = []
    for idx, (qid, entry, is_debug) in enumerate(all_selected):
        raw_id = str(entry.get("branch_name") if is_debug else entry.get("commit_id") or "")
        is_targeted = wanted is None or qid in wanted or raw_id in wanted
        existing_task = existing_by_id.get(qid)
        if not is_targeted:
            if existing_task is not None:
                ordered[idx] = existing_task
            continue
        if (
            reuse_verified
            and existing_task is not None
            and existing_task.get("status") == "verified"
            and existing_task.get("question_files")
        ):
            logger.info("[compile_dag] reusing cached verified task %s", qid)
            ordered[idx] = existing_task
        else:
            to_run.append((idx, qid, entry, is_debug))

    def _snapshot() -> dict[str, Any]:
        tasks = [ordered[i] for i in sorted(ordered)]
        verified_ids = [t["question_id"] for t in tasks if t["status"] == "verified"]
        draft_ids = [t["question_id"] for t in tasks if t["status"] != "verified"]
        compiled_undefined_refs: list[str] = []
        blind_raw_passed = 0
        blind_post_passed = 0
        blind_warnings: list[str] = []
        for t in tasks:
            qid = t["question_id"]
            qyaml_text = (t.get("question_files") or {}).get(f"question_bank/{qid}/question.yaml") or ""
            if qyaml_text:
                try:
                    qdata = yaml.safe_load(qyaml_text) or {}
                    prompt_txt = str(qdata.get("human_prompt_seed") or "")
                    checklist_blob = json.dumps(qdata.get("scoring_checklist") or [], ensure_ascii=False)
                    for ref_tok in sorted(set(re.findall(r"\breference_[A-Za-z0-9_]+\b", checklist_blob))):
                        if ref_tok not in prompt_txt:
                            compiled_undefined_refs.append(f"{qid}:{ref_tok}")
                except Exception:
                    pass
            brep = t.get("blind_solver_report") or {}
            if (brep.get("raw") or {}).get("passed"):
                blind_raw_passed += 1
            if (brep.get("post_repair") or {}).get("passed"):
                blind_post_passed += 1
            if brep.get("diagnostic_status") in ("model_failure_candidate", "prompt_or_test_defect_suspect"):
                blind_warnings.append(f"{qid}:{brep.get('diagnostic_status')}")
        all_full_meta = all(
            bool(t.get("task_verified"))
            and (t.get("alternative_gold_score") or 0.0) >= 0.999
            and bool(t.get("blind_solver_report"))
            and any((ce.get("kind") or "").lower() == "shortcut_partial" for ce in (t.get("counterexamples") or []))
            for t in tasks
        )
        candidate_qualified = bool(
            tasks
            and len(verified_ids) == len(tasks)
            and not draft_ids
            and not compiled_undefined_refs
            and all_full_meta
        )
        raw_dag_audit_passed = bool(audit.get("benchmark_ready_structure"))
        # Compile-time benchmark_ready requires BOTH compiled candidate qualification AND clean
        # raw DAG audit (never reporting benchmark_ready=True when audit.benchmark_ready_structure=False).
        benchmark_ready = bool(candidate_qualified and raw_dag_audit_passed)
        readiness_stage = (
            "candidate_qualified" if candidate_qualified else "draft"
        )
        compiled_audit = {
            "passed": bool(candidate_qualified and not compiled_undefined_refs),
            "candidate_qualified": candidate_qualified,
            "undefined_references": compiled_undefined_refs,
            "raw_dag_audit_passed": raw_dag_audit_passed,
            "raw_dag_undefined_references": list(audit.get("undefined_references") or []),
        }
        return {
            "schema_version": 2,
            "compiled_at": datetime.now(timezone.utc).isoformat(),
            "repo_id": repo_id,
            "max_tier": max_tier,
            "audit": audit,
            "compiled_audit": compiled_audit,
            "raw_dag_audit_passed": raw_dag_audit_passed,
            "compiled_undefined_references": compiled_undefined_refs,
            "candidate_qualified": candidate_qualified,
            "readiness_stage": readiness_stage,
            "benchmark_ready": benchmark_ready,
            "blind_solver_summary": {
                "model": effective_blind_model,
                "raw_passed": blind_raw_passed,
                "post_repair_passed": blind_post_passed,
                "diagnostic_warnings": blind_warnings,
            },
            "verified_ids": verified_ids,
            "task_verified_ids": verified_ids,
            "draft_ids": draft_ids,
            "skipped_hpc_ids": skipped_hpc,
            "tasks": tasks,
        }

    lock = threading.Lock()
    if to_run:
        workers = max(1, min(max_workers, len(to_run)))
        logger.info("[compile_dag] compiling %d task(s) with max_workers=%d (reused %d verified)", len(to_run), workers, len(ordered))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    compile_single_task,
                    dag_data=dag_data,
                    entry=entry,
                    question_id=qid,
                    repo_id=repo_id,
                    is_debug=is_debug,
                    llm_caller=llm_caller,
                    blind_solver_llm_caller=blind_solver_llm_caller,
                    blind_solver_model_name=effective_blind_model,
                    max_repair_rounds=max_repair_rounds,
                ): (idx, qid, is_debug)
                for idx, qid, entry, is_debug in to_run
            }
            for fut in as_completed(futures):
                idx, qid, is_debug = futures[fut]
                try:
                    task_res = fut.result()
                except Exception as exc:
                    logger.warning("[compile_dag] unexpected error compiling %s: %s", qid, str(exc)[:200])
                    task_res = {
                        "question_id": qid,
                        "is_debug": is_debug,
                        "status": "draft",
                        "attempts": 0,
                        "errors": [str(exc)],
                        "gold_score": 0.0,
                        "counterexamples": [],
                        "deterministic_weight": 0.0,
                        "llm_judge_weight": 0.0,
                        "data_file_count": 0,
                        "starter_file_count": 0,
                        "question_files": {},
                    }
                with lock:
                    ordered[idx] = task_res
                    snap = _snapshot()
                    if on_progress is not None:
                        on_progress(snap)

    return _snapshot()


def _compiled_path(storage_path: Path, projection_id: str) -> Path:
    safe_id = _slug(projection_id)
    return Path(storage_path) / COMPILED_DIR / f"{safe_id}.json"


def save_compiled_benchmark(storage_path: Path, projection_id: str, payload: dict[str, Any]) -> Path:
    path = _compiled_path(storage_path, projection_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def load_compiled_benchmark(storage_path: Path, projection_id: str) -> dict[str, Any] | None:
    if not storage_path:
        return None
    path = _compiled_path(Path(storage_path), projection_id)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def build_compiled_pack_files(
    compiled: dict[str, Any],
    *,
    include_drafts: bool = False,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Build MAB task-pack ZIP entries from compiled benchmark tasks."""
    files: dict[str, str] = {}
    exported_ids: list[str] = []
    skipped_drafts: list[str] = []

    for task in compiled.get("tasks") or []:
        if task.get("status") != "verified" and not include_drafts:
            skipped_drafts.append(task["question_id"])
            continue
        qfiles = task.get("question_files") or {}
        if not qfiles:
            skipped_drafts.append(task["question_id"])
            continue
        files.update(qfiles)
        exported_ids.append(task["question_id"])

    summary = {
        "source": "compiled_verified" if not include_drafts else "compiled_all",
        "exported_ids": exported_ids,
        "verified_ids": list(compiled.get("verified_ids") or []),
        "draft_ids": list(compiled.get("draft_ids") or []),
        "skipped_draft_ids": skipped_drafts,
        "skipped_heavy_commits": list(compiled.get("skipped_hpc_ids") or []),
        "skipped_heavy_debug_cases": [],
        "compiled_at": compiled.get("compiled_at"),
    }
    files["manifest.json"] = json.dumps(summary, ensure_ascii=False, indent=2)
    return files, summary
