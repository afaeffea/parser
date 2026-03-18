from __future__ import annotations

import json
import os
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Any

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for

from fim_parser import Fim2010Parser
from fim_parser.csv_export import write_exman_csv, write_op_csv
from fim_parser.env_loader import load_project_env
from fim_parser.llm_analysis import (
    ANALYSIS_REPORT_JSON,
    ANALYSIS_REPORT_MD,
    ParserAdaptationAnalyzer,
    build_local_parse_summary,
    write_analysis_artifacts,
)


load_project_env()

BASE_DIR = Path(__file__).resolve().parent
GENERATED_DIR = BASE_DIR / "generated"
GENERATED_DIR.mkdir(exist_ok=True)
JOB_META_NAME = "job_meta.json"
NOT_FOUND_WORKS_MESSAGE = "Не удалось найти в PDF работы РУН/РПУН."

JOB_STAGES: dict[str, dict[str, Any]] = {
    "queued": {"label": "Задача создана", "progress": 2, "step": 0},
    "pdf_saved": {"label": "PDF сохранен на сервере", "progress": 8, "step": 0},
    "parsing_pdf": {"label": "Локальный парсер разбирает структуру документа", "progress": 24, "step": 1},
    "writing_csv": {"label": "Формируем CSV-файлы", "progress": 48, "step": 2},
    "llm_extracting_excerpt": {"label": "Вырезаем первые 30 страниц для анализа", "progress": 62, "step": 3},
    "llm_uploading_excerpt": {"label": "Загружаем PDF-фрагмент в OpenAI", "progress": 70, "step": 3},
    "llm_requesting_analysis": {"label": "Запускаем GPT-5.4 reasoning-анализ", "progress": 80, "step": 3},
    "llm_waiting_for_result": {"label": "Ожидаем завершение LLM-анализа", "progress": 88, "step": 3},
    "archiving": {"label": "Собираем итоговый архив", "progress": 95, "step": 4},
    "completed": {"label": "Результаты готовы", "progress": 100, "step": 4},
    "failed": {"label": "Обработка завершилась с ошибкой", "progress": 100, "step": 4},
}

app = Flask(__name__)
parser = Fim2010Parser()


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.post("/parse")
def parse_pdf():
    expects_json = wants_json_response()
    uploaded = request.files.get("pdf_file")
    if not uploaded or not uploaded.filename:
        error_message = "Выберите PDF-файл."
        if expects_json:
            return jsonify({"error": error_message}), 400
        return render_template("index.html", error=error_message), 400

    pdf_bytes = uploaded.read()
    run_llm_analysis = request.form.get("enable_llm_analysis") == "on"
    uploaded_filename = sanitize_uploaded_filename(uploaded.filename)

    job_id, job_dir, pdf_path = create_job(
        uploaded_filename=uploaded_filename,
        pdf_bytes=pdf_bytes,
        run_llm_analysis=run_llm_analysis,
    )

    result_url = url_for("result", job_id=job_id)
    status_url = url_for("job_status", job_id=job_id)

    if expects_json and not app.config.get("JOB_RUN_INLINE", False):
        start_background_job(job_id, job_dir, pdf_path, run_llm_analysis)
        return (
            jsonify(
                {
                    "job_id": job_id,
                    "status_url": status_url,
                    "redirect_url": result_url,
                }
            ),
            202,
        )

    metadata = process_job(job_id, job_dir, pdf_path, run_llm_analysis)

    if expects_json:
        return (
            jsonify(
                {
                    "job_id": job_id,
                    "status_url": status_url,
                    "redirect_url": result_url,
                }
            ),
            202,
        )

    if metadata.get("status") == "failed":
        error_message = metadata.get("error_message") or metadata.get("parse_error") or "Не удалось обработать документ."
        return render_template("index.html", error=error_message), 400

    return redirect(result_url)


@app.get("/status/<job_id>")
def job_status(job_id: str):
    job_dir = GENERATED_DIR / job_id
    if not job_dir.exists():
        abort(404)

    metadata = load_job_metadata(job_dir)
    if not metadata:
        abort(404)

    metadata["files"] = list_job_files(job_dir)
    metadata["result_url"] = url_for("result", job_id=job_id)
    return jsonify(metadata)


