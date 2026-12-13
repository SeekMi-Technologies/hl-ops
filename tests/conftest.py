"""Render tests pin the bare shared Live secret unless they write their own base.toml.

base.toml's [fleet].live_secret names whichever key version the fleet runs today; a test
about some other secret must not start failing each time the key is rotated."""
import shutil
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1] / "base.toml"


@pytest.fixture(autouse=True)
def _bare_live_secret(request, monkeypatch):
    render = getattr(request.module, "render", None)
    load = getattr(render, "_load_toml", None)
    if load is None:
        return

    def _load(path):
        data = load(path)
        if Path(path) == BASE:
            data.get("fleet", {}).pop("live_secret", None)
        return data

    monkeypatch.setattr(render, "_load_toml", _load)


def bare_base() -> str:
    return "".join(line for line in BASE.read_text().splitlines(keepends=True)
                   if not line.startswith("live_secret"))


@pytest.fixture
def bare_repo(tmp_path):
    """The repo as a clean renderer process sees it, on the bare shared Live secret."""
    root = tmp_path / "bare"
    shutil.copytree(BASE.parent / "bin", root / "bin")
    for entry in BASE.parent.iterdir():
        if entry.name not in {"bin", "base.toml", ".git", "tests"}:
            (root / entry.name).symlink_to(entry)
    (root / "base.toml").write_text(bare_base())
    return root
