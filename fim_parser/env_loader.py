from __future__ import annotations

import os
from pathlib import Path


PROJECT_ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
_LOADED_ENV_PATHS: set[Path] = set()


def load_project_env(env_path: Path | None = None, *, override: bool = False) -> Path | None:
    path = (env_path or PROJECT_ENV_PATH).resolve()
    if not path.exists():
        return None

    if path in _LOADED_ENV_PATHS and not override:
        return path

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        parsed = parse_env_line(raw_line)
        if parsed is None:
            continue
        key, value = parsed
        if override or key not in os.environ:
            os.environ[key] = value

    _LOADED_ENV_PATHS.add(path)
    return path


def parse_env_line(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None

    if stripped.startswith("export "):
        stripped = stripped[len("export ") :].lstrip()

    if "=" not in stripped:
        return None

    key, value = stripped.split("=", 1)
    key = key.strip()
    if not key:
        return None

    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return key, value[1:-1]

    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()

    return key, value