@app.get("/result/<job_id>")
def result(job_id: str):
    job_dir = GENERATED_DIR / job_id
    if not job_dir.exists():
        abort(404)

    metadata = load_job_metadata(job_dir)
    files = list_job_files(job_dir)
    return render_template(
        "result.html",
        job_id=job_id,
        files=files,
        metadata=metadata,
    )


@app.get("/download/<job_id>/<path:filename>")
def download(job_id: str, filename: str):
    file_path = GENERATED_DIR / job_id / filename
    if not file_path.exists():
        abort(404)
    return send_file(file_path, as_attachment=True, download_name=file_path.name)


def process_job(job_id: str, job_dir: Path, pdf_path: Path, run_llm_analysis: bool) -> dict[str, Any]:
    parse_error = ""
    analysis_error = ""
    analysis_summary = ""
    analysis_compatibility = ""
    analysis_task_count = 0
    exman_rows = 0
    op_rows = 0
    work_items = []

    update_job_metadata(job_dir, **stage_fields("parsing_pdf"))

    try:
        work_items = Fim2010Parser().parse_bytes(pdf_path.read_bytes())
    except Exception as exc:
        parse_error = str(exc)

    if not work_items and not run_llm_analysis:
        return fail_job(
            job_dir,
            parse_error or NOT_FOUND_WORKS_MESSAGE,
            parse_error=parse_error,
            parse_success=False,
            works=0,
        )

    section_code = work_items[0].document_code.split("-")[0] if work_items else "analysis"
    exman_name = f"exman_rrj95.{section_code}.csv"
    op_name = f"op_rrj95.{section_code}.csv"
    exman_path = job_dir / exman_name
    op_path = job_dir / op_name
    zip_path = job_dir / f"rrj95_{section_code}_{job_id}.zip"

    update_job_metadata(
        job_dir,
        section_code=section_code,
        exman_filename=exman_name,
        op_filename=op_name,
        zip_filename=zip_path.name,
        parse_error=parse_error,
        works=len(work_items),
    )

    try:
        if work_items:
            update_job_metadata(job_dir, **stage_fields("writing_csv"))
            exman_rows = write_exman_csv(work_items, exman_path)
            op_rows = write_op_csv(work_items, op_path)

        if run_llm_analysis:
            analyzer = ParserAdaptationAnalyzer()
            try:
                report = analyzer.analyze_pdf(
                    pdf_path=pdf_path,
                    job_dir=job_dir,
                    local_parse_summary=build_local_parse_summary(pdf_path.name, work_items, parse_error or None),
                    progress_callback=lambda stage_key: update_job_metadata(job_dir, **stage_fields(stage_key)),
                )
                write_analysis_artifacts(job_dir, report)
                analysis_summary = report.get("summary", "")
                analysis_compatibility = report.get("compatibility_assessment", "")
                analysis_task_count = len(report.get("rewrite_tasks", []))
            except Exception as exc:
                analysis_error = str(exc)

        if not work_items and analysis_error:
            return fail_job(
                job_dir,
                analysis_error or parse_error or NOT_FOUND_WORKS_MESSAGE,
                parse_error=parse_error,
                analysis_error=analysis_error,
                parse_success=False,
                works=0,
                section_code=section_code,
            )

        update_job_metadata(job_dir, **stage_fields("archiving"))
        build_zip_archive(job_dir, zip_path, exman_path, op_path)
    except Exception as exc:
        return fail_job(
            job_dir,
            str(exc),
            parse_error=parse_error,
            analysis_error=analysis_error,
            parse_success=bool(work_items),
            works=len(work_items),
            exman_rows=exman_rows,
            op_rows=op_rows,
            section_code=section_code,
        )

    metadata = load_job_metadata(job_dir)
    metadata.update(
        stage_fields("completed", status="completed"),
    )
    metadata.update(
        {
            "works": len(work_items),
            "exman_rows": exman_rows,
            "op_rows": op_rows,
            "parse_success": bool(work_items),
            "parse_error": parse_error,
            "llm_analysis_enabled": run_llm_analysis,
            "analysis_error": analysis_error,
            "analysis_summary": analysis_summary,
            "analysis_compatibility": analysis_compatibility,
            "analysis_task_count": analysis_task_count,
            "error_message": "",
            "files": list_job_files(job_dir),
        }
    )
    save_job_metadata(job_dir, metadata)
    return metadata


