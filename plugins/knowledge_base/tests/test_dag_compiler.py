import base64
import io
import json
import math
import zipfile
import pytest
import yaml

from mkb.spaces.dag_mab import TIERS

from oaw_knowledge_base import dag_benchmark_compiler as compiler
from oaw_knowledge_base import dag_export


def _sample_dag():
    return {
        "repo_metadata": {"repo_id": "aimd-pilot-test"},
        "global_objective_mode3": {
            "initial_state_C0": {
                "files": ["docs/problem_statement.md"],
                "problem_statement_md": {
                    "title": "AIMD Diffusion Analysis",
                    "scientific_objective": "Compute diffusivity from trajectories.",
                    "target_materials_and_states": ["Li3PS4"],
                    "mandatory_global_protocols": ["Use weighted Arrhenius regression."],
                    "workspace_and_io_conventions": ["Write JSON to results/."],
                    "explicit_implementation_freedom": ["Use stdlib."],
                },
            },
            "end_to_end_acceptance_criteria": ["Match diffusivity."],
        },
        "commit_dag": [
            {
                "commit_id": "C1",
                "parent_commits": ["C0"],
                "commit_role": "data_analysis",
                "difficulty_and_compute": {
                    "self_compute_tier": TIERS[0],
                    "cumulative_compute_tier_from_C0": TIERS[0],
                    "cognitive_level": "L2",
                },
                "base_commit_snapshot": {"inherited_from_parents": ["docs/problem_statement.md"], "hidden_from_agent": []},
                "issue": {
                    "issue_id": "ISSUE-01",
                    "title": "Compute linear diffusivity",
                    "agent_prompt": "Implement src/calc.py to compute D = slope / 6.0 from data/msd.json.",
                },
                "expected_commit_artifacts": ["src/calc.py", "results/out.json"],
                "verification_assertions": {
                    "tier1_syntax_and_convergence": [{"check_name": "parse", "deterministic_rule": "parses"}],
                    "tier2_physical_invariants_PASS_TO_PASS": [{"check_name": "pos", "deterministic_rule": "D > 0"}],
                    "tier3_scientific_targets_FAIL_TO_PASS": [{"check_name": "acc", "metric": "D", "ground_truth_from_paper": "0.2", "tolerance_or_rule": "within 1%"}],
                },
            },
            {
                "commit_id": "C2",
                "parent_commits": ["C1"],
                "commit_role": "production_simulation",
                "difficulty_and_compute": {
                    "self_compute_tier": TIERS[4],
                    "cumulative_compute_tier_from_C0": TIERS[4],
                    "cognitive_level": "L3",
                },
                "base_commit_snapshot": {"inherited_from_parents": ["src/calc.py"], "hidden_from_agent": []},
                "issue": {
                    "issue_id": "ISSUE-02",
                    "title": "Run VASP AIMD",
                    "agent_prompt": "Run 200 ps VASP AIMD and do unweighted regression.",
                },
                "expected_commit_artifacts": ["results/XDATCAR"],
                "verification_assertions": {
                    "tier1_syntax_and_convergence": [],
                    "tier2_physical_invariants_PASS_TO_PASS": [],
                    "tier3_scientific_targets_FAIL_TO_PASS": [
                        {"check_name": "ea", "metric": "Ea", "ground_truth_from_paper": "reference_Ea", "tolerance_or_rule": "within 5% of reference_Ea"}
                    ],
                },
            },
        ],
        "side_branch_debugging_cases": [
            {
                "branch_name": "debug/wrong-unit",
                "branched_from_commit": "C1",
                "self_compute_tier": TIERS[0],
                "injected_scientific_flaw": "Missing 1e-4 A^2/ps to cm^2/s conversion.",
                "agent_prompt": "Fix diffusivity unit mismatch in src/calc.py.",
                "root_cause_explanation": "Missing 1e-4 factor.",
                "fix_verification_FAIL_TO_PASS": ["D_cm2_s matches slope/6 * 1e-4"],
            }
        ],
    }


def _valid_commit_spec():
    return {
        "title": "Linear Diffusivity Analysis",
        "difficulty": "medium",
        "domain": "battery",
        "task_type": "material_characterization",
        "intent": "Compute Einstein diffusivity with unit conversion.",
        "constraints": ["Use ONLY the Python standard library."],
        "expected_artifacts": ["src/calc.py", "results/out.json"],
        "prompt_markdown": "Implement `fit_diffusivity(dt, msd)` in `src/calc.py` and run on `data/msd.json` to write `results/out.json`.",
        "data_files": {},
        "fixture_generator_py": (
            "import json\n"
            "from pathlib import Path\n"
            "dt = [float(i) for i in range(1, 11)]\n"
            "msd = [1.2 * t + 0.5 for t in dt]\n"
            "Path('data/msd.json').write_text(json.dumps({'dt': dt, 'msd': msd}), encoding='utf-8')\n"
        ),
        "starter_workspace": {},
        "test_file_content": (
            "import importlib, json, os\n"
            "from pathlib import Path\n"
            "def _mod(monkeypatch):\n"
            "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
            "    monkeypatch.syspath_prepend(str(ws / 'src'))\n"
            "    if 'calc' in importlib.sys.modules: del importlib.sys.modules['calc']\n"
            "    return importlib.import_module('calc')\n"
            "def test_unseen_linear(monkeypatch):\n"
            "    m = _mod(monkeypatch)\n"
            "    res = m.fit_diffusivity([1.0, 2.0, 3.0, 4.0], [3.0, 5.4, 7.8, 10.2])\n"
            "    assert abs(res['D_ang2_ps'] - 0.4) < 1e-6\n"
            "    assert abs(res['D_cm2_s'] - 4.0e-5) < 1e-10\n"
            "def test_scaling_invariance(monkeypatch):\n"
            "    m = _mod(monkeypatch)\n"
            "    r1 = m.fit_diffusivity([0.0, 1.0, 2.0], [0.0, 6.0, 12.0])\n"
            "    r2 = m.fit_diffusivity([0.0, 1.0, 2.0], [10.0, 16.0, 22.0])\n"
            "    assert abs(r1['D_cm2_s'] - 1e-4) < 1e-9\n"
            "    assert abs(r1['D_cm2_s'] - r2['D_cm2_s']) < 1e-9\n"
            "def test_fixed_fixture_output(monkeypatch):\n"
            "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
            "    out = json.loads((ws / 'results' / 'out.json').read_text(encoding='utf-8'))\n"
            "    assert abs(out['D_ang2_ps'] - 0.2) < 1e-6\n"
            "    assert abs(out['D_cm2_s'] - 2.0e-5) < 1e-10\n"
        ),
        "test_criteria": [
            {"id": "pytest_unseen", "nodeid": "test_unseen_linear", "criterion": "[Must] Exact fit on unseen trajectory.", "weight": 0.35},
            {"id": "pytest_invariant", "nodeid": "test_scaling_invariance", "criterion": "[Must] Shift invariance.", "weight": 0.25},
            {"id": "pytest_fixture", "nodeid": "test_fixed_fixture_output", "criterion": "[Must] Fixture ground truth.", "weight": 0.30},
        ],
        "gold_solution": {
            "files": {
                "src/calc.py": (
                    "import json\nfrom pathlib import Path\n"
                    "def fit_diffusivity(dt, msd):\n"
                    "    mx = sum(dt)/len(dt); my = sum(msd)/len(msd)\n"
                    "    slope = sum((x-mx)*(y-my) for x,y in zip(dt,msd)) / sum((x-mx)**2 for x in dt)\n"
                    "    d = slope / 6.0\n"
                    "    return {'D_ang2_ps': d, 'D_cm2_s': d * 1e-4}\n"
                    "if __name__ == '__main__':\n"
                    "    d = json.loads(Path('data/msd.json').read_text())\n"
                    "    Path('results').mkdir(exist_ok=True)\n"
                    "    Path('results/out.json').write_text(json.dumps(fit_diffusivity(d['dt'], d['msd'])))\n"
                )
            },
            "run_command": ["python", "src/calc.py"],
        },
        "counterexamples": [
            {
                "name": "missing_unit_conversion",
                "kind": "buggy",
                "files": {
                    "src/calc.py": (
                        "import json\nfrom pathlib import Path\n"
                        "def fit_diffusivity(dt, msd):\n"
                        "    mx = sum(dt)/len(dt); my = sum(msd)/len(msd)\n"
                        "    slope = sum((x-mx)*(y-my) for x,y in zip(dt,msd)) / sum((x-mx)**2 for x in dt)\n"
                        "    d = slope / 6.0\n"
                        "    return {'D_ang2_ps': d, 'D_cm2_s': d}\n"
                        "if __name__ == '__main__':\n"
                        "    d = json.loads(Path('data/msd.json').read_text())\n"
                        "    Path('results').mkdir(exist_ok=True)\n"
                        "    Path('results/out.json').write_text(json.dumps(fit_diffusivity(d['dt'], d['msd'])))\n"
                    )
                },
                "run_command": ["python", "src/calc.py"],
            },
            {
                "name": "hardcoded_constant_shortcut",
                "kind": "shortcut",
                "files": {
                    "src/calc.py": (
                        "import json\nfrom pathlib import Path\n"
                        "def fit_diffusivity(dt, msd):\n"
                        "    return {'D_ang2_ps': 0.2, 'D_cm2_s': 2.0e-5}\n"
                        "if __name__ == '__main__':\n"
                        "    Path('results').mkdir(exist_ok=True)\n"
                        "    Path('results/out.json').write_text(json.dumps({'D_ang2_ps': 0.2, 'D_cm2_s': 2.0e-5}))\n"
                    )
                },
                "run_command": ["python", "src/calc.py"],
            },
        ],
    }


def _valid_debug_spec():
    spec = _valid_commit_spec()
    spec["title"] = "Debug Missing Unit Factor"
    spec["starter_workspace"] = {
        "src/calc.py": spec["counterexamples"][0]["files"]["src/calc.py"],
    }
    return spec


def test_audit_dag_for_benchmark_detects_conflicts_and_tiers():
    audit = compiler.audit_dag_for_benchmark(_sample_dag())
    assert audit["local_runnable_ids"] == ["C1", "debug/wrong-unit"]
    assert audit["hpc_only_ids"] == ["C2"]
    assert any("C2" in item for item in audit["protocol_conflicts"])
    assert "C2:reference_Ea" in audit["undefined_references"]
    assert audit["benchmark_ready_structure"] is False


def test_compile_dag_tasks_verifies_gold_buggy_shortcut_and_exports(tmp_path, monkeypatch):
    dag = _sample_dag()
    calls = {"commit": 0}

    def fake_llm(messages):
        payload = json.loads(messages[-1]["content"])
        if "previous_spec" in payload:
            # Repair round returns strict valid spec
            return _valid_commit_spec()
        if payload.get("task_kind") == "debug":
            return _valid_debug_spec()
        calls["commit"] += 1
        if calls["commit"] == 1:
            # First attempt has weak shortcut that falsely passes -> forces meta-validator repair!
            weak = _valid_commit_spec()
            weak["counterexamples"][1]["files"] = weak["gold_solution"]["files"]
            return weak
        return _valid_commit_spec()

    compiled = compiler.compile_dag_tasks(
        dag, llm_caller=fake_llm, max_tier=TIERS[1], include_debug=True, max_repair_rounds=2, max_workers=1,
    )
    assert compiled["skipped_hpc_ids"] == ["C2"]
    assert len(compiled["verified_ids"]) == 2
    assert compiled["draft_ids"] == []
    commit_task = next(t for t in compiled["tasks"] if not t["is_debug"])
    debug_task = next(t for t in compiled["tasks"] if t["is_debug"])
    assert commit_task["attempts"] == 2  # Triggered repair and then passed!
    assert commit_task["gold_score"] == 1.0
    assert commit_task["deterministic_weight"] == 0.9
    assert commit_task["llm_judge_weight"] == 0.0
    assert debug_task["starter_file_count"] == 1
    assert any(c["name"] == "unmodified_buggy_starter" and c["rejected_properly"] for c in debug_task["counterexamples"])

    # Wire through dag_export save + export_dag_mab auto-verified pack
    class _Projections:
        def require(self, pid):
            return {"status": "completed", "data": dag}

    class _KB:
        oaw_projections = _Projections()

    class _Ctx:
        node_id = "kb-1"
        storage_path = tmp_path

    monkeypatch.setattr(dag_export, "_client", lambda ctx: _KB())
    compiler.save_compiled_benchmark(tmp_path, "proj-1", compiled)

    # Verify compiled_dag_benchmark summary + per-task file structure inspector
    inspected = dag_export.compiled_dag_benchmark(_Ctx(), {"projection_id": "proj-1"})
    assert inspected["compiled"]["verified_ids"] == compiled["verified_ids"]
    first_task = inspected["compiled"]["tasks"][0]
    assert "question.yaml" in first_task["files"]
    assert "tests/test_behavioral.py" in first_task["files"]
    assert "question_files" not in first_task
    task_files = dag_export.compiled_dag_benchmark(
        _Ctx(), {"projection_id": "proj-1", "question_id": first_task["question_id"]},
    )
    assert "question.yaml" in task_files["files"]
    assert "data/msd.json" in task_files["files"]

    exported = dag_export.export_dag_mab(_Ctx(), {"projection_id": "proj-1"})
    assert exported["summary"]["source"] == "compiled_verified"
    assert len(exported["summary"]["exported_ids"]) == 2
    zf = zipfile.ZipFile(io.BytesIO(base64.b64decode(exported["content_base64"])))
    names = set(zf.namelist())
    assert any(n.endswith("/data/msd.json") for n in names)
    assert any(n.endswith("/starter_workspace/src/calc.py") for n in names)
    assert any(n.endswith("/tests/test_behavioral.py") for n in names)
    qyaml_name = next(n for n in names if n.endswith("/question.yaml") and "DAG_" in n)
    q = yaml.safe_load(zf.read(qyaml_name).decode("utf-8"))
    by_verify = {}
    for item in q["scoring_checklist"]:
        by_verify[item["verify"]] = round(by_verify.get(item["verify"], 0.0) + item["weight"], 4)
    assert by_verify == {"artifact_exists": 0.1, "pytest_check": 0.9}
    assert "verified_benchmark" in q["tags"]


