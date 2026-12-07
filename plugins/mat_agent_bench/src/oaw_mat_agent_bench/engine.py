"""Card resource actions backed by the embedded MATTER evaluator."""

from base64 import b64decode, b64encode
from typing import Literal
from binascii import Error as Base64Error
from datetime import datetime, timezone
from io import BytesIO
import json
from math import isfinite
import os
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj, rmtree
import stat
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import sys
import threading

_MAT_BENCH_IMPORT_LOCK = threading.Lock()
_PYTEST_RUNNER_PATCHED = False


class _DevNullSubprocessProxy:
    """Proxy stdlib subprocess so pytest_runner never inherits parent stdin.

    In OAW production/desktop mode on Windows, backend/launcher.py keeps a
    daemon thread blocked on ReadFile(stdin) to detect parent exit. Child
    Python processes that inherit that synchronous pipe handle deadlock during
    startup until TimeoutExpired.
    """

    def __init__(self, module):
        self._module = module

    def __getattr__(self, name):
        return getattr(self._module, name)

    def run(self, *args, **kwargs):
        if kwargs.get("stdin") is None and kwargs.get("input") is None:
            kwargs["stdin"] = self._module.DEVNULL
        return self._module.run(*args, **kwargs)


def _patch_pytest_runner_stdin():
    global _PYTEST_RUNNER_PATCHED
    if _PYTEST_RUNNER_PATCHED:
        return
    from mat_bench.validators import pytest_runner

    if not isinstance(pytest_runner.subprocess, _DevNullSubprocessProxy):
        pytest_runner.subprocess = _DevNullSubprocessProxy(pytest_runner.subprocess)
    _PYTEST_RUNNER_PATCHED = True


def _ensure_mat_bench_imported():
    if "mat_bench" in sys.modules and _PYTEST_RUNNER_PATCHED:
        return
    with _MAT_BENCH_IMPORT_LOCK:
        if "mat_bench" not in sys.modules:
            # mat_bench.validators.atomworld eagerly tries `from pymatgen...`.
            # Inside OAW, another pack may expose pymatgen across dozens of wheel
            # directories, stalling Windows NTFS import for >30s while holding
            # OAW node locks. Temporarily shield pymatgen during mat_bench import
            # and restore sys.modules immediately so other packs stay unaffected.
            shielded = [mod for mod in ("numpy", "pymatgen") if mod not in sys.modules]
            for mod in shielded:
                sys.modules[mod] = None  # type: ignore[assignment]
            try:
                import mat_bench  # noqa: F401
            finally:
                for mod in shielded:
                    if sys.modules.get(mod) is None:
                        sys.modules.pop(mod, None)
        _patch_pytest_runner_stdin()

def _mat_bench_registry():
    _ensure_mat_bench_imported()
    from mat_bench.registry import Registry
    return Registry

def _mat_bench_eval():
    _ensure_mat_bench_imported()
    from mat_bench.evaluation import EvidenceExtractor, grade_question
    from mat_bench.harness import scan_workspace_artifacts
    from mat_bench.schemas import LLMConfig
    return EvidenceExtractor, grade_question, scan_workspace_artifacts, LLMConfig
from pydantic import BaseModel, ConfigDict, Field
import yaml

from open_agent_world.plugin_api import ConflictError, PermissionDeniedError, ResourceValidationError

from . import store
from .lifecycle import QUESTION_BANK, WORKSPACES, hosted_question_ids

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 4096
PYTEST_HOOK_FILES = {
    "conftest.py", "sitecustomize.py", "usercustomize.py",
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
}
BLOCKED_BINARY_SUFFIXES = {".pyc", ".pyo", ".pyd", ".so", ".dll", ".pth"}


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QuestionRequest(Request):
    question_id: str = Field(min_length=1)


class ExportPromptRequest(QuestionRequest):
    mode: Literal["tool", "clean"] = "tool"


class ImportTaskPack(Request):
    filename: str
    content_base64: str


class SubmitSolution(QuestionRequest):
    answer: str
    files: dict[str, str] = Field(default_factory=dict)
    binary_files: dict[str, str] = Field(default_factory=dict)
    agent_name: str = Field(min_length=1)
    model_name: str = Field(min_length=1)


