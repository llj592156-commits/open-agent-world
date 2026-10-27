"""Read upstream Python as inert AST; never import or execute the old project."""
import argparse
import ast
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def snapshot(upstream):
    lines = ["# wechat 新闻提示词原文归档", "", "仅供溯源核对。原文要求直接返回 JSON，不能直接替代 OAW 工具调用提示词；完整适配版见 PROMPTS.md。", "",
             "本归档由 scripts/snapshot-prompts.py 从指定原项目只读提取，未执行或修改原项目，也未读取 .env。", ""]
    specs = (("backend/app/agent/news/analyzer.py", ("ANALYSIS_SYSTEM_PROMPT", "BATCH_SYSTEM_PROMPT"), ("BATCH_EXAMPLE_INPUT", "BATCH_EXAMPLE_OUTPUT")),
             ("backend/app/agent/news/digest.py", ("SYSTEM_PROMPT", "SUBJECT_PROMPT"), ("EXAMPLE_IDS", "EXAMPLE_ARTICLES", "SUBJECT_EXAMPLE_OUTPUT", "REPORT_EXAMPLE_OUTPUT")))
    for relative, prompts, examples in specs:
        path = upstream / relative
        data = path.read_bytes()
        source = data.decode("utf-8-sig")
        tree = ast.parse(source)
        values, assignments = {}, {}
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not isinstance(node.targets[0], ast.Name):
                continue
            key = node.targets[0].id
            assignments[key] = node
            if key in prompts:
                expression = node.value
                if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add) and isinstance(expression.left, ast.Name):
                    values[key] = values[expression.left.id] + ast.literal_eval(expression.right)
                else:
                    values[key] = ast.literal_eval(expression)
        lines.extend([f"## {relative}", "", f"SHA-256：`{sha256(data).hexdigest()}`", ""])
        for key in prompts:
            lines.extend([f"### {key}（原文，未改写）", "", "```text", values[key], "```", ""])
        for key in examples:
            lines.extend([f"### {key}（原始示例代码）", "", "```python", ast.get_source_segment(source, assignments[key]), "```", ""])
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    content = snapshot(args.upstream)
    target = ROOT / "PROMPT_SOURCES.md"
    if args.check:
        if target.read_text("utf-8") != content:
            raise SystemExit("Prompt archive differs from the specified upstream")
        print("PASS: exact upstream prompt text and examples match the archive")
    else:
        target.write_text(content, encoding="utf-8")
        print(target)