def start_background_job(job_id: str, job_dir: Path, pdf_path: Path, run_llm_analysis: bool) -> None:
    worker = threading.Thread(
        target=process_job_safely,
        args=(job_id, job_dir, pdf_path, run_llm_analysis),
        daemon=True,
        name=f"rrj95-job-{job_id}",
    )
    worker.start()


def process_job_safely(job_id: str, job_dir: Path, pdf_path: Path, run_llm_analysis: bool) -> None:
    try:
        process_job(job_id, job_dir, pdf_path, run_llm_analysis)
    except Exception as exc:
        fail_job(job_dir, str(exc))


def create_job(uploaded_filename: str, pdf_bytes: bytes, run_llm_analysis: bool) -> tuple[str, Path, Path]:
    job_id = uuid.uuid4().hex[:10]
    job_dir = GENERATED_DIR / job_id
    job_dir.mkdir(exist_ok=True)

    pdf_path = job_dir / uploaded_filename
    pdf_path.write_bytes(pdf_bytes)

    metadata = {
        "job_id": job_id,
        "uploaded_filename": uploaded_filename,
        "llm_analysis_enabled": run_llm_analysis,
        "works": 0,
        "exman_rows": 0,
        "op_rows": 0,
        "parse_success": False,
        "parse_error": "",
        "analysis_error": "",
        "analysis_summary": "",
        "analysis_compatibility": "",
        "analysis_task_count": 0,
        "error_message": "",
        "section_code": "",
        "files": [],
        **stage_fields("pdf_saved"),
    }
    save_job_metadata(job_dir, metadata)
    return job_id, job_dir, pdf_path


def build_zip_archive(job_dir: Path, zip_path: Path, exman_path: Path, op_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if exman_path.exists():
            archive.write(exman_path, arcname=exman_path.name)
        if op_path.exists():
            archive.write(op_path, arcname=op_path.name)

        analysis_json = job_dir / ANALYSIS_REPORT_JSON
        if analysis_json.exists():
            archive.write(analysis_json, arcname=analysis_json.name)

        analysis_md = job_dir / ANALYSIS_REPORT_MD
        if analysis_md.exists():
            archive.write(analysis_md, arcname=analysis_md.name)


def stage_fields(stage_key: str, *, status: str = "running") -> dict[str, Any]:
    stage = JOB_STAGES[stage_key]
    return {
        "status": status,
        "stage_key": stage_key,
        "stage_label": stage["label"],
        "progress": stage["progress"],
        "progress_step": stage["step"],
    }


def fail_job(job_dir: Path, error_message: str, **updates: Any) -> dict[str, Any]:
    metadata = load_job_metadata(job_dir)
    metadata.update(stage_fields("failed", status="failed"))
    metadata.update(updates)
    metadata["error_message"] = error_message or "Обработка завершилась с ошибкой."
    metadata["files"] = list_job_files(job_dir)
    save_job_metadata(job_dir, metadata)
    return metadata


def list_job_files(job_dir: Path) -> list[str]:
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
    metadata_path = job_dir / JOB_META_NAME
    temp_path = metadata_path.with_suffix(".tmp")
    temp_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(metadata_path)


def update_job_metadata(job_dir: Path, **updates: Any) -> dict[str, Any]:
    metadata = load_job_metadata(job_dir)
    metadata.update(updates)
    save_job_metadata(job_dir, metadata)
    return metadata


def sanitize_uploaded_filename(filename: str) -> str:
    sanitized = Path(filename).name.strip()
    return sanitized or "uploaded.pdf"


def wants_json_response() -> bool:
    requested_with = request.headers.get("X-Requested-With", "").lower()
    accept = request.headers.get("Accept", "").lower()
    return requested_with == "fetch" or "application/json" in accept


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG") == "1",
    )