class ListRuns(Request):
    question_id: str | None = None
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class RunRequest(Request):
    run_id: str = Field(min_length=1)


def _human(context) -> None:
    if context.actor_id is not None:
        raise PermissionDeniedError("Only a human can manage the benchmark's questions and runs")


def _relative_path(name: str, *, pattern: bool = False) -> Path:
    parts = name.replace("\\", "/").split("/")
    forbidden = '<>:"|\x00' if pattern else '<>:"|?*\x00'
    if any(
        part in {"", ".", ".."} or part.endswith((".", " "))
        or PureWindowsPath(part).is_reserved()
        or any(char in forbidden or ord(char) < 32 for char in part)
        for part in parts
    ):
        raise ResourceValidationError(f"Unsafe relative path: {name!r}")
    return Path(*parts)


def _inside(root: Path, path: Path) -> Path:
    target = root / path
    if not target.resolve().is_relative_to(root.resolve()):
        raise ResourceValidationError(f"Path escapes its storage directory: {str(path)!r}")
    return target


def _decode(content: str, label: str) -> bytes:
    try:
        return b64decode(content, validate=True)
    except (Base64Error, ValueError) as error:
        raise ResourceValidationError(f"Invalid base64 for {label}") from error


def _unpack(data: bytes, destination: Path) -> None:
    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_ENTRIES or sum(item.file_size for item in members) > MAX_ARCHIVE_BYTES:
                raise ResourceValidationError("Task pack exceeds the extraction limit")
            seen = set()
            for member in members:
                name = member.orig_filename
                relative = _relative_path(name[:-1] if member.is_dir() else name)
                key = relative.as_posix().casefold()
                file_type = stat.S_IFMT(member.external_attr >> 16)
                if key in seen or file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ResourceValidationError(f"Duplicate or unsupported ZIP entry: {name!r}")
                seen.add(key)
                target = _inside(destination, relative)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, target.open("xb") as output:
                        copyfileobj(source, output)
    except (BadZipFile, RuntimeError, FileExistsError, NotADirectoryError) as error:
        raise ResourceValidationError("Task pack must be a readable ZIP with distinct file paths") from error


def _question(directory: Path, question_id: str):
    try:
        return _mat_bench_registry()(directory / QUESTION_BANK).get_question(question_id)
    except KeyError as error:
        raise ResourceValidationError(f"Unknown question: {question_id}") from error


def _public_yaml(question) -> dict:
    return yaml.safe_load((question.question_dir / "question.yaml").read_text(encoding="utf-8"))


def _metadata(question, public: dict) -> dict:
    item = question.item
    return {
        "id": item.id,
        "title": str(public.get("title") or item.intent),
        "category": str(public.get("category") or item.domain),
        "difficulty": item.difficulty,
        "tags": list(item.tags),
        "check_count": len(item.scoring_checklist),
        "has_pytest": any(check.verify == "pytest_check" for check in item.scoring_checklist),
    }


def _public_lines(value) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    return [entry for entry in value if isinstance(entry, str)] if isinstance(value, list) else []


def _judge_settings(context) -> tuple[str, str, str | None]:
    model, base_url, key_ref = store.judge_config(context.storage_path)
    if not model:
        return model, base_url, None
    key = os.environ.get("MAB_JUDGE_API_KEY")
    if not key and context.resolve_secret is not None:
        key = context.resolve_secret(key_ref or "judge_api_key") or context.resolve_secret("MAB_JUDGE_API_KEY")
    resolver = getattr(context, "resolve_model", None)
    if resolver is not None and (model.startswith("oaw:") or not key):
        try:
            conn = resolver(model)
        except Exception:
            conn = None
        if conn is not None:
            resolved_model = str(getattr(conn, "model_id", "") or "").removeprefix("openai/")
            resolved_url = str(getattr(conn, "base_url", "") or "")
            resolved_key = getattr(conn, "api_key", None) or None
            if resolved_model:
                model = resolved_model
            if not base_url and resolved_url:
                base_url = resolved_url
            if not key and resolved_key:
                key = resolved_key
    return model, base_url, key


