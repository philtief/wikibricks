from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from wikibricks.config import _ALLOWED, load_config

README = Path(__file__).resolve().parents[1] / "README.md"
_FENCE = re.compile(r"^```yaml[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)


def _config_blocks() -> list[str]:
    blocks = []
    for match in _FENCE.finditer(README.read_text(encoding="utf-8")):
        block = match.group(1)
        first = next(
            (
                line
                for line in block.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ),
            "",
        )
        key = first.split(":", 1)[0]
        if not first.startswith((" ", "-")) and key in _ALLOWED:
            blocks.append(block)
    return blocks


def test_readme_has_config_examples():
    assert _config_blocks()


@pytest.mark.parametrize("block", _config_blocks())
def test_readme_config_examples_load(tmp_path: Path, block: str, caplog):
    parsed = yaml.safe_load(block)
    text = block if "version" in parsed else f"version: 1\n{block}"
    config_file = tmp_path / ".wikibricks" / "config.yml"
    config_file.parent.mkdir()
    config_file.write_text(text, encoding="utf-8")

    load_config(home=tmp_path, environ={})
    assert not caplog.records  # an unknown key only warns
