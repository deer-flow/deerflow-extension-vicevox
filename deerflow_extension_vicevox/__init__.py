# Copyright (c) 2026 zhom
# SPDX-License-Identifier: MIT

from deerflow_extension_api import extension


@extension(api="0.2.0", name="vicevox")
def install(registry, config):
    """Register this extension's contributions."""
