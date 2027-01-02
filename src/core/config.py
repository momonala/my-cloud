"""Non-secret configuration, read from `[tool.config]` in pyproject.toml.

Secrets live in src/core/env.py.
"""

import tomllib

from src.core.paths import REPO_ROOT

_CONFIG_FILE = REPO_ROOT / "pyproject.toml"

try:
    with _CONFIG_FILE.open("rb") as handle:
        _config = tomllib.load(handle)
    _project_config = _config["project"]
    _tool_config = _config["tool"]["config"]
except (OSError, KeyError) as error:  # pragma: no cover - only on a broken checkout
    raise RuntimeError(f"Could not read [tool.config] from {_CONFIG_FILE}: {error}") from error

PROJECT_NAME = _project_config["name"]
FLASK_PORT = _tool_config["flask_port"]
SPYGLASS_HOST = _tool_config["spyglass_host"]
SERVICE_MONITOR_URL = _tool_config["service_monitor_url"]
