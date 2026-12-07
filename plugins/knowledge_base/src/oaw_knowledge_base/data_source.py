"""Expose published graphs, structured records, and Research-as-Repo task packs."""
from open_agent_world.plugin_api import NodeDataSource, ResourceValidationError
from . import actions, dag_export
from .dag_benchmark_compiler import load_compiled_benchmark
from .entry_schema import expand


DAG_MAB_FIELDS = [
    {"name": "projection_id", "type": "string"},
    {"name": "project_name", "type": "string"},
    {"name": "filename", "type": "string"},
    {"name": "content_base64", "type": "string"},
    {"name": "task_count", "type": "number"},
    {"name": "skipped_count", "type": "number"},
]


def resolve(definition, root, depth=0):
    """Resolve local JSON Schema references and nullable field alternatives."""
    if depth > 16 or not isinstance(definition, dict):
        return {}
    seen = set()
    while definition.get("$ref", "").startswith("#/"):
        ref = definition["$ref"]
        if ref in seen:
            return {}
        seen.add(ref)
        target = root
        for part in ref[2:].split("/"):
            target = target.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(target, dict) else {}
        if not isinstance(target, dict):
            return {}
        definition = {**target, **{k: v for k, v in definition.items() if k != "$ref"}}
    choices = definition.get("anyOf", definition.get("oneOf", []))
    if choices:
        definition = next((choice for choice in choices if isinstance(choice, dict) and choice.get("type") != "null"), {})
        if definition.get("$ref"):
            return resolve(definition, root, depth + 1)
    return definition


def schema_types(definition):
    """JSON Schema permits both a type string and a union such as [number, null]."""
    value = definition.get("type", [])
    return {value} if isinstance(value, str) else {
        item for item in value if isinstance(item, str)
    } if isinstance(value, list) else set()


def fields(definition, prefix="", root=None, depth=0):
    root = root or definition
    definition = resolve(definition, root)
    if depth > 8:
        return []
    result = []
    for name, value in definition.get("properties", {}).items():
        value = resolve(value, root)
        path = f"{prefix}.{name}" if prefix else name
        types = schema_types(value)
        if "object" in types or "properties" in value:
            result.extend(fields(value, path, root, depth + 1))
        elif "array" not in types:
            result.append({"name": path, "type": "number" if types & {"integer", "number"} else "string"})
    return result


def datasets(schema):
    # Every schema's dataset is its published records, whether they were read from an
    # experiment upload or straight from a literature source: one table, one id shape
    # (kept as "experiments:" so charts saved against it keep resolving).
    definition = expand(schema.definition)
    root = {"id": f"experiments:{schema.id}", "label": schema.name, "kind": "table", "fields": fields(definition), "aggregates": False}
    result = [root] if root["fields"] else []
    for name, prop in definition.get("properties", {}).items():
        prop = resolve(prop, definition)
        item = resolve(prop.get("items", {}), definition)
        if "array" in schema_types(prop) and ("object" in schema_types(item) or "properties" in item):
            result.append({**root, "id": f"{root['id']}:{name}", "label": f"{schema.name} / {name}", "fields": fields(item, root=definition)})
    return result


def schemas(context):
    kb = actions._client(context)
    result = [{"id": "graph", "label": "Published knowledge graph", "kind": "graph", "fields": []}]
    items = kb.schemas.list(limit=100)
    for schema in items:
        result.extend(datasets(schema))
    projections = kb.oaw_projections.list(include_history=True, limit=500)
    seen_pairs: set[tuple[str, str]] = set()
    for projection in projections:
        data = projection.get("data")
        if (projection.get("status") != "completed" or not isinstance(data, dict)
                or not isinstance(data.get("commit_dag"), list) or not data["commit_dag"]):
            continue
        pair = (str(projection.get("project_id") or ""), str(projection.get("space_id") or ""))
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        projection_id = projection["id"]
        project_name = projection.get("project_name") or ""
        compiled = load_compiled_benchmark(getattr(context, "storage_path", None), projection_id)
        verified_count = len((compiled or {}).get("verified_ids") or [])
        badge = f"{verified_count} verified" if verified_count else "draft / uncompiled"
        result.append({
            "id": f"dag_mab:{projection_id}",
            "label": f"MAB Task Pack · {project_name} ({projection_id[:8]} · {badge})",
            "kind": "table",
            "aggregates": False,
            "fields": DAG_MAB_FIELDS,
        })
    return {"schemas": result, "truncated": len(items) >= 100 or len(projections) >= 500}


