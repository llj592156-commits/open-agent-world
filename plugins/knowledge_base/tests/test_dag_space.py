import json

import pytest
from jsonschema import Draft202012Validator

from oaw_knowledge_base.dag_space import (
    DAG_SPACE_NAME,
    assemble_dag_projection,
    build_dag_commit_messages,
    build_dag_debug_messages,
    build_dag_stage1_messages,
    dag_space,
    is_dag_space,
    parse_dag_commit,
    parse_dag_debug,
    parse_dag_stage1,
)


def test_research_dag_space_is_valid_json_schema_with_required_blocks():
    space = dag_space()
    definition = space["definition"]
    Draft202012Validator.check_schema(definition)
    assert space["kind"] == "table"
    assert space["name"] == "research_as_repo_dag"
    assert set(definition["required"]) == {
        "repo_metadata",
        "global_objective_mode3",
        "commit_dag",
        "side_branch_debugging_cases",
        "multi_horizon_eval_config",
        "software_engineering_translation_guide",
    }
    assert "OAW Projection Contract" in space["system_prompt"]
    assert definition["properties"]["commit_dag"]["minItems"] == 4
    assert definition["properties"]["commit_dag"]["maxItems"] == 6
    assert definition["properties"]["side_branch_debugging_cases"]["minItems"] == 1
    assert definition["properties"]["side_branch_debugging_cases"]["maxItems"] == 2
    commit = definition["properties"]["commit_dag"]["items"]
    assert commit["type"] == "object"
    assert "parent_commits" in commit["required"]
    assert commit["properties"]["parent_commits"]["type"] == "array"
    assert commit["properties"]["issue"]["properties"]["agent_prompt"]["type"] == "string"



@pytest.fixture
def dag_example():
    light, heavy = "T0_CPU_SECONDS", "T2_WORKSTATION_HOURS"
    skeleton = {
        "repo_metadata": {
            "repo_id": "silicon-relaxation",
            "paper_title": "Relaxing diamond silicon",
            "domain_tags": ["DFT"],
            "exact_software_stack": ["VASP", "Python"],
            "public_external_assets": [],
            "missing_from_paper": ["Execution time"],
            "repo_compute_summary": {
                "overall_full_reproduction_tier": heavy,
                "compute_ranked_commit_buckets": {
                    "immediately_runnable_T0_T1": ["C1", "C2"],
                    "workstation_scale_T2": ["C3", "C4"],
                    "hpc_required_T3_T4": [],
                },
                "filtering_notes": "Input validation and analysis implementation run on a CPU.",
            },
        },
        "global_objective_mode3": {
            "initial_state_C0": {
                "description": "Read the design doc to start.",
                "files": ["docs/problem_statement.md"],
                "problem_statement_md": {
                    "title": "Silicon cell relaxation",
                    "scientific_objective": "Determine the equilibrium lattice parameter.",
                    "target_materials_and_states": ["Diamond silicon"],
                    "mandatory_global_protocols": ["VASP PAW-PBE"],
                    "workspace_and_io_conventions": ["Write lattice parameters in angstrom to results/."],
                    "explicit_implementation_freedom": ["Choose a crystal builder."],
                },
            },
            "end_to_end_acceptance_criteria": ["Agree with the reported equilibrium lattice parameter."],
        },
        "multi_horizon_eval_config": {
            "mode1_atomic_issues": {
                "lightweight_T0_T1_subset": ["C1", "C2"],
                "full_commit_list": ["C1", "C2", "C3", "C4"],
            },
            "mode2_progressive_sequence": {
                "ordered_dag_paths": [{
                    "path_name": "full_reproduction", "max_compute_tier": heavy,
                    "ordered_issues": ["ISSUE-01", "ISSUE-02", "ISSUE-03", "ISSUE-04"],
                }],
                "cumulative_regression_checks": ["Retain validated VASP inputs."],
                "soft_landing_policy": "Restore the verified snapshot after a failed issue.",
            },
            "mode3_fullstack_readiness": {
                "required_compute_tier": heavy,
                "estimated_wall_clock_budget": "Two workstation hours",
                "required_evidence_checklist": ["VASP output and fitted lattice parameter"],
            },
        },
        "software_engineering_translation_guide": "Treat the specification as a design doc and use commits as test gates.",
    }
    plans = [
        ("C1", ["C0"], "simulation_setup_validation", "Prepare VASP inputs", light, light, "inputs/POSCAR"),
        ("C2", ["C0"], "analytical_modeling", "Implement the lattice fit", light, light, "src/lattice_fit.py"),
        ("C3", ["C1"], "production_simulation", "Relax silicon with VASP", heavy, heavy, "results/OUTCAR"),
        ("C4", ["C2", "C3"], "data_analysis", "Fit the relaxation outputs", light, heavy, "results/lattice.json"),
    ]
    skeleton["planned_commits"] = [
        {
            "commit_id": commit_id, "parent_commits": parents, "commit_role": role, "milestone_title": title,
            "self_compute_tier": self_tier, "cumulative_compute_tier_from_C0": cumulative_tier,
            "brief_scope": title, "expected_commit_artifacts": [artifact],
        }
        for commit_id, parents, role, title, self_tier, cumulative_tier, artifact in plans
    ]
    skeleton["planned_debug_cases"] = [{
        "branch_name": "debug/cell-scaling", "branched_from_commit": "C1",
        "self_compute_tier": light, "brief_flaw": "The POSCAR scale factor is applied twice.",
    }]
    commits = []
    artifacts = {item["commit_id"]: item["expected_commit_artifacts"] for item in skeleton["planned_commits"]}
    artifacts["C0"] = ["docs/problem_statement.md"]
    for index, (commit_id, parents, role, title, self_tier, cumulative_tier, artifact) in enumerate(plans, 1):
        commits.append({
            "commit_id": commit_id, "parent_commits": parents, "commit_role": role, "milestone_title": title,
            "paper_provenance": "Methods, section 2",
            "difficulty_and_compute": {
                "self_compute_tier": self_tier, "cumulative_compute_tier_from_C0": cumulative_tier,
                "cognitive_level": "L2", "workflow_topology": "linear_multi_step",
                "expert_time_estimate": "0.5-4h", "estimated_compute_resource": self_tier,
                "blocking_heavy_ancestors": [], "standalone_runnable_from_C0_under_T1": cumulative_tier == light,
            },
            "base_commit_snapshot": {
                "inherited_from_parents": [path for parent in parents for path in artifacts[parent]],
                "hidden_from_agent": ["original paper"],
            },
            "issue": {
                "issue_id": f"ISSUE-{index:02}", "title": title, "agent_prompt": f"{title} and save {artifact}.",
                "specification_boundary": {
                    "must_specify_protocol": ["Use VASP PAW-PBE for relaxation."],
                    "leave_open_implementation": ["Choose a crystal builder."],
                    "output_interface_contract": [artifact],
                },
            },
            "know_do_pair": {
                "know_probe_question": "What does a lattice parameter measure?",
                "know_probe_reference_answer": "The length of a unit-cell edge.",
                "expected_gap_hypothesis": "The agent can describe the unit cell but misread POSCAR scaling.",
            },
            "expected_commit_artifacts": [artifact],
            "verification_assertions": {
                "tier1_syntax_and_convergence": [],
                "tier2_physical_invariants_PASS_TO_PASS": [],
                "tier3_scientific_targets_FAIL_TO_PASS": [],
            },
        })
    debug = {
        "branch_name": "debug/cell-scaling", "branched_from_commit": "C1", "self_compute_tier": light,
        "injected_scientific_flaw": "The POSCAR scale factor is applied twice.",
        "agent_prompt": "Reading inputs/POSCAR produces a cell with the wrong volume.",
        "root_cause_explanation": "The reader applies the scale factor twice.",
        "fix_verification_FAIL_TO_PASS": ["Parse inputs/POSCAR and compare its volume in cubic angstrom to the cell determinant."],
    }
    return skeleton, commits, [debug]


