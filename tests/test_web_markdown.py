"""Run tests/app_markdown.js -- web/markdown.js on what models really write.

The renderer it replaced turned `**Aidan N. Gomez\\* †**` into asterisks on
screen and left `---` as dashes; math was shown as raw TeX.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parent / "app_markdown.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_chat_renders_markdown_and_math():
    proc = subprocess.run([shutil.which("node"), str(HARNESS)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
