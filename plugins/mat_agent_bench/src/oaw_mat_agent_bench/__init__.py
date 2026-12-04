"""MatAgentBench card and its graph-scoped Agent tools."""

from importlib.resources import files
from typing import Literal

from open_agent_world.plugin_api import (
    CapabilityDefinition, CapabilityGrantDefinition, NodeResourceAction,
    NodeTypeDefinition, PackDefinition, PluginAsset, PluginDescriptor, RelationshipDefinition,
)
from pydantic import BaseModel, ConfigDict, Field

from . import engine
from .lifecycle import BenchLifecycle

PLUGIN_ID = "mat.agent_bench"
ACCENT = "#58ab98"


class BenchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["available", "error"] = "available"
    description: str = ""
    source_id: str = ""
    schema_id: str = ""
    judge_model: str = ""
    judge_base_url: str = ""
    judge_api_key: str = Field(default="", description="Name of the OAW secret for the judge API key")


class MatAgentBenchPlugin:
    descriptor = PluginDescriptor(
        id=PLUGIN_ID, version="0.1.0", plugin_api_version="1.27",
        name="MatAgentBench", description="Host benchmark questions and grade Agent submissions.",
    )

    def register(self, registration):
        registration.register_asset(PluginAsset(
            id="bench", media_type="image/svg+xml",
            content=files(__package__).joinpath("assets/bench.svg").read_bytes(),
        ))
        actions = {
            handler.__name__: NodeResourceAction(handler)
            for handler in (
                engine.overview, engine.export_prompt, engine.export_data_files,
                engine.import_task_pack, engine.delete_question, engine.delete_run,
            )
        }
        grants = []
        for handler, model, name, description in (
            (engine.list_questions, engine.Request, "mab_list_questions",
             "List all hosted benchmark question IDs, titles, categories, difficulties, and check counts."),
            (engine.get_question, engine.QuestionRequest, "mab_get_question",
             "Read the public prompt, constraints and expected artifacts for a hosted question ID."),
            (engine.submit_and_grade, engine.SubmitSolution, "mab_submit_solution",
             "Submit your answer and optional workspace files for immediate grading on the connected benchmark."),
            (engine.list_runs, engine.ListRuns, "mab_list_runs",
             "List recent graded runs, optionally filtered by question ID."),
            (engine.get_run, engine.RunRequest, "mab_get_run",
             "Read a graded run and its per-criterion results."),
            (engine.leaderboard, engine.Request, "mab_leaderboard",
             "Read scores grouped by agent and model for the connected benchmark."),
        ):
            action = handler.__name__
            kind = f"{PLUGIN_ID}.{action}"

            async def invoke(context, capability, arguments, action=action):
                return await context.node_resource_action(capability, action, arguments)

            registration.register_capability(CapabilityDefinition(
                kind=kind, tool_name=name, description=description, input_schema=model.model_json_schema(),
            ), invoke)
            actions[action] = NodeResourceAction(handler, capability_kind=kind)
            grants.append(CapabilityGrantDefinition(kind))
        registration.register_node_type(NodeTypeDefinition(
            id=PLUGIN_ID, label="MatAgentBench", description="Benchmark questions, grading and leaderboard",
            icon="flask-conical", icon_asset="bench", color=ACCENT,
            deck_id="research", deck_label="Research", deck_icon="flask-conical",
            default_name="MatAgentBench", default_size=(340, 240), default_status="available",
            statuses=frozenset({"available", "error"}), config_model=BenchConfig,
            lifecycle=BenchLifecycle(), resource_actions=actions,
            template_remap_config=lambda config, mapping: {**config, "source_id": mapping.get(config.get("source_id"), "")},
            deletion_warning="Deleting this card permanently removes its questions, runs, and workspaces.",
            frontend={"preview": "preview", "body": "workspace", "workspace": "workspace"},
            surfaces={"preview": True, "inspector": True, "workspace": True},
        ))
        registration.register_relationship(RelationshipDefinition(
            id=f"{PLUGIN_ID}.blind_evaluate", label="Blind Benchmark (Recommended)", short_label="Blind Bench",
            description="Stage input data into the Agent's Sandbox and send pure task prompts with zero mab_* tools exposed.",
            source_traits=frozenset({"core.agent"}), target_types=frozenset({PLUGIN_ID}),
            capabilities=(),
        ))
        registration.register_relationship(RelationshipDefinition(
            id=f"{PLUGIN_ID}.evaluate", label="Tool-Assisted Benchmark", short_label="Benchmark",
            description="Grant mab_* tools so the Agent can read questions and submit solutions directly.",
            source_traits=frozenset({"core.agent"}), target_types=frozenset({PLUGIN_ID}),
            capabilities=tuple(grants),
        ))
        registration.register_relationship(RelationshipDefinition(
            id=f"{PLUGIN_ID}.knowledge_source", label="Knowledge Base Task Packs", short_label="task packs",
            description="Read Research-as-Repo DAG task packs from a connected Knowledge Base card for one-click import.",
            source_types=frozenset({PLUGIN_ID}), target_types=frozenset({"knowledge.base"}),
            data_read=True, templateable=True,
        ))
        registration.register_pack(PackDefinition(
            id=f"{PLUGIN_ID}.default", name="MatAgentBench",
            description="Host benchmark questions and grade Agent submissions.",
            cards=(PLUGIN_ID,), accent_color=ACCENT,
        ))


def create_plugin():
    return MatAgentBenchPlugin()