def test_build_dag_stage1_messages_requests_the_blueprint_and_preserves_real_workflows():
    prompt = {"space": dag_space()}
    assert is_dag_space(prompt)
    assert not is_dag_space({"space": {"name": "Knowledge graph"}})
    messages = build_dag_stage1_messages(prompt, markdown="Paper methods\n\nSupplement")
    system, user = messages
    assert (system["role"], user["role"]) == ("system", "user")
    assert user["content"].endswith("Paper methods\n\nSupplement")
    for instruction in ("Blueprint & Skeleton", "toy synthetic scripts", "VASP", "LAMMPS", "DFT",
                        "GNN training", "T2-T4", "T0/T1", "Zero phantom C0 files",
                        "zero paper-number leakage", "No raw LaTeX backslashes"):
        assert instruction in system["content"]
    schema = json.loads(system["content"].split("JSON Schema:\n", 1)[1])
    assert set(schema["required"]) == {
        "repo_metadata", "global_objective_mode3", "multi_horizon_eval_config",
        "software_engineering_translation_guide", "planned_commits", "planned_debug_cases",
    }


def test_parse_dag_stage1_unwraps_blueprint(dag_example):
    skeleton, _, _ = dag_example
    assert parse_dag_stage1({"data": skeleton}) == skeleton


@pytest.mark.parametrize("invalid_blocks", [
    {"repo_metadata": None},
    {"planned_commits": []},
    {"planned_commits": [{}] * 9},
    {"planned_commits": ["C1"]},
    {"planned_debug_cases": {}},
    {"planned_debug_cases": ["debug/cell-scaling"]},
])
def test_parse_dag_stage1_rejects_invalid_structure(dag_example, invalid_blocks):
    skeleton, _, _ = dag_example
    with pytest.raises(ValueError):
        parse_dag_stage1({**skeleton, **invalid_blocks})


