from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


JOB_META_NAME = "job_meta.json"


def iso_timestamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def first_matching(files: list[str], predicate: Callable[[str], bool]) -> str:
    for name in files:
        if predicate(name):
            return name
    return ""


def list_job_files(job_dir: Path) -> list[str]:
    if not job_dir.exists():
        return []
    return sorted(
        path.name
        for path in job_dir.iterdir()
        if path.is_file() and path.name != JOB_META_NAME
    )


def load_job_metadata(job_dir: Path) -> dict[str, Any]:
    metadata_path = job_dir / JOB_META_NAME
    if not metadata_path.exists():
        return {}
    return json.loads(metadata_path.read_text(encoding="utf-8"))


def save_job_metadata(job_dir: Path, metadata: dict[str, Any]) -> None:
    snapshot = dict(metadata)
    snapshot.setdefault("created_at", iso_timestamp())
    snapshot["updated_at"] = iso_timestamp()
    metadata_path = job_dir / JOB_META_NAME
    temp_path = metadata_path.with_suffix(".tmp")
    temp_path.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp_path.replace(metadata_path)


def update_job_metadata(job_dir: Path, **updates: Any) -> dict[str, Any]:
    metadata = load_job_metadata(job_dir)
    metadata.update(updates)
    save_job_metadata(job_dir, metadata)
    return metadata


def sanitize_uploaded_filename(filename: str) -> str:
    sanitized = Path(filename).name.strip()
    return sanitized or "uploaded.pdf"


def build_sort_timestamp(metadata: dict[str, Any], job_dir: Path) -> float:
    raw = metadata.get("completed_at") or metadata.get("updated_at") or metadata.get("created_at")
    if raw:
        try:
            return datetime.fromisoformat(str(raw)).timestamp()
        except ValueError:
            pass
    return job_dir.stat().st_mtime


def format_job_timestamp(metadata: dict[str, Any], job_dir: Path) -> str:
    return datetime.fromtimestamp(build_sort_timestamp(metadata, job_dir)).strftime("%d.%m.%Y %H:%M")


def parse_sort_timestamp(value: str) -> float:
    if value:
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            pass
    return 0.0


def format_timestamp_label(value: str) -> str:
    if value:
        try:
            return datetime.fromisoformat(value).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            pass
    return "—"


def try_count_pdf_pages(pdf_path: Path) -> int | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None

    try:
        sample = pdf_path.read_bytes()
        if not sample.startswith(b"%PDF") or b"%%EOF" not in sample[-64:]:
            return None
        return len(PdfReader(str(pdf_path)).pages)
    except Exception:
        return None