def overview(context, arguments):
    Request.model_validate(arguments)
    directory = context.storage_path
    ids = hosted_question_ids(directory)
    model, base_url, key = _judge_settings(context)
    return {
        "question_count": len(ids),
        "run_count": store.run_count(directory),
        "leaderboard": store.leaderboard(directory, ids)[:5],
        "judge_config": {"model": model, "base_url": base_url, "configured": bool(model and key)},
    }


def list_questions(context, arguments):
    Request.model_validate(arguments)
    if not hosted_question_ids(context.storage_path):
        return {"questions": []}
    registry = _mat_bench_registry()(context.storage_path / QUESTION_BANK)
    return {"questions": [_metadata(q, _public_yaml(q)) for q in registry.list_questions()]}


def get_question(context, arguments):
    request = QuestionRequest.model_validate(arguments)
    question = _question(context.storage_path, request.question_id)
    public = _public_yaml(question)
    prompt = question.item.human_prompt_seed
    artifacts = _public_lines(public.get("expected_artifacts"))
    # Existing packs often document output names in the prompt itself.
    checks = {check.id for check in question.item.scoring_checklist if check.verify == "artifact_exists"}
    for ref in question.item.reference_answers:
        if ref.key in checks and isinstance(ref.value, str) and ref.value and ref.value in prompt:
            if ref.value not in artifacts:
                artifacts.append(ref.value)
    data_files = [
        {"key": df.key, "path": df.path, "description": df.description}
        for df in question.item.data_files
    ]
    return {
        **_metadata(question, public),
        "prompt": prompt,
        "data_files": data_files,
        "constraints": _public_lines(public.get("constraints")),
        "expected_artifacts": artifacts,
        "check_types": list(dict.fromkeys(check.verify for check in question.item.scoring_checklist)),
    }


def _render_agent_prompt(detail: dict, *, benchmark_card_id: str | None = None) -> str:
    lines = [
        f"# MatAgentBench Task: {detail['title']}",
        "",
        f"- **Question ID**: `{detail['id']}`",
        f"- **Category**: `{detail['category']}`",
        f"- **Difficulty**: `{detail['difficulty']}`",
        f"- **Checks**: {detail['check_count']} ({(', '.join(detail['check_types'])) or 'standard'})",
    ]
    if benchmark_card_id:
        lines.append(f"- **Benchmark Card ID**: `{benchmark_card_id}`")
    lines.extend(["", "## Task Instructions", "", detail["prompt"].strip()])
    if detail.get("data_files"):
        lines.extend(["", "## Provided Input Data Files", ""])
        for item in detail["data_files"]:
            desc = f" — {item['description']}" if item.get("description") else ""
            lines.append(f"- `{item['path']}`{desc}")
    if detail["constraints"]:
        lines.extend(["", "## Constraints", ""])
        lines.extend(f"- {item}" for item in detail["constraints"])
    if detail["expected_artifacts"]:
        lines.extend(["", "## Expected Output Files", ""])
        lines.extend(f"- `{item}`" for item in detail["expected_artifacts"])
    lines.extend([
        "",
        "## Submission Protocol",
        "",
        "1. Complete all required code, analysis, and output files with the exact relative paths and JSON keys specified above.",
        "2. Do not fabricate or hardcode placeholder metrics; compute all values cleanly.",
        "3. Submit your solution via `mab_submit_solution` with:",
        f"   - `question_id`: `{detail['id']}`",
        "   - `agent_name` and `model_name`: your agent and model identifiers",
        "   - `answer`: a concise summary of your implementation and key numerical results",
        "   - `files`: a dictionary mapping each relative file path (e.g. `src/...`, `results/...`) to its full UTF-8 text content",
        "4. After submission, report the returned score and per-criterion pass/fail breakdown.",
    ])
    return "\n".join(lines) + "\n"


def _render_clean_prompt(detail: dict) -> str:
    lines = [
        f"# {detail['title']}",
        "",
        "## Task Instructions",
        "",
        detail["prompt"].strip(),
    ]
    data_files = detail.get("data_files") or []
    if data_files:
        lines.extend(["", "## Provided Input Data Files", ""])
        for item in data_files:
            desc = f" — {item['description']}" if item.get("description") else ""
            lines.append(f"- `{item['path']}`{desc}")
    if detail["constraints"]:
        lines.extend(["", "## Constraints", ""])
        lines.extend(f"- {item}" for item in detail["constraints"])
    if detail["expected_artifacts"]:
        lines.extend(["", "## Required Output Files", ""])
        lines.extend(f"- `{item}`" for item in detail["expected_artifacts"])
    lines.extend([
        "",
        "## Execution Notes",
        "",
        "- Work directly inside your sandbox workspace using the exact relative file paths listed above.",
        "- Run your code on the provided input files to generate and verify every required output file; do not hardcode or fabricate placeholder values.",
    ])
    return "\n".join(lines).strip() + "\n"


