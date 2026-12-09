from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import uvicorn

from ibk import __version__
from ibk.app import create_app
from ibk.config import ConfigError, load_config

DEFAULT_CONFIG = Path("config.toml")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ibk",
        description="IBK (Idle Bookkeeper): run the web application.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"path to the TOML config file (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument("--version", action="version", version=f"ibk {__version__}")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    uvicorn.run(create_app(config), host=config.host, port=config.port)
    return 0


def run() -> None:
    raise SystemExit(main())
