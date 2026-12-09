from __future__ import annotations

from pathlib import Path

from fastapi.templating import Jinja2Templates

from ibk import __version__

PACKAGE_DIR = Path(__file__).parent

templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
templates.env.globals["version"] = __version__
