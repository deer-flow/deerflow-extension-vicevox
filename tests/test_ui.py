import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")


def _node_major() -> int:
    if NODE is None:
        return 0
    version = subprocess.run([NODE, "--version"], capture_output=True, text=True, timeout=30).stdout
    match = re.match(r"v(\d+)", version)
    return int(match.group(1)) if match else 0


@pytest.mark.skipif(_node_major() < 20, reason="the menu module tests need Node.js 20 or newer")
def test_menu_module():
    result = subprocess.run([NODE, "--test", str(Path(__file__).with_name("ui.test.mjs"))], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
