"""Build a standards-compliant pure Python wheel and a checksummed OAW Pack.

Uses stdlib only, avoiding changes to the host environment. The wheel follows
PEP 427 (metadata, entry point, hashes and RECORD); pyproject supports ordinary
setuptools builds too. Only explicit package sources and public frontend ship.
"""
import base64
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def archive(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w", ZIP_DEFLATED) as output:
        for name, value in sorted(files.items()):
            output.writestr(name, value)


def main():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    version = project["version"]
    dist = "oaw_pack_news_agents"
    info = f"{dist}-{version}.dist-info"
    files = {f"{dist}/{p.name}": p.read_bytes() for p in sorted((ROOT / "src" / dist).glob("*.py"))}
    metadata = f"Metadata-Version: 2.3\nName: {project['name']}\nVersion: {version}\nSummary: {project['description']}\nRequires-Python: {project['requires-python']}\n"
    metadata += "".join(f"Requires-Dist: {dep}\n" for dep in project["dependencies"])
    files[info + "/METADATA"] = (metadata + "\n").encode()
    files[info + "/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: news-pack-builder\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[info + "/entry_points.txt"] = b"[open_agent_world.plugins]\nnews.agents = oaw_pack_news_agents:create_plugin\n"
    record = StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for name, value in sorted(files.items()):
        digest = base64.urlsafe_b64encode(sha256(value).digest()).rstrip(b"=").decode()
        writer.writerow([name, "sha256=" + digest, len(value)])
    writer.writerow([info + "/RECORD", "", ""])
    files[info + "/RECORD"] = record.getvalue().encode()
    wheel = f"{dist}-{version}-py3-none-any.whl"
    wheel_path = ROOT / "dist" / "backend" / wheel
    archive(wheel_path, files)
    manifest = {"schema_version": 1, "id": "news.agents", "name": "新闻工作台", "version": version,
                "compatibility": {"oaw": ">=0.1.0,<1", "plugin_api": "1.33", "frontend_api": 1},
                "dependencies": {"packs": []}, "runtime": {"sandbox": {"python": []}},
                "entrypoints": {"backend": "backend/" + wheel, "frontend": "frontend/index.js"}}
    readme = (ROOT / "README.md").read_text("utf-8")
    for document in ("PROMPTS.md", "PROMPT_SOURCES.md", "PARITY.md", "EXECUTION_OBSERVATION.md"):
        readme = readme.replace(f"]({document})", f"](assets/{document})")
    payload = {"manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2).encode(),
               "backend/" + wheel: wheel_path.read_bytes(), "frontend/index.js": (ROOT / "dist/frontend/index.js").read_bytes(),
               "README.md": readme.encode(),
               "assets/PROMPTS.md": (ROOT / "PROMPTS.md").read_bytes(),
               "assets/IMPLEMENTATION.md": (ROOT / "IMPLEMENTATION.md").read_bytes(),
               "assets/EXECUTION_OBSERVATION.md": (ROOT / "EXECUTION_OBSERVATION.md").read_bytes(),
               "assets/PROMPT_SOURCES.md": (ROOT / "PROMPT_SOURCES.md").read_bytes(),
               "assets/PARITY.md": (ROOT / "PARITY.md").read_bytes()}
    payload["checksums.json"] = json.dumps({name: sha256(value).hexdigest() for name, value in sorted(payload.items())}, indent=2).encode()
    target = ROOT / "dist" / f"news.agents-{version}.oawpack"
    archive(target, payload)
    print(target)


if __name__ == "__main__":
    main()
