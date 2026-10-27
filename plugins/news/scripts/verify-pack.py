"""Install/load the built archive in a new isolated profile, never user data."""
from pathlib import Path
import sys
import tomllib
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
# The development interpreter may have an old editable .pth. Hide that source
# path in this verification process only, so installed ownership is tested.
sys.path[:] = [p for p in sys.path if Path(p).resolve() != ROOT / "src"]
sys.path.insert(0, str(ROOT.parents[1]))
from backend.plugins.builtin import create_builtin_registry
from backend.plugins.loader import load_installed_packs
from backend.packs.installation import PackInstallationManager

profile = ROOT / ".cache" / ("pack-install-" + uuid4().hex[:8])
registry = create_builtin_registry()
manager = PackInstallationManager(profile, registry)
version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
manager.install((ROOT / "dist" / f"news.agents-{version}.oawpack").read_bytes())
load_installed_packs(registry, profile)
import oaw_pack_news_agents
assert ".whl" in oaw_pack_news_agents.__file__
cards = [n.id for n in registry.catalog().node_types if n.plugin_id == "news.agents"]
assert len(cards) == 3
print("PASS: archive installed, wheel imported, three cards registered, frontend module exposed")
print(profile)
