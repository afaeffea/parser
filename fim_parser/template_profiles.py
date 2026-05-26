from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def decode_parser_profile(template: dict[str, Any] | None) -> dict[str, Any]:
    if not template:
        return {}
    raw = str(template.get("parser_profile_json") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def load_job_extraction_blueprint(job_dir: Path, report_filename: str) -> tuple[dict[str, Any], str]:
    report_path = job_dir / report_filename
    if not report_path.exists():
        return {}, "Нет данных для локального шаблона: LLM-отчёт не найден."
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception:
        return {}, "Нет данных для локального шаблона: LLM-отчёт повреждён."
    blueprint = report.get("extraction_blueprint") if isinstance(report, dict) else None
    if not isinstance(blueprint, dict) or not blueprint:
        return {}, "Нет данных для локального шаблона: extraction_blueprint отсутствует."
    return blueprint, ""