def export_prompt(context, arguments):
    request = ExportPromptRequest.model_validate(arguments)
    detail = get_question(context, {"question_id": request.question_id})
    safe_id = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in detail["id"]).strip("._") or "task"
    clean_md = _render_clean_prompt(detail)
    tool_md = _render_agent_prompt(detail, benchmark_card_id=context.node_id)
    return {
        "question_id": detail["id"],
        "title": detail["title"],
        "filename": f"{safe_id}_prompt.md",
        "prompt_markdown": clean_md if request.mode == "clean" else tool_md,
        "clean_prompt_markdown": clean_md,
    }


def export_data_files(context, arguments):
    _human(context)
    request = QuestionRequest.model_validate(arguments)
    question = _question(context.storage_path, request.question_id)
    qdir = question.question_dir
    collected: dict[str, tuple[bytes, str]] = {}

    def _add_file(src_rel: Path, *, target_rel: Path | None = None, kind: str = "data"):
        src_clean = _relative_path(src_rel.as_posix())
        dst_clean = _relative_path((target_rel or src_clean).as_posix())
        if not src_clean.parts or src_clean.parts[0].casefold() == "tests" or src_clean.as_posix().casefold() == "question.yaml":
            return
        if not dst_clean.parts or dst_clean.parts[0].casefold() == "tests" or dst_clean.as_posix().casefold() == "question.yaml":
            return
        full = _inside(qdir, src_clean)
        if not full.exists() or not full.is_file() or full.is_symlink():
            return
        collected[dst_clean.as_posix()] = (full.read_bytes(), kind)

    starter_dir = qdir / "starter_workspace"
    if starter_dir.is_dir():
        for f in sorted(starter_dir.rglob("*")):
            if f.is_file() and not f.is_symlink():
                _add_file(f.relative_to(qdir), target_rel=f.relative_to(starter_dir), kind="starter")

    data_dir = qdir / "data"
    if data_dir.is_dir():
        for f in sorted(data_dir.rglob("*")):
            if f.is_file() and not f.is_symlink():
                _add_file(f.relative_to(qdir), kind="data")
    for df in question.item.data_files:
        _add_file(_relative_path(df.path), kind="data")

    return {
        "question_id": question.id,
        "files": [
            {
                "path": rel,
                "kind": kind,
                "size_bytes": len(raw),
                "content_base64": b64encode(raw).decode("ascii"),
            }
            for rel, (raw, kind) in sorted(collected.items())
        ],
    }

def _validate_question(question) -> Path:
    path = _relative_path(question.id)
    if len(path.parts) != 1:
        raise ResourceValidationError("Question ID must be a single directory name")
    for data_file in question.item.data_files:
        _relative_path(data_file.path)
    refs = {ref.key: ref for ref in question.item.reference_answers}
    ids = {check.id for check in question.item.scoring_checklist}
    if len(ids) != len(question.item.scoring_checklist):
        raise ResourceValidationError(f"Duplicate check IDs in question {question.id}")
    for check in question.item.scoring_checklist:
        if not isfinite(check.weight):
            raise ResourceValidationError(f"Check weights must be finite in question {question.id}")
        ref = refs.get(check.id)
        if ref is None:
            continue
        if check.verify == "artifact_exists" and ref.workspace_resolve == "root" and isinstance(ref.value, str):
            _relative_path(ref.value.strip())
        if isinstance(ref.value, dict):
            for key in ("script", "target_path", "filename"):
                value = ref.value.get(key)
                if isinstance(value, str) and value:
                    _relative_path(value, pattern=key == "filename")
    return path


