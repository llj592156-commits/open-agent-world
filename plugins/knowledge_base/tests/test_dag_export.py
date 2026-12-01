import base64
import io
import zipfile

from mkb.spaces.dag_mab import TIERS

from oaw_knowledge_base import dag_export


def _dag():
    invariant = {"deterministic_rule": "The cell remains charge neutral."}
    return {
        "repo_metadata": {"repo_id": "Repo / Conductors"},
        "global_objective_mode3": {
            "initial_state_C0": {
                "problem_statement_md": {
                    "title": "Ion transport",
                    "scientific_objective": "Measure diffusivity.",
                    "target_materials_and_states": ["Cubic LLZO"],
                    "mandatory_global_protocols": ["Use NVT."],
                    "workspace_and_io_conventions": ["Write files to results/."],
                    "explicit_implementation_freedom": ["Choose the cell size."],
                    "end_to_end_acceptance_criteria": ["Final target"],
                }
            },
            "end_to_end_acceptance_criteria": ["Final target"],
        },
        "commit_dag": [
            {
                "commit_id": f"C{index}",
                "commit_role": role,
                "difficulty_and_compute": {
                    "cumulative_compute_tier_from_C0": tier,
                    "self_compute_tier": TIERS[0],
                    "cognitive_level": f"L{index}",
                },
                "issue": {"title": "Measure ion transport", "agent_prompt": f"Complete C{index}."},
                "expected_commit_artifacts": ["results/output.json"],
                "verification_assertions": {
                    "tier2_physical_invariants_PASS_TO_PASS": [invariant],
                    "tier3_scientific_targets_FAIL_TO_PASS": [
                        {"metric": "Diffusivity", "tolerance_or_rule": "Within 5%."}
                    ],
                    "tier1_syntax_and_convergence": ["The JSON summary parses."],
                },
            }
            for index, (role, tier) in enumerate(
                zip(
                    ("data_analysis", "structure_generation", "production_simulation"),
                    (TIERS[0], TIERS[1], TIERS[4]),
                ),
                start=1,
            )
        ],
        "side_branch_debugging_cases": [],
    }


class _Projections:
    def require(self, projection_id):
        assert projection_id == "projection-1"
        return {"status": "completed", "data": _dag()}


class _KB:
    oaw_projections = _Projections()


class _Context:
    node_id = "card-1"
    storage_path = "unused"


def test_dag_exports_are_downloadable_and_keep_hidden_tests(monkeypatch):
    monkeypatch.setattr(dag_export, "_client", lambda context: _KB())
    context = _Context()

    audit = dag_export.dag_audit(context, {"projection_id": "projection-1"})["audit"]
    assert audit["all_passed"] is True

    html = dag_export.export_dag_html(context, {"projection_id": "projection-1"})
    html_text = base64.b64decode(html["content_base64"]).decode("utf-8")
    assert "Research-as-Repo DAG Explorer" in html_text
    assert html["filename"] == "Repo_Conductors_dag_explorer.html"

    export = dag_export.export_dag_mab(
        context,
        {
            "projection_id": "projection-1",
            "max_tier": TIERS[1],
            "include_debug": True,
        },
    )
    archive = zipfile.ZipFile(io.BytesIO(base64.b64decode(export["content_base64"])))
    names = set(archive.namelist())
    assert any(name.endswith("/question.yaml") for name in names)
    assert any(name.endswith("/tests/test_dag_checks.py") for name in names)
    assert export["summary"]["exported_ids"]
