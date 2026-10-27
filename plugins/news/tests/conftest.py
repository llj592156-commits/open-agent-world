import pytest
from backend.config import Settings
from backend.services import create_services
from backend.plugins.builtin import create_builtin_registry
from oaw_pack_news_agents import create_plugin


@pytest.fixture
def environment(tmp_path):
    plugin = create_plugin()
    registry = create_builtin_registry()
    registry.install(plugin)
    services = create_services(Settings.for_data_root(tmp_path / "isolated-profile"), plugins=registry)
    yield services, plugin.service
    for node_id in list(plugin.service.nodes):
        plugin.service.shutdown(node_id)
    services.close()