def test_build_dag_commit_messages_uses_item_schema_and_completed_parent_artifacts(dag_example):
    skeleton, commits, _ = dag_example
    space = dag_space()
    stub = skeleton["planned_commits"][-1]
    completed = [*commits[:2], {**commits[2], "expected_commit_artifacts": ["results/silicon/OUTCAR"]}]
    system, user = build_dag_commit_messages(
        {"space": space}, markdown="VASP relaxation methods", skeleton=skeleton,
        commit_stub=stub, completed_commits=completed,
    )
    assert json.loads(system["content"].split("JSON Schema:\n", 1)[1]) == space["definition"]["properties"]["commit_dag"]["items"]
    assert "150-250 word" in system["content"]
    context_text, markdown = user["content"].split("\n\nOriginal paper Markdown (source evidence only):\n")
    context = json.loads(context_text.removeprefix("DAG context:\n"))
    assert markdown == "VASP relaxation methods"
    assert context == {
        "repo_metadata": skeleton["repo_metadata"],
        "initial_state_C0": skeleton["global_objective_mode3"]["initial_state_C0"],
        "planned_commits": skeleton["planned_commits"],
        "completed_parent_artifacts": {"C2": completed[1]["expected_commit_artifacts"],
                                       "C3": completed[2]["expected_commit_artifacts"]},
        "target_commit": stub,
    }


@pytest.mark.parametrize("with_completed_parent", [False, True])
def test_build_dag_commit_messages_falls_back_to_planned_parent_artifacts(dag_example, with_completed_parent):
    skeleton, commits, _ = dag_example
    stub = skeleton["planned_commits"][-1]
    actual_artifacts = ["results/silicon/OUTCAR"]
    completed = [{**commits[2], "expected_commit_artifacts": actual_artifacts}] if with_completed_parent else []

    _, user = build_dag_commit_messages(
        {"space": dag_space()}, markdown="VASP relaxation methods", skeleton=skeleton,
        commit_stub=stub, completed_commits=completed,
    )

    context_text, _ = user["content"].split("\n\nOriginal paper Markdown (source evidence only):\n")
    context = json.loads(context_text.removeprefix("DAG context:\n"))
    assert context["completed_parent_artifacts"] == {
        "C2": ["src/lattice_fit.py"],
        "C3": actual_artifacts if with_completed_parent else ["results/OUTCAR"],
    }


def test_parse_dag_commit_unwraps_and_checks_the_expected_commit(dag_example):
    _, commits, _ = dag_example
    commit = commits[0]
    assert parse_dag_commit({"data": {"commit": commit}}, expected_commit_id="C1") == commit
    with pytest.raises(ValueError, match="expected commit_id C2"):
        parse_dag_commit(commit, expected_commit_id="C2")
    with pytest.raises(ValueError, match="verification_assertions"):
        parse_dag_commit({key: value for key, value in commit.items() if key != "verification_assertions"})


def test_build_dag_debug_messages_uses_item_schema_and_full_parent_commit(dag_example):
    skeleton, commits, _ = dag_example
    space = dag_space()
    stub = skeleton["planned_debug_cases"][0]
    system, user = build_dag_debug_messages(
        {"space": space}, markdown="Cell scaling methods", skeleton=skeleton,
        debug_stub=stub, completed_commits=commits,
    )
    assert json.loads(system["content"].split("JSON Schema:\n", 1)[1]) == space["definition"]["properties"]["side_branch_debugging_cases"]["items"]
    for instruction in ("120-180 word", "symptom-only", "zero root-cause leakage", "fix_verification_FAIL_TO_PASS"):
        assert instruction in system["content"]
    context_text, markdown = user["content"].split("\n\nOriginal paper Markdown (source evidence only):\n")
    context = json.loads(context_text.removeprefix("DAG context:\n"))
    assert markdown == "Cell scaling methods"
    assert context["parent_commit"] == commits[0]
    assert context["target_debug_case"] == stub


def test_parse_dag_debug_unwraps_and_checks_required_fields(dag_example):
    _, _, (debug,) = dag_example
    assert parse_dag_debug({"data": {"debug_case": debug}}) == debug
    with pytest.raises(ValueError, match="root_cause_explanation"):
        parse_dag_debug({key: value for key, value in debug.items() if key != "root_cause_explanation"})


def test_assemble_dag_projection_validates_against_the_builtin_schema(dag_example):
    skeleton, commits, debug_cases = dag_example
    schema = dag_space()["definition"]
    projection = assemble_dag_projection(skeleton, commits, debug_cases)
    Draft202012Validator(schema).validate(projection)
    assert "planned_commits" not in projection and "planned_debug_cases" not in projection
    assert projection["commit_dag"] == commits
    assert projection["side_branch_debugging_cases"] == debug_cases