def get_value(record, path):
    for part in path.split("."):
        record = record.get(part) if isinstance(record, dict) else None
    return record if isinstance(record, (str, int, float, bool)) or record is None else str(record)


def read(context, query):
    if query.schema_id == "graph":
        return actions._client(context).oaw_graph_store.dataset(
            limit=query.limit, entity_type=query.entity_type, relation_type=query.relation_type)
    if query.schema_id.startswith("dag_mab:"):
        if query.aggregate != "none":
            raise ResourceValidationError("DAG task pack datasets do not support aggregation")
        fields = [field["name"] for field in DAG_MAB_FIELDS]
        columns = query.columns or fields
        if any(column not in fields for column in columns):
            raise ResourceValidationError("Unknown schema field")
        projection_id = query.schema_id.split(":", 1)[1]
        exported = dag_export.export_dag_mab(context, {"projection_id": projection_id})
        kb = actions._client(context)
        summary = exported.get("summary", {})
        row = {
            "projection_id": projection_id,
            "project_name": kb.oaw_projections.require(projection_id).get("project_name") or "",
            "filename": exported["filename"],
            "content_base64": exported["content_base64"],
            "task_count": len(summary.get("exported_ids", [])),
            "skipped_count": (len(summary.get("skipped_heavy_commits", []))
                              + len(summary.get("skipped_heavy_debug_cases", []))),
        }
        return {"kind": "table", "columns": columns, "rows": [[row[c] for c in columns]],
                "truncated": False, "scope": "dag mab task pack"}
    if query.aggregate != "none":
        raise ResourceValidationError("This source exposes bounded records; aggregate in a SQL data source")
    kb = actions._client(context)
    parts = query.schema_id.split(":", 2)
    if len(parts) < 2 or parts[0] != "experiments":
        raise ResourceValidationError("Unknown knowledge dataset")
    schema = kb.schemas.require(parts[1])
    dataset = next((item for item in datasets(schema) if item["id"] == query.schema_id), None)
    if dataset is None:
        raise ResourceValidationError("Schema dataset no longer exists")
    allowed = {field["name"] for field in dataset["fields"]}
    columns = query.columns or sorted(allowed)[:32]
    if any(name not in allowed for name in [*columns, *filter(None, (query.order_by,))]):
        raise ResourceValidationError("Unknown schema field")
    cap = min(query.limit + 1, 500)
    # Only published records are approved data; drafts are still being reviewed.
    records = [item["data"] for item in
               kb.oaw_experiments.list(schema_id=parts[1], status="published", limit=cap)]
    truncated = len(records) >= cap
    if len(parts) == 3:
        expanded = []
        for record in records:
            items = record.get(parts[2], []) if isinstance(record, dict) else []
            if isinstance(items, list):
                expanded.extend(item for item in items[:query.limit + 1] if isinstance(item, dict))
            if len(expanded) > query.limit:
                break
        records = expanded
    if query.order_by:
        def sort_key(item):
            value = get_value(item, query.order_by)
            if value is None:
                return (2, "")
            return (0, value) if isinstance(value, (int, float)) else (1, str(value))
        records.sort(key=sort_key, reverse=query.descending)
    rows = [[get_value(record, name) for name in columns] for record in records[:query.limit]]
    return {"kind": "table", "columns": columns, "rows": rows,
            "truncated": truncated or len(records) > query.limit, "scope": "bounded records"}


DATA_SOURCE = NodeDataSource(schemas, read)
