"""Create and remove native card storage with OAW lifecycle transactions."""

from asyncio import to_thread
from importlib import import_module
from pathlib import Path
from shutil import rmtree

from open_agent_world.plugin_api import ConflictError, NodeLifecycleHandler, NodeLifecycleTransaction

from . import store

QUESTION_BANK = "question_bank"
WORKSPACES = "workspaces"


def hosted_question_ids(directory: Path) -> list[str]:
    # Imports validate each question and publish it under its ID.
    return sorted(path.parent.name for path in (directory / QUESTION_BANK).glob("*/question.yaml") if path.is_file())


def initialize(directory: Path, config: dict) -> None:
    (directory / QUESTION_BANK).mkdir()
    (directory / WORKSPACES).mkdir()
    store.initialize(directory)
    store.set_judge_config(directory, config)


class CreateBench(NodeLifecycleTransaction):
    def __init__(self, directory: Path, config: dict):
        self.directory = directory
        self.config = config
        self.created = False

    async def commit(self):
        if self.created:
            return
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.mkdir()
        except FileExistsError as error:
            raise ConflictError("Benchmark storage already exists for this card ID") from error
        self.created = True
        initialize(self.directory, self.config)

    async def rollback(self, error):
        if self.created:
            rmtree(self.directory)
            self.created = False


class UpdateBench(NodeLifecycleTransaction):
    def __init__(self, directory: Path, before: dict, after: dict):
        self.directory = directory
        self.before = before
        self.after = after
        self.committed = False

    async def commit(self):
        store.set_judge_config(self.directory, self.after)
        self.committed = True

    async def rollback(self, error):
        if self.committed:
            store.set_judge_config(self.directory, self.before)
            self.committed = False


class DeleteBench(NodeLifecycleTransaction):
    def __init__(self, directory: Path):
        self.directory = directory

    async def finalize(self):
        if self.directory.exists():
            rmtree(self.directory)


class BenchLifecycle(NodeLifecycleHandler):
    async def on_startup(self, context, node):
        directory = context.resources.node_storage_path(node.id)
        if hosted_question_ids(directory):
            # Restoring an open card can immediately request the full question list.
            # Pay the cold import cost before requests take the graph lock.
            from . import engine
            await to_thread(engine._ensure_mat_bench_imported)

    async def prepare_create(self, context, node, request):
        return CreateBench(context.resources.node_storage_path(node.id), node.config)

    async def prepare_update(self, context, current, updated, request):
        if current.config == updated.config:
            return NodeLifecycleTransaction()
        return UpdateBench(context.resources.node_storage_path(current.id), current.config, updated.config)

    async def prepare_delete(self, context, node):
        return DeleteBench(context.resources.node_storage_path(node.id))
