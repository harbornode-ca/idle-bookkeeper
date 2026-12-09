import tomllib
from pathlib import Path

import ibk


def test_package_version_matches_pyproject():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert ibk.__version__ == data["project"]["version"]