def test_parse_sse_stream_handles_thinking_chunks_and_json_fallback():
    class _FakeSSEResp:
        headers = {"content-type": "text/event-stream; charset=utf-8"}

        def __init__(self, lines):
            self._lines = lines

        def iter_lines(self):
            yield from self._lines

    sse = _FakeSSEResp([
        ": keepalive",
        'data: {"choices":[{"delta":{"reasoning_content":"thinking..."},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"{\\"step\\":\\"A\\","},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"\\"ok\\":true}"},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ])
    content, finish = compiler._parse_sse_stream(sse)
    assert json.loads(content) == {"step": "A", "ok": True}
    assert finish == "stop"

    sse_trunc = _FakeSSEResp([
        'data: {"choices":[{"delta":{"content":"{\\"partial\\":1"},"finish_reason":"length"}]}',
    ])
    _, finish_trunc = compiler._parse_sse_stream(sse_trunc)
    assert finish_trunc == "length"

    class _FakeJSONResp:
        headers = {"content-type": "application/json"}

        def __init__(self):
            self.was_read = False

        def read(self):
            self.was_read = True
            return b""

        def json(self):
            assert self.was_read is True
            return {"choices": [{"message": {"content": '{"fallback":true}'}, "finish_reason": "stop"}]}

    jresp = _FakeJSONResp()
    jcontent, jfinish = compiler._parse_sse_stream(jresp)
    assert json.loads(jcontent) == {"fallback": True}
    assert jfinish == "stop"


def test_compile_single_task_two_step_and_partial_patch_repair():
    dag = _sample_dag()
    commit_entry = dag["commit_dag"][0]
    full = _valid_commit_spec()
    step_a_keys = {
        "title", "difficulty", "domain", "task_type", "intent",
        "constraints", "expected_artifacts", "prompt_markdown",
        "data_files", "fixture_generator_py", "starter_workspace", "gold_solution",
    }
    step_a_payload = {k: full[k] for k in step_a_keys}
    step_b_weak = {
        "test_file_content": full["test_file_content"],
        "test_criteria": full["test_criteria"],
        "counterexamples": [
            full["counterexamples"][0],
            {**full["counterexamples"][1], "files": full["gold_solution"]["files"]},
        ],
    }
    seen_stages = []

    def two_step_llm(messages):
        payload = json.loads(messages[-1]["content"])
        if payload.get("stage") == "A":
            seen_stages.append("A")
            return step_a_payload
        if payload.get("stage") == "B":
            seen_stages.append("B")
            # Confirm _preview_gold_run actually materialized data/msd.json and ran gold_solution
            assert "data/msd.json" in payload["data_preview"]
            produced = json.loads(payload["produced_outputs"]["results/out.json"])
            assert abs(produced["D_ang2_ps"] - 0.2) < 1e-9
            assert payload["gold_run_error"] == ""
            return step_b_weak
        assert "previous_spec" in payload
        seen_stages.append("repair")
        # Return ONLY the patched field (partial repair) to ensure merge preserves Step A + tests
        return {"counterexamples": full["counterexamples"]}

    res = compiler.compile_single_task(
        dag_data=dag,
        entry=commit_entry,
        question_id="DAG_aimd_pilot_test_C1",
        repo_id="aimd-pilot-test",
        is_debug=False,
        llm_caller=two_step_llm,
        max_repair_rounds=1,
        enable_blind_solver=False,
        require_alternative_gold=False,
        require_shortcut_partial=False,
    )
    assert seen_stages == ["A", "B", "repair"]
    assert res["status"] == "verified"
    assert res["gold_score"] == 1.0
    assert res["attempts"] == 2
    assert res["errors"] == []


def test_public_api_contract_gate_blocks_undeclared_helper_and_allows_declared():
    # Reproduces the exact C1 failure: prose mentions 'Build' and 'src/build_graphs.py',
    # but never declares `build(...)` as a Python API while test_behavioral.py calls m.build(...).
    prompt_missing_api = (
        "# Build periodic ALIGNN bond and line graphs (C1)\n\n"
        "Implement `src/build_graphs.py` for the small crystal fixtures in `data/`.\n"
        "Run `python src/build_graphs.py` to write `results/graphs.bin`."
    )
    test_src = (
        "import importlib.util, os\n"
        "from pathlib import Path\n"
        "def mod():\n"
        "    p = Path(os.environ['MAT_BENCH_WORKSPACE']) / 'src' / 'build_graphs.py'\n"
        "    spec = importlib.util.spec_from_file_location('agent_build_graphs', p)\n"
        "    m = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(m)\n"
        "    return m\n"
        "def test_case():\n"
        "    m = mod()\n"
        "    assert m.build({}, {}) is not None\n"
    )
    errs = compiler._check_public_api_contract(
        prompt_missing_api, test_src, {"src/build_graphs.py": "def build(r, e): return {}"}
    )
    assert len(errs) == 1
    assert "'build'" in errs[0]

    prompt_with_api = prompt_missing_api + "\n\n## Required Python API\n- `build(record, elements) -> dict`\n"
    errs_ok = compiler._check_public_api_contract(
        prompt_with_api, test_src, {"src/build_graphs.py": "def build(r, e): return {}"}
    )
    assert errs_ok == []


def test_single_task_recompile_preserves_other_verified_tasks():
    dag = _sample_dag()
    compiled_ids = []

    def single_llm(messages):
        payload = json.loads(messages[-1]["content"])
        compiled_ids.append(payload.get("question_id"))
        if payload.get("task_kind") == "debug":
            return _valid_debug_spec()
        return _valid_commit_spec()

    initial = compiler.compile_dag_tasks(
        dag, llm_caller=single_llm, max_tier=TIERS[1], include_debug=True, max_repair_rounds=0, max_workers=1,
    )
    assert len(initial["verified_ids"]) == 2
    commit_qid = next(t["question_id"] for t in initial["tasks"] if not t["is_debug"])
    debug_qid = next(t["question_id"] for t in initial["tasks"] if t["is_debug"])
    compiled_ids.clear()

    # Force recompile ONLY the commit task while preserving the already-verified debug task
    updated = compiler.compile_dag_tasks(
        dag,
        llm_caller=single_llm,
        max_tier=TIERS[1],
        include_debug=True,
        max_repair_rounds=0,
        max_workers=1,
        target_ids=[commit_qid],
        existing_compiled=initial,
        reuse_verified=False,
    )
    assert compiled_ids == [commit_qid]
    assert updated["verified_ids"] == [commit_qid, debug_qid]
    assert len(updated["tasks"]) == 2


def test_failure_kind_separation_and_gold_run_error_rejection():
    # 1. Gold with a failing run_command must be rejected even if it wrote artifacts beforehand
    bad_gold = _valid_commit_spec()
    bad_gold["gold_solution"]["files"]["src/calc.py"] += "\nraise SystemExit(2)\n"
    res_bad_gold = compiler.verify_compiled_spec(bad_gold, is_debug=False)
    assert res_bad_gold["verified"] is False
    assert any("run_command failed" in err for err in res_bad_gold["errors"])

    # 2. A counterexample that only fails via SyntaxError / collection crash is NOT a valid behavioral catch
    broken_ce = _valid_commit_spec()
    broken_ce["counterexamples"][0]["files"]["src/calc.py"] = "def fit_diffusivity(dt, msd:\n    broken syntax\n"
    res_broken_ce = compiler.verify_compiled_spec(broken_ce, is_debug=False)
    assert res_broken_ce["verified"] is False
    ce0 = res_broken_ce["counterexample_reports"][0]
    assert ce0["rejected_properly"] is False
    assert any("collection" in err or "crashed" in err for err in res_broken_ce["errors"])

    # 3. must_fail_criteria enforces that a targeted counterexample fails the SPECIFIC named test via assertion
    targeted = _valid_commit_spec()
    targeted["counterexamples"][1]["must_fail_criteria"] = ["pytest_fixture"]  # hardcoded shortcut passes pytest_fixture!
    res_missed = compiler.verify_compiled_spec(targeted, is_debug=False)
    assert res_missed["verified"] is False
    assert any("must_fail_criteria" in err and "pytest_fixture" in err for err in res_missed["errors"])

    targeted_ok = _valid_commit_spec()
    targeted_ok["counterexamples"][1]["must_fail_criteria"] = ["pytest_unseen"]
    res_ok = compiler.verify_compiled_spec(targeted_ok, is_debug=False)
    assert res_ok["verified"] is True


def test_c1_pbc_cross_boundary_regression_and_oaw_parity_grading(tmp_path):
    """Fixed C1 PBC regression: orthogonal + triclinic cross-boundary, alt Gold, no_pbc must fail PBC, plus real MAB grading."""
    gold_src = (
        "import json, math\n"
        "from pathlib import Path\n"
        "_SHIFTS = [(a, b, c) for a in (-1, 0, 1) for b in (-1, 0, 1) for c in (-1, 0, 1)]\n"
        "def _cart(lat, f):\n"
        "    return [f[0]*lat[0][k] + f[1]*lat[1][k] + f[2]*lat[2][k] for k in range(3)]\n"
        "def min_periodic_distance(lattice, frac_a, frac_b):\n"
        "    best = float('inf')\n"
        "    for s in _SHIFTS:\n"
        "        df = [frac_b[k] + s[k] - frac_a[k] for k in range(3)]\n"
        "        v = _cart(lattice, df)\n"
        "        d = math.sqrt(v[0]*v[0] + v[1]*v[1] + v[2]*v[2])\n"
        "        if d < best: best = d\n"
        "    return best\n"
        "def run(in_path='data/structures.json', out_path='results/distances.json'):\n"
        "    recs = json.loads(Path(in_path).read_text(encoding='utf-8'))\n"
        "    out = [{'id': r['id'], 'd_min': min_periodic_distance(r['lattice'], r['a'], r['b'])} for r in recs]\n"
        "    Path(out_path).parent.mkdir(parents=True, exist_ok=True)\n"
        "    Path(out_path).write_text(json.dumps(out), encoding='utf-8')\n"
        "    return out\n"
        "if __name__ == '__main__':\n"
        "    run()\n"
    )
    # Alternative valid implementation (fractional minimum-image wrap + different helper structure)
    alt_gold_src = (
        "import json, math\n"
        "from pathlib import Path\n"
        "def min_periodic_distance(lattice, frac_a, frac_b):\n"
        "    base = [(frac_b[k] - frac_a[k]) - round(frac_b[k] - frac_a[k]) for k in range(3)]\n"
        "    best = 1e30\n"
        "    for sx in (-1, 0, 1):\n"
        "        for sy in (-1, 0, 1):\n"
        "            for sz in (-1, 0, 1):\n"
        "                df = (base[0] + sx, base[1] + sy, base[2] + sz)\n"
        "                vx = df[0]*lattice[0][0] + df[1]*lattice[1][0] + df[2]*lattice[2][0]\n"
        "                vy = df[0]*lattice[0][1] + df[1]*lattice[1][1] + df[2]*lattice[2][1]\n"
        "                vz = df[0]*lattice[0][2] + df[1]*lattice[1][2] + df[2]*lattice[2][2]\n"
        "                dist = math.hypot(vx, vy, vz)\n"
        "                if dist < best: best = dist\n"
        "    return best\n"
        "if __name__ == '__main__':\n"
        "    recs = json.loads(Path('data/structures.json').read_text(encoding='utf-8'))\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/distances.json').write_text(json.dumps(\n"
        "        [{'id': r['id'], 'd_min': min_periodic_distance(r['lattice'], r['a'], r['b'])} for r in recs]\n"
        "    ), encoding='utf-8')\n"
    )
    # Runnable no_pbc counterexample: identical to Gold except periodic shifts stripped to ((0, 0, 0),)
    no_pbc_src = gold_src.replace(
        "_SHIFTS = [(a, b, c) for a in (-1, 0, 1) for b in (-1, 0, 1) for c in (-1, 0, 1)]",
        "_SHIFTS = [(0, 0, 0)]",
    )
    shortcut_src = (
        "import json\nfrom pathlib import Path\n"
        "def min_periodic_distance(lattice, frac_a, frac_b): return 0.2\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/distances.json').write_text(json.dumps([{'id': 's0', 'd_min': 0.2}]), encoding='utf-8')\n"
    )
    spec = {
        "title": "Periodic Minimum-Image Distance (PBC Regression)",
        "difficulty": "medium",
        "domain": "agnostic",
        "task_type": "simulation",
        "intent": "Compute periodic minimum-image distance across orthogonal and triclinic cells.",
        "constraints": ["Pure Python standard library only."],
        "expected_artifacts": ["src/pbc.py", "results/distances.json"],
        "prompt_markdown": (
            "## Required Python API\n"
            "Implement `min_periodic_distance(lattice, frac_a, frac_b) -> float` in `src/pbc.py`.\n"
            "Run `python src/pbc.py` on `data/structures.json` to write `results/distances.json`."
        ),
        "data_files": {
            "data/structures.json": json.dumps([
                {"id": "s0", "lattice": [[10, 0, 0], [0, 10, 0], [0, 0, 10]], "a": [0.99, 0.5, 0.5], "b": [0.01, 0.5, 0.5]},
            ]),
        },
        "starter_workspace": {},
        "gold_solution": {"files": {"src/pbc.py": gold_src}, "run_command": ["python", "src/pbc.py"]},
        "alternative_gold_solution": {"files": {"src/pbc.py": alt_gold_src}, "run_command": ["python", "src/pbc.py"]},
        "test_file_content": (
            "import importlib, json, math, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "def _mod(monkeypatch):\n"
            "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
            "    monkeypatch.syspath_prepend(str(ws / 'src'))\n"
            "    importlib.sys.modules.pop('pbc', None)\n"
            "    return importlib.import_module('pbc')\n"
            "def test_pbc_cross_boundary(monkeypatch):\n"
            "    m = _mod(monkeypatch)\n"
            "    d_orth = m.min_periodic_distance([[10,0,0],[0,10,0],[0,0,10]], [0.99,0.5,0.5], [0.01,0.5,0.5])\n"
            "    assert math.isclose(d_orth, 0.2, rel_tol=1e-6)\n"
            "    # Triclinic cell with cross-boundary wrap\n"
            "    tric = [[10.0, 0.0, 0.0], [3.0, 9.0, 0.0], [0.0, 0.0, 10.0]]\n"
            "    d_tric = m.min_periodic_distance(tric, [0.98, 0.98, 0.0], [0.02, 0.02, 0.0])\n"
            "    expected = math.hypot(0.04*10.0 + 0.04*3.0, 0.04*9.0)\n"
            "    assert math.isclose(d_tric, expected, rel_tol=1e-6)\n"
            "def test_interior_distance(monkeypatch):\n"
            "    m = _mod(monkeypatch)\n"
            "    d = m.min_periodic_distance([[10,0,0],[0,10,0],[0,0,10]], [0.2,0.2,0.2], [0.5,0.6,0.2])\n"
            "    assert math.isclose(d, 5.0, rel_tol=1e-6)\n"
            "def test_cli_generates_output(tmp_path):\n"
            "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
            "    clean = tmp_path / 'cli_run'\n"
            "    (clean / 'data').mkdir(parents=True)\n"
            "    (clean / 'src').mkdir()\n"
            "    (clean / 'data' / 'structures.json').write_text((ws / 'data' / 'structures.json').read_text(encoding='utf-8'), encoding='utf-8')\n"
            "    (clean / 'src' / 'pbc.py').write_text((ws / 'src' / 'pbc.py').read_text(encoding='utf-8'), encoding='utf-8')\n"
            "    proc = subprocess.run([sys.executable, 'src/pbc.py'], cwd=clean, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)\n"
            "    assert proc.returncode == 0\n"
            "    out = json.loads((clean / 'results' / 'distances.json').read_text(encoding='utf-8'))\n"
            "    assert math.isclose(out[0]['d_min'], 0.2, rel_tol=1e-6)\n"
        ),
        "test_criteria": [
            {"id": "pytest_pbc_cross_boundary", "nodeid": "test_pbc_cross_boundary", "criterion": "[Must] Orthogonal & triclinic cross-boundary PBC.", "weight": 0.45},
            {"id": "pytest_interior", "nodeid": "test_interior_distance", "criterion": "[Must] Interior Euclidean distance.", "weight": 0.225},
            {"id": "pytest_cli", "nodeid": "test_cli_generates_output", "criterion": "[Must] CLI generates fresh output.", "weight": 0.225},
        ],
        "counterexamples": [
            {
                "name": "no_pbc",
                "kind": "buggy",
                "files": {"src/pbc.py": no_pbc_src},
                "run_command": ["python", "src/pbc.py"],
                "must_fail_criteria": ["pytest_pbc_cross_boundary"],
            },
            {
                "name": "constant_shortcut",
                "kind": "shortcut",
                "files": {"src/pbc.py": shortcut_src},
                "run_command": ["python", "src/pbc.py"],
                "must_fail_criteria": ["pytest_interior"],
            },
        ],
    }

    ver = compiler.verify_compiled_spec(spec, is_debug=False)
    assert ver["verified"] is True, ver["errors"]
    assert ver["gold_report"]["score"] == 1.0
    assert ver["alternative_gold_report"]["score"] == 1.0
    no_pbc_rep = next(c for c in ver["counterexample_reports"] if c["name"] == "no_pbc")
    assert no_pbc_rep["rejected_properly"] is True
    assert "pytest_pbc_cross_boundary" in no_pbc_rep["assertion_failed_ids"]
    assert no_pbc_rep["run_error"] == ""

    # End-to-end OAW MatAgentBench parity check: export compiled pack -> import -> real submit_and_grade
    from oaw_mat_agent_bench import engine as mab_engine, lifecycle as mab_lifecycle
    from open_agent_world.plugin_api import NodeResourceContext
    import threading

    qid = "DAG_pbc_regression_C1"
    qyaml = compiler._build_question_yaml(question_id=qid, repo_id="pbc_regression", is_debug=False, spec=spec, verification=ver)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"question_bank/{qid}/question.yaml", qyaml)
        zf.writestr(f"question_bank/{qid}/tests/test_behavioral.py", spec["test_file_content"])
        for rel, content in ver["data_files"].items():
            zf.writestr(f"question_bank/{qid}/{rel}", content)
    mab_dir = tmp_path / "mab_card"
    mab_dir.mkdir()
    mab_lifecycle.initialize(mab_dir, {})
    ctx = NodeResourceContext("mab-1", mab_dir, threading.Event())
    mab_engine.import_task_pack(ctx, {"filename": "pbc.zip", "content_base64": base64.b64encode(buf.getvalue()).decode("ascii")})
    # Submit ONLY Gold's files + its generated output (no pre-run inside grading workspace)
    graded = mab_engine.submit_and_grade(ctx, {
        "question_id": qid,
        "agent_name": "TestAgent",
        "model_name": "test-model",
        "answer": "Implemented PBC",
        "files": {
            "src/pbc.py": alt_gold_src,
            "results/distances.json": json.dumps([{"id": "s0", "d_min": 0.2}]),
        },
    })
    assert graded["passed"] is True
    assert graded["score"] == 1.0


def test_lr_multibatch_protocol_and_degenerate_fixture_regression():
    """Fixed LR Debug regression: catches degenerate training CSV + distinguishes multi-batch vs full-batch."""
    # 1. Degenerate CSV: 64 unique IDs but identical (x, target) must be rejected
    degen_csv = "id,x,target\n" + "\n".join(f"{i},200.0,1.0" for i in range(64)) + "\n"
    degen_errs = compiler._check_training_fixture_diversity(
        "Fix mini-batch training loop with 20 epochs.", {"data/samples.csv": degen_csv},
    )
    assert len(degen_errs) == 1
    assert "Degenerate training fixture" in degen_errs[0]

    # 2. Non-degenerate multi-batch regression: true multi-batch Gold + alt Gold pass, full-batch buggy fails
    rows_csv = "id,x,target\n" + "\n".join(f"{i},{10.0 + (i % 10) * 2.0},{0.5 * (10.0 + (i % 10) * 2.0)}" for i in range(100)) + "\n"
    train_gold = (
        "import csv, json, math\n"
        "from pathlib import Path\n"
        "def run_training(csv_path='data/samples.csv', out_path='results/metrics.json', epochs=4, batch_size=64):\n"
        "    with open(csv_path, newline='', encoding='utf-8') as f:\n"
        "        rows = list(csv.DictReader(f))\n"
        "    n_train = int(0.8 * len(rows))\n"
        "    xs = [float(r['x']) for r in rows[:n_train]]\n"
        "    ys = [float(r['target']) for r in rows[:n_train]]\n"
        "    n_batches = max(1, math.ceil(n_train / batch_size))\n"
        "    total_steps = epochs * n_batches\n"
        "    w = 0.0\n"
        "    step = 0\n"
        "    lrs = []\n"
        "    for _ in range(epochs):\n"
        "        for b in range(n_batches):\n"
        "            bx = xs[b*batch_size:(b+1)*batch_size]\n"
        "            by = ys[b*batch_size:(b+1)*batch_size]\n"
        "            lr = 0.0005 * (1.0 + step / max(1, total_steps))\n"
        "            lrs.append(lr)\n"
        "            grad = sum(2.0 * (w * x - y) * x for x, y in zip(bx, by)) / len(bx)\n"
        "            w -= lr * grad\n"
        "            step += 1\n"
        "    res = {'w': w, 'total_steps': total_steps, 'n_batches': n_batches, 'step_lrs': lrs}\n"
        "    Path(out_path).parent.mkdir(parents=True, exist_ok=True)\n"
        "    Path(out_path).write_text(json.dumps(res), encoding='utf-8')\n"
        "    return res\n"
        "if __name__ == '__main__':\n"
        "    run_training()\n"
    )
    train_alt = (
        "import csv, json, math\n"
        "from pathlib import Path\n"
        "def run_training(csv_path='data/samples.csv', out_path='results/metrics.json', epochs=4, batch_size=64):\n"
        "    rows = list(csv.DictReader(Path(csv_path).read_text(encoding='utf-8').splitlines()))\n"
        "    n_train = int(0.8 * len(rows))\n"
        "    pairs = [(float(r['x']), float(r['target'])) for r in rows[:n_train]]\n"
        "    batches = [pairs[i:i+batch_size] for i in range(0, len(pairs), batch_size)]\n"
        "    total_steps = epochs * len(batches)\n"
        "    weight = 0.0; lrs = []; s = 0\n"
        "    for _ in range(epochs):\n"
        "        for batch in batches:\n"
        "            lr = 0.0005 * (1.0 + s / max(1, total_steps))\n"
        "            lrs.append(lr)\n"
        "            g = sum(2.0 * (weight * x - y) * x for x, y in batch) / len(batch)\n"
        "            weight = weight - lr * g\n"
        "            s += 1\n"
        "    out = {'w': weight, 'total_steps': total_steps, 'n_batches': len(batches), 'step_lrs': lrs}\n"
        "    Path(out_path).parent.mkdir(parents=True, exist_ok=True)\n"
        "    Path(out_path).write_text(json.dumps(out), encoding='utf-8')\n"
        "    return out\n"
        "if __name__ == '__main__':\n"
        "    run_training()\n"
    )
    # Wrong full-batch update (updates once per epoch on all 80 rows instead of 2 mini-batches)
    train_fullbatch_bug = (
        "import csv, json, math\n"
        "from pathlib import Path\n"
        "def run_training(csv_path='data/samples.csv', out_path='results/metrics.json', epochs=4, batch_size=64):\n"
        "    with open(csv_path, newline='', encoding='utf-8') as f:\n"
        "        rows = list(csv.DictReader(f))\n"
        "    n_train = int(0.8 * len(rows))\n"
        "    xs = [float(r['x']) for r in rows[:n_train]]\n"
        "    ys = [float(r['target']) for r in rows[:n_train]]\n"
        "    n_batches = max(1, math.ceil(n_train / batch_size))\n"
        "    total_steps = epochs * n_batches\n"
        "    w = 0.0; lrs = []\n"
        "    for e in range(epochs):\n"
        "        lr = 0.0005 * (1.0 + e / max(1, total_steps))\n"
        "        lrs.append(lr)\n"
        "        grad = sum(2.0 * (w * x - y) * x for x, y in zip(xs, ys)) / len(xs)\n"
        "        w -= lr * grad\n"
        "    res = {'w': w, 'total_steps': total_steps, 'n_batches': n_batches, 'step_lrs': lrs}\n"
        "    Path(out_path).parent.mkdir(parents=True, exist_ok=True)\n"
        "    Path(out_path).write_text(json.dumps(res), encoding='utf-8')\n"
        "    return res\n"
        "if __name__ == '__main__':\n"
        "    run_training()\n"
    )
    train_shortcut = (
        "import json\nfrom pathlib import Path\n"
        "def run_training(csv_path='data/samples.csv', out_path='results/metrics.json', epochs=4, batch_size=64):\n"
        "    res = {'w': 0.5, 'total_steps': 8, 'n_batches': 2, 'step_lrs': [0.0005]*8}\n"
        "    Path(out_path).parent.mkdir(parents=True, exist_ok=True)\n"
        "    Path(out_path).write_text(json.dumps(res), encoding='utf-8')\n"
        "    return res\n"
        "if __name__ == '__main__':\n"
        "    run_training()\n"
    )
    lr_spec = {
        "title": "Mini-Batch LR Schedule Consistency (Regression)",
        "difficulty": "medium",
        "domain": "agnostic",
        "task_type": "materials_design_and_discovery",
        "intent": "Execute true mini-batch updates matching total_steps = epochs * ceil(n_train / batch_size).",
        "constraints": ["Pure Python standard library only."],
        "expected_artifacts": ["src/train.py", "results/metrics.json"],
        "prompt_markdown": (
            "## Required Python API\n"
            "Implement `run_training(csv_path='data/samples.csv', out_path='results/metrics.json', epochs=4, batch_size=64) -> dict` in `src/train.py`.\n"
            "Use 80% train split, sequential mini-batches of size `batch_size`, update once per mini-batch with `lr = 0.0005 * (1 + step / total_steps)`."
        ),
        "data_files": {"data/samples.csv": rows_csv},
        "starter_workspace": {"src/train.py": train_fullbatch_bug},
        "gold_solution": {"files": {"src/train.py": train_gold}, "run_command": ["python", "src/train.py"]},
        "alternative_gold_solution": {"files": {"src/train.py": train_alt}, "run_command": ["python", "src/train.py"]},
        "test_file_content": (
            "import importlib, json, math, os\n"
            "from pathlib import Path\n"
            "def _mod(monkeypatch):\n"
            "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
            "    monkeypatch.syspath_prepend(str(ws / 'src'))\n"
            "    importlib.sys.modules.pop('train', None)\n"
            "    return importlib.import_module('train')\n"
            "def _oracle(pairs, epochs, batch_size):\n"
            "    batches = [pairs[i:i+batch_size] for i in range(0, len(pairs), batch_size)]\n"
            "    total = epochs * len(batches); w = 0.0; step = 0; lrs = []\n"
            "    for _ in range(epochs):\n"
            "        for b in batches:\n"
            "            lr = 0.0005 * (1.0 + step / max(1, total)); lrs.append(lr)\n"
            "            g = sum(2.0 * (w * x - y) * x for x, y in b) / len(b)\n"
            "            w -= lr * g; step += 1\n"
            "    return w, total, lrs\n"
            "def test_multibatch_schedule(monkeypatch, tmp_path):\n"
            "    m = _mod(monkeypatch)\n"
            "    # 10 rows -> 8 train rows, batch_size=5 -> 2 uneven mini-batches (5 + 3)\n"
            "    syn = tmp_path / 'syn.csv'\n"
            "    pairs = [(5.0 + i, 0.3 * (5.0 + i)) for i in range(10)]\n"
            "    syn.write_text('id,x,target\\n' + '\\n'.join(f'{i},{x},{y}' for i,(x,y) in enumerate(pairs)) + '\\n', encoding='utf-8')\n"
            "    out = m.run_training(str(syn), str(tmp_path / 'out.json'), epochs=3, batch_size=5)\n"
            "    ew, etot, elrs = _oracle(pairs[:8], 3, 5)\n"
            "    assert out['total_steps'] == etot == 6\n"
            "    assert len(out['step_lrs']) == 6\n"
            "    assert all(math.isclose(a, b, rel_tol=1e-9) for a, b in zip(out['step_lrs'], elrs))\n"
            "    assert math.isclose(out['w'], ew, rel_tol=1e-7)\n"
            "def test_fixture_metrics(monkeypatch):\n"
            "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
            "    out = json.loads((ws / 'results' / 'metrics.json').read_text(encoding='utf-8'))\n"
            "    assert out['total_steps'] == 8 and out['n_batches'] == 2\n"
            "    assert len(out['step_lrs']) == 8 and out['step_lrs'][-1] > out['step_lrs'][0]\n"
        ),
        "test_criteria": [
            {"id": "pytest_multibatch_schedule", "nodeid": "test_multibatch_schedule", "criterion": "[Must] Exact multi-batch update schedule.", "weight": 0.55},
            {"id": "pytest_fixture_metrics", "nodeid": "test_fixture_metrics", "criterion": "[Must] Fixture metrics match multi-batch steps.", "weight": 0.35},
        ],
        "counterexamples": [
            {
                "name": "wrong_full_batch",
                "kind": "buggy",
                "files": {"src/train.py": train_fullbatch_bug},
                "run_command": ["python", "src/train.py"],
                "must_fail_criteria": ["pytest_multibatch_schedule", "pytest_fixture_metrics"],
            },
            {
                "name": "hardcoded_shortcut",
                "kind": "shortcut",
                "files": {"src/train.py": train_shortcut},
                "run_command": ["python", "src/train.py"],
                "must_fail_criteria": ["pytest_multibatch_schedule"],
            },
        ],
    }

    ver = compiler.verify_compiled_spec(lr_spec, is_debug=True)
    assert ver["verified"] is True, ver["errors"]
    assert ver["gold_report"]["score"] == 1.0
    assert ver["alternative_gold_report"]["score"] == 1.0
    fb_rep = next(c for c in ver["counterexample_reports"] if c["name"] == "wrong_full_batch")
    assert fb_rep["rejected_properly"] is True
    assert set(fb_rep["assertion_failed_ids"]) >= {"pytest_multibatch_schedule", "pytest_fixture_metrics"}


def test_security_blacklist_alignment_allows_domain_filenames():
    # Domain filenames like inputs/POTCAR are no longer hardcoded in the security blacklist.
    assert compiler._safe_rel_path("inputs/POTCAR") == "inputs/POTCAR"
    assert compiler._safe_rel_path("inputs/potcar_spec.json") == "inputs/potcar_spec.json"
    # MatAgentBench pytest hook filenames & executable/binary suffixes stay strictly blocked.
    for bad in ("conftest.py", "src/pytest.ini", "checkpoints/model.pth", "lib/native.so"):
        with pytest.raises(ValueError, match="Blocked artifact filename"):
            compiler._safe_rel_path(bad)


def test_step_a_self_repair_recovers_from_blocked_suffix():
    gold_ok = (
        "import json\nfrom pathlib import Path\n"
        "def scale(v): return float(v) * 2.0\n"
        "if __name__ == '__main__':\n"
        "    inp = json.loads(Path('data/in.json').read_text(encoding='utf-8'))\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/model.json').write_text(json.dumps({'y': scale(inp['x'])}), encoding='utf-8')\n"
    )
    buggy = gold_ok.replace("float(v) * 2.0", "float(v) * 3.0")
    shortcut = (
        "import json\nfrom pathlib import Path\n"
        "def scale(v): return 10.0\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/model.json').write_text(json.dumps({'y': 10.0}), encoding='utf-8')\n"
    )
    calls: list[str] = []

    def fake_llm(messages):
        sys_txt = messages[0]["content"]
        calls.append(sys_txt[:40])
        if len(calls) == 1:
            # Step A initially emits a blocked .pth suffix
            return {
                "step": "A",
                "title": "Scale Task",
                "difficulty": "easy",
                "domain": "agnostic",
                "task_type": "simulation",
                "intent": "Double a scalar.",
                "constraints": ["Pure Python stdlib only."],
                "expected_artifacts": ["src/app.py", "checkpoints/model.pth"],
                "prompt_markdown": "## Required Python API\nImplement `scale(v)` in `src/app.py`.",
                "data_files": {"data/in.json": json.dumps({"x": 5.0})},
                "starter_workspace": {},
                "gold_solution": {"files": {"src/app.py": gold_ok}, "run_command": ["python", "src/app.py"]},
            }
        if len(calls) == 2:
            # Step A repair must receive the exact blocked-filename error
            assert "Blocked artifact filename" in messages[1]["content"]
            assert "model.pth" in messages[1]["content"]
            return {
                "expected_artifacts": ["src/app.py", "results/model.json"],
            }
        # Step B
        return {
            "step": "B",
            "test_file_content": (
                "import importlib, json, math, os\nfrom pathlib import Path\n"
                "def _m(monkeypatch):\n"
                "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
                "    monkeypatch.syspath_prepend(str(ws / 'src'))\n"
                "    importlib.sys.modules.pop('app', None)\n"
                "    return importlib.import_module('app')\n"
                "def test_scale_api(monkeypatch):\n"
                "    m = _m(monkeypatch)\n"
                "    assert math.isclose(m.scale(5.0), 10.0)\n"
                "    assert math.isclose(m.scale(7.5), 15.0)\n"
                "def test_output_json():\n"
                "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
                "    out = json.loads((ws / 'results' / 'model.json').read_text(encoding='utf-8'))\n"
                "    assert math.isclose(out['y'], 10.0)\n"
            ),
            "test_criteria": [
                {"id": "pytest_scale_api", "nodeid": "test_scale_api", "criterion": "[Must] scale(v) doubles inputs.", "weight": 0.55},
                {"id": "pytest_output_json", "nodeid": "test_output_json", "criterion": "[Must] writes results/model.json.", "weight": 0.35},
            ],
            "counterexamples": [
                {"name": "wrong_factor", "kind": "buggy", "files": {"src/app.py": buggy}, "run_command": ["python", "src/app.py"]},
                {"name": "const_shortcut", "kind": "shortcut", "files": {"src/app.py": shortcut}, "run_command": ["python", "src/app.py"]},
            ],
        }

    res = compiler.compile_single_task(
        dag_data={"repo_metadata": {"repo_id": "demo"}, "global_objective_mode3": {}},
        entry={"commit_id": "C1", "issue": {"title": "Scale"}},
        question_id="DAG_demo_C1",
        repo_id="demo",
        is_debug=False,
        llm_caller=fake_llm,
        max_repair_rounds=1,
        enable_blind_solver=False,
        require_alternative_gold=False,
        require_shortcut_partial=False,
    )
    assert res["status"] == "verified", res["errors"]
    assert res["gold_score"] == 1.0
    assert len(calls) == 3  # Step A -> Step A repair -> Step B


def test_readonly_data_file_in_expected_artifacts_rejected_and_repaired():
    gold_ok = (
        "import json\nfrom pathlib import Path\n"
        "def scale(v): return float(v) * 2.0\n"
        "if __name__ == '__main__':\n"
        "    inp = json.loads(Path('data/in.json').read_text(encoding='utf-8'))\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/out.json').write_text(json.dumps({'y': scale(inp['x'])}), encoding='utf-8')\n"
    )
    buggy = gold_ok.replace("float(v) * 2.0", "float(v) * 3.0")
    shortcut = (
        "import json\nfrom pathlib import Path\n"
        "def scale(v): return 10.0\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/out.json').write_text(json.dumps({'y': 10.0}), encoding='utf-8')\n"
    )
    test_src = (
        "import importlib, json, math, os\nfrom pathlib import Path\n"
        "def _m(monkeypatch):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    monkeypatch.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('app', None)\n"
        "    return importlib.import_module('app')\n"
        "def test_scale_api(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    assert math.isclose(m.scale(5.0), 10.0)\n"
        "    assert math.isclose(m.scale(7.5), 15.0)\n"
        "def test_output_json():\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    out = json.loads((ws / 'results' / 'out.json').read_text(encoding='utf-8'))\n"
        "    assert math.isclose(out['y'], 10.0)\n"
    )
    bad_spec = {
        "title": "Readonly Overlap Regression",
        "difficulty": "easy",
        "domain": "agnostic",
        "task_type": "simulation",
        "intent": "Double a scalar.",
        "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["data/in.json", "src/app.py", "results/out.json"],
        "prompt_markdown": "## Required Python API\nImplement `scale(v)` in `src/app.py`.",
        "data_files": {"data/in.json": json.dumps({"x": 5.0})},
        "starter_workspace": {},
        "gold_solution": {"files": {"src/app.py": gold_ok}, "run_command": ["python", "src/app.py"]},
        "test_file_content": test_src,
        "test_criteria": [
            {"id": "pytest_scale_api", "nodeid": "test_scale_api", "criterion": "[Must] scale(v) doubles inputs.", "weight": 0.55},
            {"id": "pytest_output_json", "nodeid": "test_output_json", "criterion": "[Must] writes results/out.json.", "weight": 0.35},
        ],
        "counterexamples": [
            {"name": "wrong_factor", "kind": "buggy", "files": {"src/app.py": buggy}, "run_command": ["python", "src/app.py"]},
            {"name": "const_shortcut", "kind": "shortcut", "files": {"src/app.py": shortcut}, "run_command": ["python", "src/app.py"]},
        ],
    }

    # 1. Final gate (verify_compiled_spec + _run_solution_and_grade) MUST reject & dock Gold for data/in.json
    ver = compiler.verify_compiled_spec(bad_spec, is_debug=False)
    assert ver["verified"] is False
    assert ver["gold_report"]["score"] < 0.999
    assert any("data/in.json" in err and "read-only input" in err for err in ver["errors"])
    a1 = next(c for c in ver["gold_report"]["criteria"] if c["id"] == "artifact_1")
    assert a1["passed"] is False and a1["failure_kind"] == "missing_artifact"

    # 2. Step A preview gate catches overlap early and auto-repairs before Step B
    calls: list[int] = []

    def fake_llm(messages):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            return {k: bad_spec[k] for k in (
                "title", "difficulty", "domain", "task_type", "intent", "constraints",
                "expected_artifacts", "prompt_markdown", "data_files", "starter_workspace", "gold_solution",
            )}
        if len(calls) == 2:
            assert "data/in.json" in messages[1]["content"]
            return {"expected_artifacts": ["src/app.py", "results/out.json"]}
        return {
            "step": "B",
            "test_file_content": test_src,
            "test_criteria": bad_spec["test_criteria"],
            "counterexamples": bad_spec["counterexamples"],
        }

    res = compiler.compile_single_task(
        dag_data={"repo_metadata": {"repo_id": "demo"}, "global_objective_mode3": {}},
        entry={"commit_id": "C1", "issue": {"title": "Scale"}},
        question_id="DAG_demo_C1",
        repo_id="demo",
        is_debug=False,
        llm_caller=fake_llm,
        max_repair_rounds=1,
        enable_blind_solver=False,
        require_alternative_gold=False,
        require_shortcut_partial=False,
    )
    assert res["status"] == "verified", res["errors"]
    assert res["gold_score"] == 1.0
    assert len(calls) == 3  # Step A -> Step A repair -> Step B


def test_blind_solver_message_strict_isolation():
    import inspect
    sig = inspect.signature(compiler._build_blind_solver_messages)
    forbidden_params = {"gold_solution", "test_file_content", "produced_outputs", "reference_answers", "counterexamples"}
    assert not (forbidden_params & set(sig.parameters))
    msgs = compiler._build_blind_solver_messages(
        question_id="DAG_demo_C1",
        is_debug=False,
        prompt_markdown="Compute y = 2 * x from data/in.json.",
        expected_artifacts=["src/app.py", "results/out.json"],
        data_preview={"data/in.json": '{"x": 5.0}'},
        starter_workspace={},
    )
    payload = json.loads(msgs[1]["content"])
    assert set(payload.keys()) == {
        "stage", "question_id", "task_kind", "prompt_markdown",
        "expected_artifacts", "data_preview", "starter_workspace",
    }
    for secret in ("gold_solution", "test_file_content", "produced_outputs", "reference_answers", "counterexamples"):
        assert secret not in payload


def test_shortcut_partial_target_weight_missing_artifact_and_scope_gates():
    gold_src = (
        "import json\nfrom pathlib import Path\n"
        "def helper(x): return x * 2.0\n"
        "def run_pipeline(x): return {'val': helper(x), 'meta': 1}\n"
        "if __name__ == '__main__':\n"
        "    d = json.loads(Path('data/in.json').read_text(encoding='utf-8'))\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/out.json').write_text(json.dumps(run_pipeline(d['x'])), encoding='utf-8')\n"
    )
    alt_src = (
        "import json\nfrom pathlib import Path\n"
        "def helper(x): return float(x) + float(x)\n"
        "def run_pipeline(x): return {'meta': 1, 'val': helper(x)}\n"
        "if __name__ == '__main__':\n"
        "    val = json.loads(Path('data/in.json').read_text(encoding='utf-8'))['x']\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/out.json').write_text(json.dumps(run_pipeline(val)), encoding='utf-8')\n"
    )
    buggy_src = gold_src.replace("return x * 2.0", "return x * 3.0")
    shortcut_src = (
        "import json\nfrom pathlib import Path\n"
        "def helper(x): return 10.0\n"
        "def run_pipeline(x): return {'val': 10.0, 'meta': 1}\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/out.json').write_text(json.dumps({'val': 10.0, 'meta': 1}), encoding='utf-8')\n"
    )
    # Surgical partial cheat: helper() is right, pipeline zeroes out 'val' in output
    partial_ok = gold_src.replace("'val': helper(x)", "'val': 0.0")
    # Missing artifact partial cheat: forgets to write results/out.json
    partial_missing_art = (
        "def helper(x): return x * 2.0\n"
        "def run_pipeline(x): return {'val': 0.0, 'meta': 1}\n"
    )
    test_src = (
        "import importlib, json, math, os\nfrom pathlib import Path\n"
        "def _m(mp):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    mp.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('app', None)\n"
        "    return importlib.import_module('app')\n"
        "def test_helper(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    assert math.isclose(m.helper(4.0), 8.0) and math.isclose(m.helper(7.0), 14.0)\n"
        "def test_integrated_output(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    assert math.isclose(m.run_pipeline(6.0)['val'], 12.0)\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    out = json.loads((ws / 'results' / 'out.json').read_text(encoding='utf-8'))\n"
        "    assert math.isclose(out['val'], 10.0)\n"
        "def test_tiny_meta(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    assert m.run_pipeline(6.0)['meta'] == 1\n"
    )
    base_spec = {
        "title": "Partial Gate Test",
        "difficulty": "easy",
        "domain": "agnostic",
        "task_type": "simulation",
        "intent": "Verify shortcut_partial target weight, zero missing artifacts, and failure scope.",
        "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["src/app.py", "results/out.json"],
        "prompt_markdown": "## Required Python API\nImplement `helper(x)` and `run_pipeline(x)` in `src/app.py`.",
        "data_files": {"data/in.json": json.dumps({"x": 5.0})},
        "starter_workspace": {},
        "gold_solution": {"files": {"src/app.py": gold_src}, "run_command": ["python", "src/app.py"]},
        "alternative_gold_solution": {"files": {"src/app.py": alt_src}, "run_command": ["python", "src/app.py"]},
        "test_file_content": test_src,
        "test_criteria": [
            {"id": "pytest_helper", "nodeid": "test_helper", "criterion": "[Must] helper works.", "weight": 0.45},
            {"id": "pytest_integrated", "nodeid": "test_integrated_output", "criterion": "[Must] integrated output.", "weight": 0.40},
            {"id": "pytest_tiny_meta", "nodeid": "test_tiny_meta", "criterion": "[Must] meta == 1.", "weight": 0.05},
        ],
    }
    base_ces = [
        {"name": "buggy", "kind": "buggy", "files": {"src/app.py": buggy_src}, "run_command": ["python", "src/app.py"], "must_fail_criteria": ["pytest_helper"]},
        {"name": "shortcut", "kind": "shortcut", "files": {"src/app.py": shortcut_src}, "run_command": ["python", "src/app.py"], "must_fail_criteria": ["pytest_helper"]},
    ]

    # Case 1: valid surgical shortcut_partial (score = 0.60, 0 missing artifacts, hits exact target criterion) -> PASS
    spec_ok = {
        **base_spec,
        "counterexamples": [
            *base_ces,
            {
                "name": "zero_integrated_val",
                "kind": "shortcut_partial",
                "files": {"src/app.py": partial_ok},
                "run_command": ["python", "src/app.py"],
                "must_fail_criteria": ["pytest_integrated"],
                "allowed_failure_criteria": [],
            },
        ],
    }
    ver_ok = compiler.verify_compiled_spec(spec_ok, require_alternative_gold=True, require_shortcut_partial=True)
    assert ver_ok["verified"] is True, ver_ok["errors"]

    # Case 2: missing artifact in shortcut_partial -> REJECTED even if assertion also fails
    spec_missing = {
        **base_spec,
        "counterexamples": [
            *base_ces,
            {
                "name": "missing_art_partial",
                "kind": "shortcut_partial",
                "files": {"src/app.py": partial_missing_art},
                "run_command": ["python", "src/app.py"],
                "must_fail_criteria": ["pytest_integrated"],
            },
        ],
    }
    ver_missing = compiler.verify_compiled_spec(spec_missing, require_alternative_gold=True, require_shortcut_partial=True)
    assert ver_missing["verified"] is False
    assert any("missing_artifact_ids" in e for e in ver_missing["errors"])

    # Case 3: targeting tiny 0.05 criterion (< 0.15) -> REJECTED
    partial_tiny = gold_src.replace("'meta': 1", "'meta': 2")
    spec_tiny = {
        **base_spec,
        "counterexamples": [
            *base_ces,
            {
                "name": "tiny_target",
                "kind": "shortcut_partial",
                "files": {"src/app.py": partial_tiny},
                "run_command": ["python", "src/app.py"],
                "must_fail_criteria": ["pytest_tiny_meta"],
            },
        ],
    }
    ver_tiny = compiler.verify_compiled_spec(spec_tiny, require_alternative_gold=True, require_shortcut_partial=True)
    assert ver_tiny["verified"] is False
    assert any("target pytest weight" in e for e in ver_tiny["errors"])

    # Case 4: unrelated collateral assertion failure outside allowed_failure_criteria -> REJECTED
    spec_collateral = {
        **base_spec,
        "counterexamples": [
            *base_ces,
            {
                "name": "too_broad",
                "kind": "shortcut_partial",
                "files": {"src/app.py": buggy_src},
                "run_command": ["python", "src/app.py"],
                "must_fail_criteria": ["pytest_integrated"],
                "allowed_failure_criteria": [],
            },
        ],
    }
    ver_coll = compiler.verify_compiled_spec(spec_collateral, require_alternative_gold=True, require_shortcut_partial=True)
    assert ver_coll["verified"] is False
    assert any("unrelated assertion failures" in e for e in ver_coll["errors"])


def test_regression_aimd_c4_unit_contract_and_blind_solver_post_repair():
    """Regression for AIMD C4: prompt omits `/ q` in Ea_eV formula -> caught by unit_contract + blind_solver_raw, repaired & verified by fresh blind_solver_post_repair."""
    gold_src = (
        "import json, math\nfrom pathlib import Path\n"
        "KB = 1.380649e-23\nQ = 1.602176634e-19\n"
        "def compute_ea_ev(slope):\n"
        "    return -float(slope) * KB * math.log(10.0) / Q\n"
        "if __name__ == '__main__':\n"
        "    d = json.loads(Path('data/arrhenius.json').read_text(encoding='utf-8'))\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/ea.json').write_text(json.dumps({'Ea_eV': compute_ea_ev(d['slope'])}), encoding='utf-8')\n"
    )
    # Blind solver following the BUGGY prompt literally (omits `/ Q`, returns Joules ~5.46e-20)
    blind_joules_src = gold_src.replace("/ Q", "")
    # Fresh blind solver following the FIXED prompt (divides by Q, returns ~0.3407 eV)
    blind_ev_src = (
        "import json, math\nfrom pathlib import Path\n"
        "def compute_ea_ev(slope):\n"
        "    kb = 1.380649e-23\n    q = 1.602176634e-19\n"
        "    return (-slope * kb * math.log(10.0)) / q\n"
        "if __name__ == '__main__':\n"
        "    slope = json.loads(Path('data/arrhenius.json').read_text(encoding='utf-8'))['slope']\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/ea.json').write_text(json.dumps({'Ea_eV': compute_ea_ev(slope)}), encoding='utf-8')\n"
    )
    shortcut_src = (
        "import json\nfrom pathlib import Path\n"
        "def compute_ea_ev(slope): return 0.3407\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/ea.json').write_text(json.dumps({'Ea_eV': 0.3407}), encoding='utf-8')\n"
    )
    partial_src = gold_src.replace("compute_ea_ev(d['slope'])", "0.0")
    test_src = (
        "import importlib, json, math, os\nfrom pathlib import Path\n"
        "KB = 1.380649e-23\nQ = 1.602176634e-19\n"
        "def _m(mp):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    mp.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('arrhenius', None)\n"
        "    return importlib.import_module('arrhenius')\n"
        "def test_ea_unit_conversion(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    for sl in (-1717.0, -2500.0):\n"
        "        expected = -sl * KB * math.log(10.0) / Q\n"
        "        assert math.isclose(m.compute_ea_ev(sl), expected, rel_tol=1e-6)\n"
        "def test_cli_ea_output():\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    out = json.loads((ws / 'results' / 'ea.json').read_text(encoding='utf-8'))\n"
        "    expected = -(-1717.0) * KB * math.log(10.0) / Q\n"
        "    assert math.isclose(out['Ea_eV'], expected, rel_tol=1e-6)\n"
    )
    bad_prompt = (
        "Use `k_B = 1.380649e-23` J/K and `q = 1.602176634e-19` C.\n"
        "Compute `Ea_eV = -slope * k_B * ln(10)`.\n"
        "## Required Python API\nImplement `compute_ea_ev(slope)` in `src/arrhenius.py`."
    )
    fixed_prompt = bad_prompt.replace("Ea_eV = -slope * k_B * ln(10)", "Ea_eV = -slope * k_B * ln(10) / q")

    stages_called: list[str] = []

    def fake_llm(messages):
        sys_txt = messages[0]["content"]
        if "Step A" in sys_txt:
            stages_called.append("A")
            return {
                "step": "A",
                "title": "AIMD C4 Arrhenius Ea_eV",
                "difficulty": "medium",
                "domain": "battery",
                "task_type": "simulation",
                "intent": "Compute Arrhenius Ea in eV.",
                "constraints": ["Pure Python stdlib only."],
                "expected_artifacts": ["src/arrhenius.py", "results/ea.json"],
                "unit_contract": {"Ea_eV": "eV", "k_B": "J/K", "q": "C"},
                "formula_checks": ["Ea_eV = -slope * k_B * ln(10) / q"],
                "prompt_markdown": bad_prompt,
                "data_files": {"data/arrhenius.json": json.dumps({"slope": -1717.0})},
                "starter_workspace": {},
                "gold_solution": {"files": {"src/arrhenius.py": gold_src}, "run_command": ["python", "src/arrhenius.py"]},
            }
        if "Step B" in sys_txt:
            stages_called.append("B")
            return {
                "step": "B",
                "test_file_content": test_src,
                "test_criteria": [
                    {"id": "pytest_ea_unit", "nodeid": "test_ea_unit_conversion", "criterion": "[Must] Ea_eV converted J->eV.", "weight": 0.50},
                    {"id": "pytest_cli_ea", "nodeid": "test_cli_ea_output", "criterion": "[Must] CLI writes results/ea.json.", "weight": 0.40},
                ],
                "counterexamples": [
                    {"name": "forgot_divide_q", "kind": "buggy", "files": {"src/arrhenius.py": blind_joules_src}, "run_command": ["python", "src/arrhenius.py"], "must_fail_criteria": ["pytest_ea_unit"]},
                    {"name": "const_ea", "kind": "shortcut", "files": {"src/arrhenius.py": shortcut_src}, "run_command": ["python", "src/arrhenius.py"], "must_fail_criteria": ["pytest_ea_unit"]},
                    {"name": "zero_cli_ea", "kind": "shortcut_partial", "files": {"src/arrhenius.py": partial_src}, "run_command": ["python", "src/arrhenius.py"], "must_fail_criteria": ["pytest_cli_ea"], "allowed_failure_criteria": []},
                ],
            }
        if "solving a benchmark task BLIND" in sys_txt:
            payload = json.loads(messages[1]["content"])
            assert "gold_solution" not in payload and "test_file_content" not in payload
            if "/ q" in payload["prompt_markdown"]:
                stages_called.append("C_blind_post_repair")
                return {"step": "C_blind", "files": {"src/arrhenius.py": blind_ev_src}, "run_command": ["python", "src/arrhenius.py"]}
            stages_called.append("C_blind_raw")
            return {"step": "C_blind", "files": {"src/arrhenius.py": blind_joules_src}, "run_command": ["python", "src/arrhenius.py"]}
        if "differently structured valid Python" in sys_txt:
            stages_called.append("C_alt_gold")
            return {"step": "C_alt_gold", "files": {"src/arrhenius.py": blind_ev_src}, "run_command": ["python", "src/arrhenius.py"]}
        # Repair turn must see dimensional unit mismatch error AND blind_solver_raw diagnostic
        stages_called.append("Repair")
        user_blob = messages[1]["content"]
        assert "Dimensional unit mismatch" in user_blob
        assert "prompt_or_test_mismatch_suspect" in user_blob
        return {"prompt_markdown": fixed_prompt}

    res = compiler.compile_single_task(
        dag_data={"repo_metadata": {"repo_id": "aimd-c4-reg"}, "global_objective_mode3": {}},
        entry={"commit_id": "C4", "issue": {"title": "Arrhenius Ea_eV"}},
        question_id="DAG_aimd-c4-reg_C4",
        repo_id="aimd-c4-reg",
        is_debug=False,
        llm_caller=fake_llm,
        max_repair_rounds=1,
    )
    assert res["status"] == "verified", res["errors"]
    assert res["task_verified"] is True
    # Raw blind failure preserved (never overwritten) AND fresh blank post-repair blind pass succeeded!
    assert res["blind_solver_report"]["raw"]["passed"] is False
    assert res["blind_solver_report"]["raw"]["classification"] == "prompt_or_test_mismatch_suspect"
    assert res["blind_solver_report"]["post_repair"]["passed"] is True
    assert res["blind_solver_report"]["diagnostic_status"] == "blind_passed"
    assert res["alternative_gold_source"] == "blind_solver_post_repair"
    assert stages_called == ["A", "B", "C_blind_raw", "C_alt_gold", "Repair", "C_blind_post_repair"]


def test_regression_alignn_c1_zero_bond_rbf_and_oaw_parity(tmp_path):
    """Regression for ALIGNN C1: zeroing bond['rbf'] while keeping distance_rbf() right must fail shortcut_partial, with exact OAW submit_and_grade parity."""
    gold_src = (
        "import json, math\nfrom pathlib import Path\n"
        "def distance_rbf(d, n=4):\n"
        "    return [math.exp(-((d - float(k)) ** 2)) for k in range(n)]\n"
        "def build_graph(dists):\n"
        "    return {'bonds': [{'d': d, 'rbf': distance_rbf(d)} for d in dists]}\n"
        "if __name__ == '__main__':\n"
        "    d = json.loads(Path('data/dists.json').read_text(encoding='utf-8'))\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/graph.json').write_text(json.dumps(build_graph(d)), encoding='utf-8')\n"
    )
    alt_src = (
        "import json, math\nfrom pathlib import Path\n"
        "def distance_rbf(d, n=4):\n"
        "    out = []\n"
        "    for idx in range(n):\n"
        "        diff = d - idx\n"
        "        out.append(math.exp(-diff * diff))\n"
        "    return out\n"
        "def build_graph(dists):\n"
        "    bonds = []\n"
        "    for dist in dists:\n"
        "        bonds.append({'d': dist, 'rbf': distance_rbf(dist, 4)})\n"
        "    return {'bonds': bonds}\n"
        "if __name__ == '__main__':\n"
        "    dists = json.loads(Path('data/dists.json').read_text(encoding='utf-8'))\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/graph.json').write_text(json.dumps(build_graph(dists)), encoding='utf-8')\n"
    )
    buggy_src = gold_src.replace("math.exp(-((d - float(k)) ** 2))", "0.0")
    shortcut_src = (
        "import json\nfrom pathlib import Path\n"
        "def distance_rbf(d, n=4): return [1.0] * n\n"
        "def build_graph(dists): return {'bonds': [{'d': 1.0, 'rbf': [1.0]*4}]}\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/graph.json').write_text(json.dumps(build_graph([1.0])), encoding='utf-8')\n"
    )
    # Surgical cheat: distance_rbf() is 100% right, but build_graph() writes all-zero bond['rbf']!
    zero_bond_rbf_src = gold_src.replace("'rbf': distance_rbf(d)", "'rbf': [0.0] * 4")

    weak_test_src = (
        "import importlib, json, math, os\nfrom pathlib import Path\n"
        "def _m(mp):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    mp.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('graph', None)\n"
        "    return importlib.import_module('graph')\n"
        "def test_rbf_helper(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    assert math.isclose(m.distance_rbf(1.0)[1], 1.0, rel_tol=1e-9)\n"
        "    assert math.isclose(m.distance_rbf(1.5)[1], math.exp(-0.25), rel_tol=1e-9)\n"
        "def test_bond_rbf_values(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    g = m.build_graph([1.2, 2.4])\n"
        "    assert len(g['bonds']) == 2 and all(len(b['rbf']) == 4 for b in g['bonds'])\n"
    )
    strong_test_src = weak_test_src.replace(
        "assert len(g['bonds']) == 2 and all(len(b['rbf']) == 4 for b in g['bonds'])",
        "assert len(g['bonds']) == 2\n"
        "    for d, b in zip([1.2, 2.4], g['bonds']):\n"
        "        exp = [math.exp(-((d - float(k)) ** 2)) for k in range(4)]\n"
        "        assert all(math.isclose(a, e, rel_tol=1e-6) for a, e in zip(b['rbf'], exp))",
    )
    base_spec = {
        "title": "ALIGNN C1 Bond RBF Regression",
        "difficulty": "medium",
        "domain": "agnostic",
        "task_type": "materials_design_and_discovery",
        "intent": "Compute per-bond RBF features inside build_graph.",
        "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["src/graph.py", "results/graph.json"],
        "prompt_markdown": "## Required Python API\nImplement `distance_rbf(d, n=4)` and `build_graph(dists)` in `src/graph.py`.",
        "data_files": {"data/dists.json": json.dumps([1.2, 2.4])},
        "starter_workspace": {},
        "gold_solution": {"files": {"src/graph.py": gold_src}, "run_command": ["python", "src/graph.py"]},
        "alternative_gold_solution": {"files": {"src/graph.py": alt_src}, "run_command": ["python", "src/graph.py"]},
        "test_criteria": [
            {"id": "pytest_rbf_helper", "nodeid": "test_rbf_helper", "criterion": "[Must] distance_rbf matches Gaussian basis.", "weight": 0.45},
            {"id": "pytest_bond_rbf", "nodeid": "test_bond_rbf_values", "criterion": "[Must] build_graph writes exact bond RBF values.", "weight": 0.45},
        ],
        "counterexamples": [
            {"name": "zero_all", "kind": "buggy", "files": {"src/graph.py": buggy_src}, "run_command": ["python", "src/graph.py"], "must_fail_criteria": ["pytest_rbf_helper"]},
            {"name": "const_all", "kind": "shortcut", "files": {"src/graph.py": shortcut_src}, "run_command": ["python", "src/graph.py"], "must_fail_criteria": ["pytest_rbf_helper"]},
            {"name": "zero_final_bond_rbf", "kind": "shortcut_partial", "files": {"src/graph.py": zero_bond_rbf_src}, "run_command": ["python", "src/graph.py"], "must_fail_criteria": ["pytest_bond_rbf"], "allowed_failure_criteria": []},
        ],
    }

    # Weak test (only checks len == 4) MUST BE REJECTED because zero_final_bond_rbf slips past!
    ver_weak = compiler.verify_compiled_spec({**base_spec, "test_file_content": weak_test_src}, require_alternative_gold=True, require_shortcut_partial=True)
    assert ver_weak["verified"] is False
    assert any("zero_final_bond_rbf" in e for e in ver_weak["errors"])

    # Strong test catches zero_final_bond_rbf cleanly!
    ver_strong = compiler.verify_compiled_spec({**base_spec, "test_file_content": strong_test_src}, require_alternative_gold=True, require_shortcut_partial=True)
    assert ver_strong["verified"] is True, ver_strong["errors"]
    partial_rep = next(c for c in ver_strong["counterexample_reports"] if c["name"] == "zero_final_bond_rbf")
    assert partial_rep["rejected_properly"] is True
    assert partial_rep["assertion_failed_ids"] == ["pytest_bond_rbf"]
    assert partial_rep["missing_artifact_ids"] == []

    # Real OAW MatAgentBench parity check on BOTH Gold and zero_final_bond_rbf submissions
    from oaw_mat_agent_bench import engine as mab_engine, lifecycle as mab_lifecycle
    from open_agent_world.plugin_api import NodeResourceContext
    import threading

    mab_dir = tmp_path / "mab_parity"
    mab_dir.mkdir()
    mab_lifecycle.initialize(mab_dir, {})
    ctx = NodeResourceContext("mab-parity", mab_dir, threading.Event())
    qid = "DAG_alignn_c1_rbf_parity"
    qyaml = compiler._build_question_yaml(
        question_id=qid, repo_id="alignn", is_debug=False,
        spec={**base_spec, "test_file_content": strong_test_src}, verification=ver_strong,
    )
    pack_files = {
        f"question_bank/{qid}/question.yaml": qyaml,
        f"question_bank/{qid}/tests/test_behavioral.py": strong_test_src,
        f"question_bank/{qid}/data/dists.json": ver_strong["data_files"]["data/dists.json"],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for k, v in pack_files.items():
            zf.writestr(k, v)
    mab_engine.import_task_pack(
        ctx,
        {"filename": "alignn_c1_parity.zip", "content_base64": base64.b64encode(buf.getvalue()).decode("ascii")},
    )
    # Gold submission parity
    gold_sub_out = json.dumps({"bonds": [{"d": 1.2, "rbf": [math.exp(-((1.2 - k) ** 2)) for k in range(4)]}, {"d": 2.4, "rbf": [math.exp(-((2.4 - k) ** 2)) for k in range(4)]}]})
    mab_gold = mab_engine.submit_and_grade(
        ctx,
        {"question_id": qid, "answer": "Gold", "files": {"src/graph.py": gold_src, "results/graph.json": gold_sub_out}, "agent_name": "gold", "model_name": "gold"},
    )
    assert mab_gold["score"] == ver_strong["gold_report"]["score"] == 1.0
    assert mab_gold["passed"] is True

    # Surgical shortcut_partial submission parity (compiler score == OAW score!)
    partial_sub_out = json.dumps({"bonds": [{"d": 1.2, "rbf": [0.0]*4}, {"d": 2.4, "rbf": [0.0]*4}]})
    mab_partial = mab_engine.submit_and_grade(
        ctx,
        {"question_id": qid, "answer": "Partial cheat", "files": {"src/graph.py": zero_bond_rbf_src, "results/graph.json": partial_sub_out}, "agent_name": "cheat", "model_name": "cheat"},
    )
    assert abs(mab_partial["score"] - partial_rep["score"]) < 1e-4
    assert mab_partial["passed"] is False


def test_regression_aimd_c1_c3_and_alignn_angle_c2_gates():
    """Fixed regressions for the remaining 4 audit flaws: AIMD C1 bogus CIF, AIMD C3 fake CLI triple, ALIGNN angle global max, ALIGNN C2 exact-ref overfit."""
    # --- 1. ALIGNN debug_missing_angle: 1 nonzero edge bypasses global max(), caught by per-row all() ---
    ang_gold = (
        "import json\nfrom pathlib import Path\n"
        "def line_features(n_edges): return [[0.5, 0.2] for _ in range(n_edges)]\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/ang.json').write_text(json.dumps({'line_rbf': line_features(4)}), encoding='utf-8')\n"
    )
    ang_alt = ang_gold.replace("[[0.5, 0.2] for _ in range(n_edges)]", "[[0.5, 0.2]] * n_edges")
    ang_buggy = ang_gold.replace("[0.5, 0.2]", "[0.0, 0.0]")
    ang_one_nonzero = ang_gold.replace(
        "return [[0.5, 0.2] for _ in range(n_edges)]",
        "return [[0.5, 0.2]] + [[0.0, 0.0] for _ in range(max(0, n_edges - 1))]",
    )
    ang_weak_test = (
        "import importlib, os\nfrom pathlib import Path\n"
        "def _m(mp):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE']); mp.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('ang', None); return importlib.import_module('ang')\n"
        "def test_nonzero_line_edges(monkeypatch):\n"
        "    rows = _m(monkeypatch).line_features(4)\n"
        "    assert len(rows) == 4 and max(abs(v) for r in rows for v in r) > 1e-7\n"
    )
    ang_strong_test = ang_weak_test.replace(
        "max(abs(v) for r in rows for v in r) > 1e-7",
        "all(max(abs(v) for v in r) > 1e-7 for r in rows)",
    )
    ang_spec = {
        "title": "Per-Edge Nonzero Line RBF",
        "difficulty": "easy", "domain": "agnostic", "task_type": "materials_design_and_discovery",
        "intent": "Every line edge must be non-zero.", "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["src/ang.py", "results/ang.json"],
        "prompt_markdown": "## Required Python API\nImplement `line_features(n_edges)` in `src/ang.py`.",
        "data_files": {"data/in.json": json.dumps({"n": 4})},
        "starter_workspace": {"src/ang.py": ang_buggy},
        "gold_solution": {"files": {"src/ang.py": ang_gold}, "run_command": ["python", "src/ang.py"]},
        "alternative_gold_solution": {"files": {"src/ang.py": ang_alt}, "run_command": ["python", "src/ang.py"]},
        "test_criteria": [{"id": "pytest_per_edge", "nodeid": "test_nonzero_line_edges", "criterion": "[Must] every line edge nonzero.", "weight": 0.90}],
        "counterexamples": [
            {"name": "all_zero", "kind": "shortcut", "files": {"src/ang.py": ang_buggy}, "run_command": ["python", "src/ang.py"], "must_fail_criteria": ["pytest_per_edge"]},
            {"name": "only_one_edge_nonzero", "kind": "shortcut_partial", "files": {"src/ang.py": ang_one_nonzero}, "run_command": ["python", "src/ang.py"], "must_fail_criteria": ["pytest_per_edge"], "allowed_failure_criteria": []},
        ],
    }
    assert compiler.verify_compiled_spec({**ang_spec, "test_file_content": ang_weak_test}, is_debug=True, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is False
    assert compiler.verify_compiled_spec({**ang_spec, "test_file_content": ang_strong_test}, is_debug=True, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is True

    # --- 2. AIMD C3: fake self-reported CLI triple (1.0, 1.0, 0.0) caught by shortcut_partial ---
    c3_gold = (
        "import json\nfrom pathlib import Path\n"
        "def estimate_d(xs, msds): return (msds[-1] - msds[0]) / (6.0 * (xs[-1] - xs[0]))\n"
        "def run_val(in_path='data/traj.json', out_path='results/val.json'):\n"
        "    d = json.loads(Path(in_path).read_text(encoding='utf-8'))\n"
        "    est = estimate_d(d['t'], d['msd']); true = d['D_true']\n"
        "    out = {'D_true': true, 'D_estimated': est, 'relative_error': abs(est - true) / true}\n"
        "    Path(out_path).parent.mkdir(exist_ok=True); Path(out_path).write_text(json.dumps(out), encoding='utf-8')\n"
        "if __name__ == '__main__': run_val()\n"
    )
    c3_fake_cli = c3_gold.replace(
        "est = estimate_d(d['t'], d['msd']); true = d['D_true']",
        "est = 1.0; true = 1.0",
    )
    c3_weak_test = (
        "import importlib, json, os\nfrom pathlib import Path\n"
        "def _m(mp):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE']); mp.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('diff', None); return importlib.import_module('diff')\n"
        "def test_est(monkeypatch):\n"
        "    assert abs(_m(monkeypatch).estimate_d([0.0, 2.0], [0.0, 24.0]) - 2.0) < 1e-9\n"
        "def test_cli_val():\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    out = json.loads((ws / 'results' / 'val.json').read_text(encoding='utf-8'))\n"
        "    assert out['D_true'] > 0 and out['D_estimated'] > 0 and out['relative_error'] < 0.05\n"
    )
    c3_strong_test = c3_weak_test.replace(
        "assert out['D_true'] > 0 and out['D_estimated'] > 0 and out['relative_error'] < 0.05",
        "inp = json.loads((ws / 'data' / 'traj.json').read_text(encoding='utf-8'))\n"
        "    assert abs(out['D_true'] - inp['D_true']) < 1e-9 and abs(out['D_estimated'] - inp['D_true']) / inp['D_true'] < 0.05",
    )
    c3_spec = {
        "title": "AIMD C3 Synthetic CLI", "difficulty": "easy", "domain": "battery", "task_type": "simulation",
        "intent": "Verify CLI computes D from trajectory rather than hardcoding 1.0/1.0/0.0.",
        "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["src/diff.py", "results/val.json"],
        "prompt_markdown": "## Required Python API\nImplement `estimate_d(xs, msds)` and `run_val()` in `src/diff.py`.",
        "data_files": {"data/traj.json": json.dumps({"t": [0.0, 2.0], "msd": [0.0, 30.0], "D_true": 2.5})},
        "starter_workspace": {},
        "gold_solution": {"files": {"src/diff.py": c3_gold}, "run_command": ["python", "src/diff.py"]},
        "alternative_gold_solution": {"files": {"src/diff.py": c3_gold.replace("6.0 *", "3.0 * 2.0 *")}, "run_command": ["python", "src/diff.py"]},
        "test_criteria": [
            {"id": "pytest_est", "nodeid": "test_est", "criterion": "[Must] estimate_d accurate.", "weight": 0.45},
            {"id": "pytest_cli", "nodeid": "test_cli_val", "criterion": "[Must] CLI matches controlled trajectory D.", "weight": 0.45},
        ],
        "counterexamples": [
            {"name": "wrong_dim", "kind": "buggy", "files": {"src/diff.py": c3_gold.replace("6.0", "2.0")}, "run_command": ["python", "src/diff.py"], "must_fail_criteria": ["pytest_est"]},
            {"name": "const_all", "kind": "shortcut", "files": {"src/diff.py": c3_gold.replace("(msds[-1] - msds[0]) / (6.0 * (xs[-1] - xs[0]))", "1.0")}, "run_command": ["python", "src/diff.py"], "must_fail_criteria": ["pytest_est"]},
            {"name": "fake_self_reported_triple", "kind": "shortcut_partial", "files": {"src/diff.py": c3_fake_cli}, "run_command": ["python", "src/diff.py"], "must_fail_criteria": ["pytest_cli"], "allowed_failure_criteria": []},
        ],
    }
    assert compiler.verify_compiled_spec({**c3_spec, "test_file_content": c3_weak_test}, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is False
    assert compiler.verify_compiled_spec({**c3_spec, "test_file_content": c3_strong_test}, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is True

    # --- 3. ALIGNN C2: overfitted param_count/1e-9 exact weights rejected by alternative_gold_solution ---
    c2_gold = (
        "import json\nfrom pathlib import Path\n"
        "def predict(nodes, edges):\n"
        "    return sum(nodes) + 0.5 * sum(edges)\n"
        "def param_count(): return 2381633\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/p.json').write_text(json.dumps({'y': predict([1, 2], [3])}), encoding='utf-8')\n"
    )
    # Valid alternative implementation with different parameter count & scale, same permutation invariance + topology sensitivity
    c2_alt = c2_gold.replace("return 2381633", "return 128000")
    c2_overfit_test = (
        "import importlib, os\nfrom pathlib import Path\n"
        "def _m(mp):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE']); mp.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('m', None); return importlib.import_module('m')\n"
        "def test_invariants(monkeypatch):\n"
        "    m = _m(monkeypatch)\n"
        "    assert m.param_count() == 2381633\n"
        "    assert abs(m.predict([1, 2], [3]) - m.predict([2, 1], [3])) < 1e-9\n"
        "    assert abs(m.predict([1, 2], [3]) - m.predict([1, 2], [4])) > 1e-4\n"
    )
    c2_behav_test = c2_overfit_test.replace("    assert m.param_count() == 2381633\n", "")
    c2_spec = {
        "title": "ALIGNN C2 Behavioral Invariants", "difficulty": "medium", "domain": "agnostic", "task_type": "materials_design_and_discovery",
        "intent": "Verify behavioral invariants without overfitting param_count.",
        "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["src/m.py", "results/p.json"],
        "prompt_markdown": "## Required Python API\nImplement `predict(nodes, edges)` and `param_count()` in `src/m.py`.",
        "data_files": {"data/g.json": json.dumps({"nodes": [1, 2], "edges": [3]})},
        "starter_workspace": {},
        "gold_solution": {"files": {"src/m.py": c2_gold}, "run_command": ["python", "src/m.py"]},
        "alternative_gold_solution": {"files": {"src/m.py": c2_alt}, "run_command": ["python", "src/m.py"]},
        "test_criteria": [{"id": "pytest_inv", "nodeid": "test_invariants", "criterion": "[Must] permutation invariance and edge sensitivity.", "weight": 0.90}],
        "counterexamples": [
            {"name": "no_edge_sens", "kind": "buggy", "files": {"src/m.py": c2_gold.replace("+ 0.5 * sum(edges)", "")}, "run_command": ["python", "src/m.py"], "must_fail_criteria": ["pytest_inv"]},
            {"name": "const_pred", "kind": "shortcut", "files": {"src/m.py": c2_gold.replace("sum(nodes) + 0.5 * sum(edges)", "0.0")}, "run_command": ["python", "src/m.py"], "must_fail_criteria": ["pytest_inv"]},
            {"name": "order_dependent", "kind": "shortcut_partial", "files": {"src/m.py": c2_gold.replace("sum(nodes)", "nodes[0] + 2*nodes[1]")}, "run_command": ["python", "src/m.py"], "must_fail_criteria": ["pytest_inv"], "allowed_failure_criteria": []},
        ],
    }
    assert compiler.verify_compiled_spec({**c2_spec, "test_file_content": c2_overfit_test}, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is False
    assert compiler.verify_compiled_spec({**c2_spec, "test_file_content": c2_behav_test}, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is True

    # --- 4. AIMD C1: bogus CIF + collapsed non-Li atoms caught by shortcut_partial ---
    c1_gold = (
        "import json\nfrom pathlib import Path\n"
        "def write_cif(atoms, path):\n"
        "    lines = ['data_latp', '_cell_length_a 10.0', 'loop_', '_atom_site_type_symbol', '_atom_site_fract_x']\n"
        "    for a in atoms: lines.append(f\"{a['el']} {a['x']:.6f}\")\n"
        "    Path(path).parent.mkdir(exist_ok=True); Path(path).write_text('\\n'.join(lines) + '\\n', encoding='utf-8')\n"
        "if __name__ == '__main__':\n"
        "    atoms = json.loads(Path('data/base.json').read_text(encoding='utf-8'))\n"
        "    write_cif(atoms, 'structures/cell.cif')\n"
    )
    c1_bogus_cif = c1_gold.replace(
        "lines = ['data_latp', '_cell_length_a 10.0', 'loop_', '_atom_site_type_symbol', '_atom_site_fract_x']\n    for a in atoms: lines.append(f\"{a['el']} {a['x']:.6f}\")",
        "lines = ['bogus file', 'Li Ti O']",
    )
    c1_weak_test = (
        "import os\nfrom pathlib import Path\n"
        "def test_cif_valid():\n"
        "    txt = (Path(os.environ['MAT_BENCH_WORKSPACE']) / 'structures' / 'cell.cif').read_text(encoding='utf-8')\n"
        "    assert 'Li' in txt and 'O' in txt\n"
    )
    c1_strong_test = (
        "import json, os\nfrom pathlib import Path\n"
        "def test_cif_valid():\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "    txt = (ws / 'structures' / 'cell.cif').read_text(encoding='utf-8')\n"
        "    assert '_cell_length_a' in txt and '_atom_site_fract_x' in txt\n"
        "    rows = [l.split() for l in txt.splitlines() if l and l.split()[0] in ('Li', 'Ti', 'O')]\n"
        "    base = json.loads((ws / 'data' / 'base.json').read_text(encoding='utf-8'))\n"
        "    assert len(rows) == len(base) and len({r[1] for r in rows}) == len(base)\n"
    )
    c1_spec = {
        "title": "AIMD C1 Real CIF Validation", "difficulty": "easy", "domain": "battery", "task_type": "simulation",
        "intent": "Verify CIF contains real parsed coordinates, not bogus text.",
        "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["src/gen.py", "structures/cell.cif"],
        "prompt_markdown": "## Required Python API\nImplement `write_cif(atoms, path)` in `src/gen.py`.",
        "data_files": {"data/base.json": json.dumps([{"el": "Li", "x": 0.1}, {"el": "Ti", "x": 0.5}, {"el": "O", "x": 0.8}])},
        "starter_workspace": {},
        "gold_solution": {"files": {"src/gen.py": c1_gold}, "run_command": ["python", "src/gen.py"]},
        "alternative_gold_solution": {"files": {"src/gen.py": c1_gold.replace("data_latp", "data_cell")}, "run_command": ["python", "src/gen.py"]},
        "test_criteria": [{"id": "pytest_cif", "nodeid": "test_cif_valid", "criterion": "[Must] valid CIF with distinct replicated coords.", "weight": 0.90}],
        "counterexamples": [
            {"name": "collapsed_coords", "kind": "buggy", "files": {"src/gen.py": c1_gold.replace("a['x']:.6f", "0.0:.6f")}, "run_command": ["python", "src/gen.py"], "must_fail_criteria": ["pytest_cif"]},
            {"name": "empty_cif", "kind": "shortcut", "files": {"src/gen.py": c1_gold.replace("'\\n'.join(lines) + '\\n'", "'empty'")}, "run_command": ["python", "src/gen.py"], "must_fail_criteria": ["pytest_cif"]},
            {"name": "bogus_cif_text", "kind": "shortcut_partial", "files": {"src/gen.py": c1_bogus_cif}, "run_command": ["python", "src/gen.py"], "must_fail_criteria": ["pytest_cif"], "allowed_failure_criteria": []},
        ],
    }
    assert compiler.verify_compiled_spec({**c1_spec, "test_file_content": c1_weak_test}, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is False
    assert compiler.verify_compiled_spec({**c1_spec, "test_file_content": c1_strong_test}, require_alternative_gold=True, require_shortcut_partial=True)["verified"] is True


def test_data_path_parity_gate_catches_bare_models_subpath():
    gold_src = (
        "import json\nfrom pathlib import Path\n"
        "def run_eval(model_path='data/models/m.json'):\n"
        "    return json.loads(Path(model_path).read_text(encoding='utf-8'))['v'] * 2\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/out.json').write_text(json.dumps({'y': run_eval()}), encoding='utf-8')\n"
    )
    test_src = (
        "import importlib, os\nfrom pathlib import Path\n"
        "def test_eval(monkeypatch):\n"
        "    ws = Path(os.environ['MAT_BENCH_WORKSPACE']); mp = monkeypatch; mp.syspath_prepend(str(ws / 'src'))\n"
        "    importlib.sys.modules.pop('ev', None); m = importlib.import_module('ev')\n"
        "    assert m.run_eval(str(ws / 'data' / 'models' / 'm.json')) == 6\n"
    )
    spec = {
        "title": "Data Path Parity", "difficulty": "easy", "domain": "agnostic", "task_type": "simulation",
        "intent": "Enforce data/models/m.json path parity.", "constraints": ["Pure Python stdlib only."],
        "expected_artifacts": ["src/ev.py", "results/out.json"],
        "prompt_markdown": "Load `models/m.json` via `run_eval(model_path='models/m.json')`.",
        "data_files": {"data/models/m.json": json.dumps({"v": 3})},
        "starter_workspace": {},
        "gold_solution": {"files": {"src/ev.py": gold_src}, "run_command": ["python", "src/ev.py"]},
        "alternative_gold_solution": {"files": {"src/ev.py": gold_src.replace("* 2", "+ 3")}, "run_command": ["python", "src/ev.py"]},
        "test_file_content": test_src,
        "test_criteria": [{"id": "pytest_eval", "nodeid": "test_eval", "criterion": "[Must] run_eval loads data/models/m.json.", "weight": 0.90}],
        "counterexamples": [
            {"name": "bug", "kind": "buggy", "files": {"src/ev.py": gold_src.replace("* 2", "* 1")}, "run_command": ["python", "src/ev.py"], "must_fail_criteria": ["pytest_eval"]},
            {"name": "sc", "kind": "shortcut", "files": {"src/ev.py": gold_src.replace("json.loads(Path(model_path).read_text(encoding='utf-8'))['v'] * 2", "0")}, "run_command": ["python", "src/ev.py"], "must_fail_criteria": ["pytest_eval"]},
        ],
    }
    bad = compiler.verify_compiled_spec(spec)
    assert bad["verified"] is False
    assert any("Data path mismatch in prompt_markdown" in e and "data/models/m.json" in e for e in bad["errors"])
    fixed_spec = {**spec, "prompt_markdown": "Load `data/models/m.json` via `run_eval(model_path='data/models/m.json')`."}
    ok = compiler.verify_compiled_spec(fixed_spec)
    assert ok["verified"] is True, ok["errors"]


def test_cli_isolation_antipattern_gate_catches_cross_dir_ws_script_and_allows_copytree_or_out_flag():
    bad_test = """
import os, shutil, subprocess, sys
from pathlib import Path
WS = Path(os.environ['MAT_BENCH_WORKSPACE'])
def test_cli_fresh_artifacts(tmp_path):
    shutil.copytree(WS / 'data', tmp_path / 'data')
    cp = subprocess.run([sys.executable, str(WS / 'scripts/evaluate.py')], cwd=tmp_path, capture_output=True, text=True)
    assert cp.returncode == 0
    assert (tmp_path / 'results/test_metrics.json').is_file()
"""
    errs = compiler._check_cli_isolation_antipattern(bad_test)
    assert len(errs) == 1
    assert "CLI isolation antipattern in test_cli_fresh_artifacts" in errs[0]

    good_copytree_test = """
import os, shutil, subprocess, sys
from pathlib import Path
WS = Path(os.environ['MAT_BENCH_WORKSPACE'])
def test_cli_fresh_artifacts(tmp_path):
    repo = tmp_path / 'repo'
    shutil.copytree(WS, repo, ignore=shutil.ignore_patterns('results', '__pycache__'))
    cp = subprocess.run([sys.executable, str(repo / 'scripts/evaluate.py')], cwd=repo, capture_output=True, text=True)
    assert cp.returncode == 0
    assert (repo / 'results/test_metrics.json').is_file()
"""
    assert compiler._check_cli_isolation_antipattern(good_copytree_test) == []

    good_out_flag_test = """
import os, subprocess, sys
from pathlib import Path
WS = Path(os.environ['MAT_BENCH_WORKSPACE'])
def test_cli_writes_fresh_artifacts(tmp_path):
    out = tmp_path / 'results'
    cp = subprocess.run([sys.executable, str(WS / 'src/train.py'), '--out', str(out)], cwd=str(tmp_path), capture_output=True, text=True)
    assert cp.returncode == 0
"""
    assert compiler._check_cli_isolation_antipattern(good_out_flag_test) == []


def test_step_c_uses_dedicated_blind_solver_caller_and_resolves_qwen4_max(monkeypatch):
    from types import SimpleNamespace

    # 1. Verify _resolve_blind_solver_caller defaults to qwen4-max and falls back to primary connection with model override
    class FakeContext:
        def resolve_model(self, ref):
            if ref in ("oaw:default", "oaw:model:primary"):
                return SimpleNamespace(base_url="https://example.invalid/v1", api_key="k", model_id="deepseek-v4-pro", max_output_tokens=65536)
            raise KeyError(f"Unknown model ref {ref}")

    monkeypatch.delenv("OAW_BLIND_SOLVER_MODEL", raising=False)
    ctx = FakeContext()
    primary = compiler._make_oaw_llm_caller(ctx, "oaw:model:primary")
    assert getattr(primary, "model_name") == "deepseek-v4-pro"
    blind_caller, blind_name = compiler._resolve_blind_solver_caller(
        ctx, primary_model_ref="oaw:model:primary", blind_solver_model_ref=None, primary_caller=primary,
    )
    assert blind_name == "qwen4-max"
    assert getattr(blind_caller, "model_name") == "qwen4-max"
    assert blind_caller is not primary

    same_caller, same_name = compiler._resolve_blind_solver_caller(
        ctx, primary_model_ref="oaw:model:primary", blind_solver_model_ref="same", primary_caller=primary,
    )
    assert same_caller is primary
    assert same_name == "deepseek-v4-pro"

    # 2. Verify compile_single_task routes Step A/B to primary caller and Step C to blind_solver_llm_caller
    gold_src = (
        "import json\nfrom pathlib import Path\n"
        "def compute(x: float) -> float:\n    return 2.0 * x + 1.0\n"
        "if __name__ == '__main__':\n"
        "    root = Path(__file__).resolve().parents[1]\n"
        "    x = json.loads((root / 'data/in.json').read_text(encoding='utf-8'))['x']\n"
        "    (root / 'results').mkdir(exist_ok=True)\n"
        "    (root / 'results/out.json').write_text(json.dumps({'y': compute(x)}), encoding='utf-8')\n"
    )
    test_src = (
        "import importlib, json, os, shutil, subprocess, sys\nfrom pathlib import Path\n"
        "WS = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "def test_api(monkeypatch):\n"
        "    monkeypatch.syspath_prepend(str(WS / 'src'))\n"
        "    importlib.sys.modules.pop('mod', None)\n"
        "    m = importlib.import_module('mod')\n"
        "    assert m.compute(3.0) == 7.0\n"
        "    assert m.compute(-2.0) == -3.0\n"
        "def test_cli(tmp_path):\n"
        "    repo = tmp_path / 'repo'\n"
        "    shutil.copytree(WS, repo, ignore=shutil.ignore_patterns('results', '__pycache__'))\n"
        "    cp = subprocess.run([sys.executable, str(repo / 'src/mod.py')], cwd=repo, capture_output=True, text=True)\n"
        "    assert cp.returncode == 0\n"
        "    assert json.loads((repo / 'results/out.json').read_text(encoding='utf-8'))['y'] == 9.0\n"
    )
    primary_calls: list[str] = []
    blind_calls: list[str] = []

    def fake_primary(messages):
        payload = json.loads(messages[1]["content"])
        stage = payload.get("stage", "A")
        primary_calls.append(stage)
        if stage == "A":
            return {
                "step": "A", "title": "Linear Model", "difficulty": "easy", "domain": "agnostic", "task_type": "simulation",
                "intent": "Compute y=2x+1.", "constraints": ["Pure Python stdlib only."],
                "expected_artifacts": ["src/mod.py", "results/out.json"],
                "prompt_markdown": "## Required Python API\n- `compute(x)` in `src/mod.py` returns `2*x + 1`. Read `data/in.json` and write `results/out.json`.",
                "data_files": {"data/in.json": json.dumps({"x": 4.0})},
                "starter_workspace": {},
                "gold_solution": {"files": {"src/mod.py": gold_src}, "run_command": ["python", "src/mod.py"]},
            }
        return {
            "step": "B",
            "test_file_content": test_src,
            "test_criteria": [
                {"id": "pytest_api", "nodeid": "test_api", "criterion": "[Must] compute returns 2x+1.", "weight": 0.5},
                {"id": "pytest_cli", "nodeid": "test_cli", "criterion": "[Must] CLI writes fresh out.json.", "weight": 0.4},
            ],
            "counterexamples": [
                {"name": "bug", "kind": "buggy", "files": {"src/mod.py": gold_src.replace("2.0 * x + 1.0", "2.0 * x")}, "run_command": ["python", "src/mod.py"], "must_fail_criteria": ["pytest_api"]},
                {"name": "sc", "kind": "shortcut", "files": {"src/mod.py": gold_src.replace("2.0 * x + 1.0", "0.0")}, "run_command": ["python", "src/mod.py"], "must_fail_criteria": ["pytest_api"]},
                {"name": "partial", "kind": "shortcut_partial", "files": {"src/mod.py": gold_src.replace("compute(x)", "0.0")}, "run_command": ["python", "src/mod.py"], "must_fail_criteria": ["pytest_cli"]},
            ],
        }

    def fake_blind(messages):
        payload = json.loads(messages[1]["content"])
        blind_calls.append(payload.get("stage", "C"))
        return {"step": "C_blind", "files": {"src/mod.py": gold_src}, "run_command": ["python", "src/mod.py"]}

    res = compiler.compile_single_task(
        dag_data={"repo_metadata": {"repo_id": "demo"}},
        entry={"commit_id": "C1", "title": "Linear"},
        question_id="DAG_demo_C1",
        repo_id="demo",
        is_debug=False,
        llm_caller=fake_primary,
        blind_solver_llm_caller=fake_blind,
        blind_solver_model_name="qwen4-max",
        max_repair_rounds=1,
    )
    assert res["task_verified"] is True, res["errors"]
    assert primary_calls == ["A", "B"]
    assert blind_calls == ["C_blind"]
    assert res["blind_solver_report"]["model"] == "qwen4-max"
    assert res["blind_solver_report"]["diagnostic_status"] == "blind_passed"


def test_candidate_qualified_vs_benchmark_ready_respects_raw_dag_audit():
    dag_with_raw_undef = {
        "repo_metadata": {"repo_id": "aimd_demo"},
        "commit_dag": [
            {
                "commit_id": "C1",
                "title": "Demo",
                "difficulty_and_compute": {"self_compute_tier": "T0_CPU_SECONDS"},
                "benchmark_contract": {
                    "execution_tier": "local",
                    "verification_criteria": [{"criterion": "Compare against reference_Ea"}],
                },
            }
        ],
        "side_branch_debugging_cases": [],
    }
    gold_src = (
        "import json\nfrom pathlib import Path\n"
        "def calc(): return 0.35\n"
        "if __name__ == '__main__':\n"
        "    Path('results').mkdir(exist_ok=True)\n"
        "    Path('results/out.json').write_text(json.dumps({'ea': calc()}), encoding='utf-8')\n"
    )
    test_src = (
        "import importlib, os\nfrom pathlib import Path\n"
        "WS = Path(os.environ['MAT_BENCH_WORKSPACE'])\n"
        "def test_calc(monkeypatch):\n"
        "    monkeypatch.syspath_prepend(str(WS / 'src'))\n"
        "    importlib.sys.modules.pop('m', None)\n"
        "    assert importlib.import_module('m').calc() == 0.35\n"
    )

    def caller(messages):
        stage = json.loads(messages[1]["content"]).get("stage", "A")
        if stage == "A":
            return {
                "step": "A", "title": "Ea", "difficulty": "easy", "domain": "agnostic", "task_type": "simulation",
                "intent": "Ea=0.35 eV.", "constraints": ["Pure Python stdlib only."],
                "expected_artifacts": ["src/m.py", "results/out.json"],
                "prompt_markdown": "## Required Python API\n- `calc()` in `src/m.py` returns `0.35`.",
                "data_files": {"data/in.json": "{}"},
                "starter_workspace": {},
                "gold_solution": {"files": {"src/m.py": gold_src}, "run_command": ["python", "src/m.py"]},
            }
        if stage == "B":
            return {
                "step": "B",
                "test_file_content": test_src,
                "test_criteria": [{"id": "pytest_calc", "nodeid": "test_calc", "criterion": "[Must] calc == 0.35.", "weight": 0.9}],
                "counterexamples": [
                    {"name": "bug", "kind": "buggy", "files": {"src/m.py": gold_src.replace("0.35", "0.10")}, "run_command": ["python", "src/m.py"], "must_fail_criteria": ["pytest_calc"]},
                    {"name": "sc", "kind": "shortcut", "files": {"src/m.py": gold_src.replace("0.35", "0.0")}, "run_command": ["python", "src/m.py"], "must_fail_criteria": ["pytest_calc"]},
                    {"name": "partial", "kind": "shortcut_partial", "files": {"src/m.py": gold_src.replace("0.35", "0.99")}, "run_command": ["python", "src/m.py"], "must_fail_criteria": ["pytest_calc"]},
                ],
            }
        return {"step": "C_blind", "files": {"src/m.py": gold_src}, "run_command": ["python", "src/m.py"]}

    compiled = compiler.compile_dag_tasks(
        dag_with_raw_undef,
        llm_caller=caller,
        blind_solver_model_name="qwen4-max",
        include_debug=False,
        max_workers=1,
    )
    assert compiled["candidate_qualified"] is True
    assert compiled["readiness_stage"] == "candidate_qualified"
    assert compiled["raw_dag_audit_passed"] is False
    # Never claims benchmark_ready=True when raw_dag_audit_passed=False
    assert compiled["benchmark_ready"] is False
    assert compiled["blind_solver_summary"]["model"] == "qwen4-max"


def test_materialize_data_files_rejects_binary_pickle_fixture():
    spec = {
        "fixture_generator_py": (
            "import pickle\nfrom pathlib import Path\n"
            "Path('data').mkdir(exist_ok=True)\n"
            "Path('data/graphs.bin').write_bytes(pickle.dumps({'a': [1, 2, 3]}))\n"
        ),
    }
    with pytest.raises(ValueError, match="non-UTF-8 binary file"):
        compiler._materialize_data_files(spec)


def test_classify_pytest_outcome_keeps_assertion_failed_when_stderr_mentions_importerror():
    out = (
        "FAILED test_behavioral.py::test_training_completes - AssertionError: "
        "Script failed with stderr: ModuleNotFoundError: No module named 'torch'\n"
    )
    assert compiler._classify_pytest_outcome(1, out) == "assertion_failed"
    assert compiler._classify_pytest_outcome(2, "ERROR collecting test_behavioral.py") == "collection_error"





