# Copyright (c) 2026 zhom
# SPDX-License-Identifier: MIT

"""ViceVox for DeerFlow: post the images and PDFs a run makes to your own
social accounts, as drafts in the ViceVox calendar.

Model tools list accounts, propose a post and read its result; they send
nothing. The user sends a proposal from the conversation menu after the run,
through the ``send`` backend action. The key is ``VICEVOX_API_KEY`` in the
Gateway environment; the plugin settings hold no secret.
"""

from importlib.resources import files

from deerflow_extension_api import BrowserModule, PluginContribution, SettingsField, extension

from .actions import ACTIONS
from .tools import TOOLS

NAMESPACE = "community.vicevox"


def _options(config) -> dict:
    config = dict(config or {})
    unknown = set(config) - {"enabled", "allow_schedule", "workspace_id"}
    if unknown:
        raise ValueError(f"Unknown ViceVox plugin settings: {', '.join(sorted(unknown))}")
    workspace_id = config.get("workspace_id") or ""
    if not isinstance(workspace_id, str) or len(workspace_id) > 64:
        raise ValueError("workspace_id must be a ViceVox workspace id")
    return {
        "enabled": config.get("enabled") is True,
        "allow_schedule": config.get("allow_schedule") is True,
        "workspace_id": workspace_id,
    }


@extension(api="0.2.7", name="vicevox")
def install(registry, config):
    options = _options(config)
    contribution = PluginContribution(
        namespace=NAMESPACE,
        title="ViceVox",
        description="把运行生成的图片和 PDF 作为草稿发到你自己的社交账号。/ Post the images and PDFs a run makes to your own social accounts, as ViceVox drafts.",
        enabled=options["enabled"],
        fields=(
            SettingsField("allow_schedule", "允许定时发布 / Allow scheduling", "boolean", options["allow_schedule"], "Off: every post is a draft that a person schedules in ViceVox."),
            SettingsField("workspace_id", "ViceVox 工作区 / ViceVox workspace", "string", options["workspace_id"], "Only when the API key reaches more than one workspace.", max_length=64),
        ),
        frontend=BrowserModule("vicevox.v1", files(__package__).joinpath("ui.mjs").read_text(encoding="utf-8")),
        backend=ACTIONS,
        tools=TOOLS,
    )
    if registry.plugin(contribution) is not True:
        raise RuntimeError("ViceVox requires the full-stack plugin host contract")
