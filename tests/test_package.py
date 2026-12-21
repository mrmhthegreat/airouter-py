"""Things that must agree before a release."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import airouter
from airouter.router import Router

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not (ROOT / "pyproject.toml").exists(), reason="not a checkout")
def test_the_version_is_the_same_everywhere():
    version = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M).group(1)
    assert airouter.__version__ == version
    assert f"## [{version}]" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_the_client_has_every_public_router_method():
    c = airouter.new_client(airouter.MemoryStore())
    missing = [n for n in dir(Router) if not n.startswith("_") and not hasattr(c, n)]
    assert not missing
    assert all(hasattr(airouter, n) for n in airouter.__all__)


@pytest.mark.parametrize("path", sorted((ROOT / "examples").glob("*.py")), ids=lambda p: p.name)
def test_examples_compile(path):
    compile(path.read_text(encoding="utf-8"), str(path), "exec")
