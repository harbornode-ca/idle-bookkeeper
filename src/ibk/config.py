from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DATE_FORMATS = ("YYYY-MM-DD", "DD-MM-YYYY")
DEFAULT_DATE_FORMAT = "YYYY-MM-DD"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8888
DEFAULT_API_ENDPOINT = "https://openrouter.ai/api/v1"
DEFAULT_MAX_UPLOAD_MB = 50

_MISSING = object()


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    database_dir: Path
    upload_dir: Path
    date_format: str = DEFAULT_DATE_FORMAT
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    max_upload_mb: int = DEFAULT_MAX_UPLOAD_MB
    openai_compatible: bool = True
    anthropic_compatible: bool = False
    api_endpoint: str = DEFAULT_API_ENDPOINT
    api_key: str = ""
    ocr_model: str = ""
    embedding_model: str = ""

    @property
    def database_path(self) -> Path:
        return self.database_dir / "ibk.db"


def load_config(path: Path) -> Config:
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")

    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc

    general = raw.get("general")
    if not isinstance(general, dict):
        raise ConfigError("Missing [general] section")

    database_dir = _path(general, "database-dir")
    upload_dir = _path(general, "upload-dir")

    date_format = _read(general, "date-format", str, DEFAULT_DATE_FORMAT)
    if date_format not in DATE_FORMATS:
        raise ConfigError(
            f"general.date-format must be one of: {', '.join(DATE_FORMATS)}"
        )

    host = _read(general, "host", str, DEFAULT_HOST)
    if not host.strip():
        raise ConfigError("general.host must not be empty")

    port = _read(general, "port", int, DEFAULT_PORT)
    if not 1 <= port <= 65535:
        raise ConfigError("general.port must be between 1 and 65535")

    max_upload_mb = _read(general, "max-upload-mb", int, DEFAULT_MAX_UPLOAD_MB)
    if not 1 <= max_upload_mb <= 500:
        raise ConfigError("general.max-upload-mb must be between 1 and 500")

    return Config(
        database_dir=database_dir,
        upload_dir=upload_dir,
        date_format=date_format,
        host=host,
        port=port,
        max_upload_mb=max_upload_mb,
        openai_compatible=_read(general, "openai-compatible", bool, True),
        anthropic_compatible=_read(general, "anthropic-compatible", bool, False),
        api_endpoint=_read(general, "api-endpoint", str, DEFAULT_API_ENDPOINT),
        api_key=_read(general, "api-key", str, ""),
        ocr_model=_read(general, "ocr-model", str, ""),
        embedding_model=_read(general, "embedding-model", str, ""),
    )


def _read(general: dict[str, Any], key: str, kind: type, default: Any = _MISSING) -> Any:
    if key not in general:
        if default is _MISSING:
            raise ConfigError(f"Missing required setting: general.{key}")
        return default

    value = general[key]
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ConfigError(f"general.{key} must be a {kind.__name__}")
    return value


def _path(general: dict[str, Any], key: str) -> Path:
    value = _read(general, key, str)
    if not value.strip():
        raise ConfigError(f"general.{key} must not be empty")
    return Path(value).expanduser()
