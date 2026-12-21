"""v0.7.0 regressions and release-surface checks."""

from __future__ import annotations

import json
from pathlib import Path

import tooldrift

ROOT = Path(__file__).resolve().parent.parent


def test_version_lockstep_v070():
    """Every version surface asserts 0.7.0 so a partial bump fails CI."""
    assert tooldrift.__version__ == "0.7.0"
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "0.7.0"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.7.0"' in pyproject
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [0.7.0]" in changelog
    site = json.loads((ROOT / "web" / "site.json").read_text(encoding="utf-8"))
    assert site["content_version"] == "v0.7.0"
