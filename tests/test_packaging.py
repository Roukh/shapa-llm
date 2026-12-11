"""The installed wheel carries every package of the checkout: setuptools takes only the packages `pyproject.toml`
lists, so a new subpackage left out of the list imports fine from a clone and fails in `uv tool install`."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_package_directory_is_listed_in_pyproject():
    listed = set(tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["packages"])
    found = {".".join(p.parent.relative_to(ROOT).parts) for p in (ROOT / "shapa").rglob("__init__.py")}
    assert found == listed, f"missing from pyproject packages: {sorted(found - listed)}; listed but absent: {sorted(listed - found)}"


def test_every_package_data_pattern_matches_a_file():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]["package-data"]
    for package, patterns in data.items():
        base = ROOT / package.replace(".", "/")
        for pattern in patterns:
            assert any(base.glob(pattern)), f"{package}: no file matches {pattern}"