def import_task_pack(context, arguments):
    _human(context)
    request = ImportTaskPack.model_validate(arguments)
    if not request.filename.lower().endswith(".zip"):
        raise ResourceValidationError("Task pack filename must end in .zip")
    if len(request.content_base64) > 4 * ((MAX_ARCHIVE_BYTES + 2) // 3):
        raise ResourceValidationError("Task pack exceeds the upload limit")
    directory = context.storage_path
    bank = directory / QUESTION_BANK
    with TemporaryDirectory(dir=directory) as temp:
        extracted = Path(temp) / "archive"
        staged = Path(temp) / "questions"
        _unpack(_decode(request.content_base64, "task pack"), extracted)
        manifests = sorted(extracted.rglob("question.yaml"))
        if not manifests:
            raise ResourceValidationError("Task pack contains no question.yaml files")
        parents = {manifest.parent for manifest in manifests}
        staged.mkdir()
        for index, manifest in enumerate(manifests):
            if parents.intersection(manifest.parent.parents):
                raise ResourceValidationError("Task pack contains nested question directories")
            manifest.parent.rename(staged / str(index))
        questions = _mat_bench_registry()(staged).list_questions()
        if len(questions) != len(manifests):
            raise ResourceValidationError("Task pack contains invalid questions or duplicate IDs")

        occupied = {entry.name.casefold() for entry in bank.iterdir()}
        destinations = []
        imported_ids = []
        skipped_existing_ids = []
        for question in questions:
            path = _validate_question(question)
            if path.name.casefold() in occupied:
                skipped_existing_ids.append(question.id)
                continue
            occupied.add(path.name.casefold())
            destinations.append((question.question_dir, _inside(bank, path)))
            imported_ids.append(question.id)
        if not destinations:
            raise ConflictError(f"Question already exists: {skipped_existing_ids[0]}")
        moved = []
        try:
            for source, target in destinations:
                source.rename(target)
                moved.append((source, target))
        except OSError:
            for source, target in reversed(moved):
                target.rename(source)
            raise
    result = {"imported_question_ids": imported_ids}
    if skipped_existing_ids:
        result["skipped_existing_ids"] = skipped_existing_ids
    return result


def delete_question(context, arguments):
    _human(context)
    request = QuestionRequest.model_validate(arguments)
    bank = context.storage_path / QUESTION_BANK
    question = _question(context.storage_path, request.question_id)
    path = _inside(bank, Path(question.question_dir.name))
    if path.resolve() != question.question_dir or path.is_symlink():
        raise ResourceValidationError("Question is outside this card's question bank")
    with TemporaryDirectory(dir=bank.parent) as temp:
        path.rename(Path(temp) / "deleted")
    return {"question_id": question.id, "deleted": True}


def _submission_files(request: SubmitSolution, has_pytest: bool) -> dict[Path, bytes]:
    files = {}
    seen = set()
    for group, binary in ((request.files, False), (request.binary_files, True)):
        for name, content in group.items():
            relative = _relative_path(name)
            key = relative.as_posix().casefold()
            if key in seen:
                raise ResourceValidationError(f"Duplicate workspace file: {name!r}")
            # The pinned pytest runner starts Python from the workspace. Keep
            # interpreter startup hooks and pytest configuration author-owned.
            if has_pytest and (relative.suffix.lower() in BLOCKED_BINARY_SUFFIXES or relative.name.lower() in PYTEST_HOOK_FILES):
                raise ResourceValidationError(f"Executable or pytest configuration file in submission: {name!r}")
            seen.add(key)
            files[relative] = _decode(content, name) if binary else content.encode("utf-8")
    for key in seen:
        if any(parent.as_posix() in seen for parent in Path(key).parents):
            raise ResourceValidationError("Workspace includes a file and directory with the same path")
    return files


def _evidence(workspace: Path, request: SubmitSolution, baseline: set[str] | None = None):
    # The pinned revision only extracts trajectory JSON. A direct submission has
    # model metadata but no calls or events. Use the harness's artifact scanner.
    with TemporaryDirectory(dir=workspace.parent.parent) as temp:
        trajectory = Path(temp) / "trajectory.json"
        trajectory.write_text(json.dumps([{
            "status": "completed",
            "trajectory": {"agent_name": request.agent_name, "meta": {"model_name": request.model_name}},
        }]), encoding="utf-8")
        evidence = _mat_bench_eval()[0]().extract(trajectory, task_id=request.question_id, final_answer=request.answer)
    evidence.workspace_dir = str(workspace)
    artifacts = _mat_bench_eval()[2](workspace, baseline or set())
    for art in artifacts:
        if hasattr(art, "path") and isinstance(art.path, str):
            art.path = art.path.replace("\\", "/")
    evidence.artifacts = artifacts
    return evidence


def _criterion_report(check, result, workspace: Path, question_dir: Path) -> dict:
    reason = result.reason
    if check.verify == "pytest_check" and not result.passed and not reason.startswith("pytest timed out"):
        # Pytest assertion and collection output can contain hidden source code.
        reason = "Pytest did not pass"
    reason = reason.replace(str(workspace), "workspace").replace(str(question_dir), "question")
    return {**result.model_dump(mode="json"), "weight": check.weight, "reason": reason}


def submit_and_grade(context, arguments):
    request = SubmitSolution.model_validate(arguments)
    if context.cancelled.is_set():
        raise ResourceValidationError("Grading was cancelled")
    directory = context.storage_path
    question = _question(directory, request.question_id)
    checks = question.item.scoring_checklist
    files = _submission_files(request, any(check.verify == "pytest_check" for check in checks))
    model, base_url, key = _judge_settings(context)
    llm_cfg = _mat_bench_eval()[3](model=model, base_url=base_url or None, api_key=key) if model and key else None
    created_at = datetime.now(timezone.utc).isoformat()
    run_id = uuid4().hex
    workspace_dir = Path(WORKSPACES) / run_id
    workspace = _inside(directory, workspace_dir)
    workspace.mkdir()
    try:
        baseline: set[str] = set()
        data_src = question.question_dir / "data"
        if data_src.is_dir():
            for src_file in data_src.rglob("*"):
                if src_file.is_file():
                    rel = src_file.relative_to(question.question_dir)
                    dst = _inside(workspace, rel)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(src_file.read_bytes())
                    baseline.add(str(rel))
                    baseline.add(rel.as_posix())
        for relative, content in files.items():
            target = _inside(workspace, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                output.write(content)
        report = _mat_bench_eval()[1](
            question=question, answer=request.answer, evidence=_evidence(workspace, request, baseline=baseline),
            question_dir=question.question_dir, llm_cfg=llm_cfg, model_name=request.model_name,
        )
        if context.cancelled.is_set():
            raise ResourceValidationError("Grading was cancelled")
        record = report.record
        run = {
            "run_id": run_id, "question_id": question.id,
            "passed": report.passed, "score": report.score,
            "passed_count": record.passed_count, "total_count": record.total_count,
            "judge_error_count": record.judge_error_count,
        }
        criteria = [
            _criterion_report(check, record.criteria_results[check.id], workspace, question.question_dir)
            for check in checks
        ]
        store.save_run(directory, {
            **run,
            "agent_name": request.agent_name, "model_name": request.model_name, "status": "graded",
            "workspace_dir": workspace_dir.as_posix(), "created_at": created_at,
            "graded_at": datetime.now(timezone.utc).isoformat(),
        }, {"criteria": criteria, "answer": request.answer})
    except BaseException:
        rmtree(workspace)
        raise
    return {**run, "criteria": criteria}


def list_runs(context, arguments):
    request = ListRuns.model_validate(arguments)
    runs = store.list_runs(context.storage_path, request.question_id, request.limit, request.offset)
    return {"runs": runs}


def get_run(context, arguments):
    request = RunRequest.model_validate(arguments)
    run = store.get_run(context.storage_path, request.run_id)
    if run is None:
        raise ResourceValidationError(f"Unknown run: {request.run_id}")
    return run


def delete_run(context, arguments):
    _human(context)
    request = RunRequest.model_validate(arguments)
    directory = context.storage_path
    run = get_run(context, request.model_dump())
    workspace = _inside(directory / WORKSPACES, _relative_path(run["run_id"]))
    if workspace.exists():
        rmtree(workspace)
    store.delete_run(directory, run["run_id"])
    return {"run_id": run["run_id"], "deleted": True}


def leaderboard(context, arguments):
    Request.model_validate(arguments)
    directory = context.storage_path
    ids = hosted_question_ids(directory)
    return {"leaderboard": store.leaderboard(directory, ids), "question_count": len(ids)}
