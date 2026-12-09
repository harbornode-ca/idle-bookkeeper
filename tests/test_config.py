from pathlib import Path

import pytest

from ibk.config import DEFAULT_PORT, ConfigError, load_config

MINIMAL = """
[general]
database-dir = "{db}"
upload-dir = "{uploads}"
"""


def write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_loads_minimal_config_with_defaults(tmp_path):
    path = write_config(
        tmp_path,
        MINIMAL.format(db=tmp_path / "db", uploads=tmp_path / "uploads"),
    )

    config = load_config(path)

    assert config.database_dir == tmp_path / "db"
    assert config.upload_dir == tmp_path / "uploads"
    assert config.database_path == tmp_path / "db" / "ibk.db"
    assert config.date_format == "YYYY-MM-DD"
    assert config.host == "127.0.0.1"
    assert config.port == DEFAULT_PORT == 8888


def test_loads_all_settings(tmp_path):
    path = write_config(
        tmp_path,
        """
[general]
database-dir = "/data/db"
upload-dir = "/data/uploads"
date-format = "DD-MM-YYYY"
host = "0.0.0.0"
port = 9000
openai-compatible = true
anthropic-compatible = false
api-endpoint = "https://example.test/v1"
api-key = "secret"
ocr-model = "vision"
embedding-model = "embed"
""",
    )

    config = load_config(path)

    assert config.date_format == "DD-MM-YYYY"
    assert config.host == "0.0.0.0"
    assert config.port == 9000
    assert config.api_endpoint == "https://example.test/v1"
    assert config.api_key == "secret"
    assert config.ocr_model == "vision"
    assert config.embedding_model == "embed"


def test_max_upload_defaults_to_50_mb(tmp_path):
    path = write_config(tmp_path, MINIMAL.format(db="/db", uploads="/up"))

    assert load_config(path).max_upload_mb == 50


@pytest.mark.parametrize("value", [0, 501])
def test_max_upload_out_of_range_is_an_error(tmp_path, value):
    path = write_config(
        tmp_path,
        MINIMAL.format(db="/db", uploads="/up") + f"max-upload-mb = {value}\n",
    )

    with pytest.raises(ConfigError, match="max-upload-mb must be between 1 and 500"):
        load_config(path)


def test_expands_user_home_in_paths(tmp_path):
    path = write_config(tmp_path, MINIMAL.format(db="~/ibk-db", uploads="~/ibk-up"))

    config = load_config(path)

    assert "~" not in str(config.database_dir)
    assert "~" not in str(config.upload_dir)


def test_missing_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="Config file not found"):
        load_config(tmp_path / "missing.toml")


def test_invalid_toml_is_an_error(tmp_path):
    path = write_config(tmp_path, "[general\n")

    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_config(path)


def test_missing_general_section_is_an_error(tmp_path):
    path = write_config(tmp_path, "[other]\nvalue = 1\n")

    with pytest.raises(ConfigError, match=r"Missing \[general\]"):
        load_config(path)


def test_missing_required_setting_is_an_error(tmp_path):
    path = write_config(tmp_path, '[general]\ndatabase-dir = "/data"\n')

    with pytest.raises(ConfigError, match="general.upload-dir"):
        load_config(path)


def test_empty_path_is_an_error(tmp_path):
    path = write_config(tmp_path, MINIMAL.format(db="", uploads="/up"))

    with pytest.raises(ConfigError, match="general.database-dir must not be empty"):
        load_config(path)


def test_invalid_date_format_is_an_error(tmp_path):
    path = write_config(
        tmp_path,
        MINIMAL.format(db="/db", uploads="/up") + 'date-format = "MM/DD/YYYY"\n',
    )

    with pytest.raises(ConfigError, match="date-format must be one of"):
        load_config(path)


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_port_out_of_range_is_an_error(tmp_path, port):
    path = write_config(
        tmp_path,
        MINIMAL.format(db="/db", uploads="/up") + f"port = {port}\n",
    )

    with pytest.raises(ConfigError, match="general.port must be between"):
        load_config(path)


def test_wrong_type_is_an_error(tmp_path):
    path = write_config(
        tmp_path,
        MINIMAL.format(db="/db", uploads="/up") + 'port = "8888"\n',
    )

    with pytest.raises(ConfigError, match="general.port must be a int"):
        load_config(path)


def test_boolean_is_not_accepted_as_port(tmp_path):
    path = write_config(
        tmp_path,
        MINIMAL.format(db="/db", uploads="/up") + "port = true\n",
    )

    with pytest.raises(ConfigError, match="general.port must be a int"):
        load_config(path)
