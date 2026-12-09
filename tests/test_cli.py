import pytest

from ibk import __version__
from ibk.cli import main


def test_missing_config_exits_with_error(tmp_path, capsys):
    result = main(["--config", str(tmp_path / "nope.toml")])

    assert result == 1
    assert "Config file not found" in capsys.readouterr().err


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])

    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_invalid_config_exits_with_error(tmp_path, capsys):
    config = tmp_path / "config.toml"
    config.write_text("[general]\n", encoding="utf-8")

    result = main(["--config", str(config)])

    assert result == 1
    assert "Missing required setting" in capsys.readouterr().err
