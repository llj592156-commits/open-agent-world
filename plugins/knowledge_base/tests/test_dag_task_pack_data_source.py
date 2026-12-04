import base64
import io
from types import SimpleNamespace
import zipfile

import pytest

from open_agent_world.plugin_api import DataQuery, ResourceValidationError
from oaw_knowledge_base import dag_export, data_source
from test_dag_export import _Context, _dag


def test_completed_dag_is_available_as_a_task_pack_dataset(monkeypatch):
    projection = {"id": "projection-1", "status": "completed", "project_name": "Conductors", "data": _dag()}

    def list_projections(*, limit):
        assert limit == 500
        return [
            projection,
            {**projection, "id": "running", "status": "running"},
            {**projection, "id": "empty", "data": {"commit_dag": []}},
            {**projection, "id": "unrelated", "data": {"commit_dag": "not a list"}},
            {**projection, "id": "no-data", "data": None},
        ]

    kb = SimpleNamespace(
        schemas=SimpleNamespace(list=lambda *, limit: []),
        oaw_projections=SimpleNamespace(list=list_projections, require=lambda _: projection),
    )
    monkeypatch.setattr(data_source.actions, "_client", lambda context: kb)
    monkeypatch.setattr(dag_export, "_client", lambda context: kb)
    context = _Context()
    source = data_source.DATA_SOURCE
    schema_id = "dag_mab:projection-1"

    schemas = source.schemas(context)["schemas"]
    assert [schema["id"] for schema in schemas] == ["graph", schema_id]
    assert schemas[1]["label"] == "MAB Task Pack · Conductors (projecti)"
    assert schemas[1]["kind"] == "table"
    assert schemas[1]["aggregates"] is False

    result = source.read(context, DataQuery(schema_id=schema_id, limit=1))
    assert result["kind"] == "table"
    assert result["scope"] == "dag mab task pack"
    assert result["truncated"] is False
    assert result["columns"] == [
        "projection_id", "project_name", "filename", "content_base64", "task_count", "skipped_count",
    ]
    [row] = result["rows"]
    projection_id, project_name, filename, content, task_count, skipped_count = row
    assert (projection_id, project_name, filename) == ("projection-1", "Conductors", "Repo_Conductors_mab_tasks.zip")
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(content, validate=True))) as archive:
        assert archive.testzip() is None
        assert task_count == sum(name.endswith("/question.yaml") for name in archive.namelist()) > 0
    assert skipped_count == 1

    columns = ["filename", "projection_id"]
    selected = source.read(context, DataQuery(schema_id=schema_id, columns=columns, limit=1))
    assert selected["columns"] == columns
    assert selected["rows"] == [[filename, projection_id]]


@pytest.mark.parametrize(("options", "message"), [
    ({"aggregate": "count"}, "DAG task pack datasets do not support aggregation"),
    ({"columns": ["missing"]}, "Unknown schema field"),
])
def test_dag_task_pack_rejects_unsupported_queries(options, message):
    query = DataQuery(schema_id="dag_mab:projection-1", **options)
    with pytest.raises(ResourceValidationError, match=message):
        data_source.DATA_SOURCE.read(_Context(), query)
