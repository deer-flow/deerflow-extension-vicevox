from importlib.metadata import entry_points

import pytest

from deerflow_extension_vicevox import NAMESPACE, install


class Registry:
    def __init__(self, accept=True):
        self.accept = accept
        self.plugins = []

    def plugin(self, contribution):
        self.plugins.append(contribution)
        return self.accept


def test_entry_point_targets_install():
    (entry,) = [item for item in entry_points(group="deerflow.extensions") if item.name == "vicevox"]
    assert entry.value == "deerflow_extension_vicevox:install"
    assert install.__deerflow_api__ == "0.2.7"


def test_install_registers_one_plugin_disabled_by_default():
    registry = Registry()
    assert install(registry, {}) is None
    (plugin,) = registry.plugins
    assert plugin.namespace == NAMESPACE
    assert plugin.enabled is False
    assert [tool.name for tool in plugin.tools] == ["accounts", "propose_post", "post_status"]
    assert {tool.group for tool in plugin.tools} == {"social"}
    assert [action.name for action in plugin.backend] == ["proposals", "send"]
    assert plugin.frontend.module == "vicevox.v1"
    assert 'module: "vicevox.v1"' in plugin.frontend.code
    assert {field.key: field.default for field in plugin.fields} == {"allow_schedule": False, "workspace_id": ""}


def test_config_sets_the_deployment_values():
    registry = Registry()
    install(registry, {"enabled": True, "allow_schedule": True, "workspace_id": "ws"})
    (plugin,) = registry.plugins
    assert plugin.enabled is True
    assert {field.key: field.default for field in plugin.fields} == {"allow_schedule": True, "workspace_id": "ws"}


def test_unknown_settings_and_keys_in_config_are_refused():
    with pytest.raises(ValueError, match="api_key"):
        install(Registry(), {"api_key": "btk1_x"})


def test_old_host_is_refused():
    with pytest.raises(RuntimeError, match="full-stack plugin"):
        install(Registry(accept=False), {})


def test_host_loader_builds_the_tools():
    from deerflow.extensions.loader import ExtensionSpec, load_extensions
    from deerflow.extensions.plugin_tools import build_plugin_tools, plugin_tool_name

    loaded, diagnostics = load_extensions([ExtensionSpec(use="deerflow_extension_vicevox:install", config={"enabled": True})])
    assert not diagnostics, diagnostics
    assert [tool.name for tool in build_plugin_tools(loaded)] == [plugin_tool_name(NAMESPACE, name) for name in ("accounts", "propose_post", "post_status")]
    assert build_plugin_tools(loaded, groups=["web"]) == []
