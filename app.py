from __future__ import annotations

import csv
import json
import os
import queue
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for

from fim_parser import Fim2010Parser
from fim_parser.csv_export import (
    ADAPTIVE_LLM_EXPORT_CSV,
    ADAPTIVE_LLM_EXPORT_JSON,
    EXMAN_DYNAMIC_CSV,
    OP_DYNAMIC_CSV,
    OP_HEADER,
    build_adaptive_llm_export,
    split_fim22_symptom,
    work_items_to_llm_dicts,
    write_adaptive_llm_csv,
    write_exman_csv,
    write_exman_csv_from_llm_data,
    write_op_csv,
    write_op_csv_from_llm_data,
)
from fim_parser.env_loader import load_project_env
from fim_parser.llm_analysis import (
    ANALYSIS_REPORT_JSON,
    ANALYSIS_REPORT_MD,
    CONFIDENCE_THRESHOLD,
    ParserAdaptationAnalyzer,
    build_local_parse_summary,
    compute_parse_confidence,
    detect_aircraft_type,
    write_analysis_artifacts,
)
from fim_parser import learned_patterns as _lp
from fim_parser.parser import reload_patterns
from fim_parser.vision_extraction import VisionReferenceExtractor, write_vision_csv
from fim_parser.storage import (
    count_templates as count_persisted_templates,
    create_document_record,
    create_template as create_persisted_template,
    delete_template as delete_persisted_template,
    delete_rule as delete_persisted_rule,
    get_template as get_persisted_template,
    init_storage,
    list_documents as list_persisted_documents,
    list_processing_history,
    list_rules as list_persisted_rules,
    list_templates as list_persisted_templates,
    record_processing_history,
    replace_rules_for_job,
    update_template as update_persisted_template,
    update_rule as update_persisted_rule,
    update_document_record,
    get_setting,
    set_setting,
    get_all_settings,
    normalize_proxy,
    delete_document as delete_document_record,
)


load_project_env()
init_storage()

BASE_DIR = Path(__file__).resolve().parent
GENERATED_DIR = BASE_DIR / "generated"
GENERATED_DIR.mkdir(exist_ok=True)
JOB_META_NAME = "job_meta.json"
NOT_FOUND_WORKS_MESSAGE = "Не удалось найти в PDF работы РУН/РПУН."
ROLE_LABEL = "Специалист ИДСТУ СО РАН"

JOB_STAGES: dict[str, dict[str, Any]] = {
    "queued": {"label": "Задача создана", "progress": 2, "step": 0},
    "pdf_saved": {"label": "PDF сохранен на сервере", "progress": 8, "step": 0},
    "parsing_pdf": {"label": "Локальный парсер разбирает структуру документа", "progress": 24, "step": 1},
    "writing_csv": {"label": "Формируем CSV-файлы", "progress": 48, "step": 2},
    "llm_extracting_excerpt": {"label": "Вырезаем первые 30 страниц для анализа", "progress": 62, "step": 3},
    "llm_uploading_excerpt": {"label": "Загружаем PDF-фрагмент в OpenAI", "progress": 70, "step": 3},
    "llm_requesting_analysis": {"label": "Запускаем LLM reasoning-анализ", "progress": 80, "step": 3},
    "llm_waiting_for_result": {"label": "Ожидаем завершение LLM-анализа", "progress": 88, "step": 3},
    "archiving": {"label": "Собираем итоговый архив", "progress": 95, "step": 4},
    "completed": {"label": "Результаты готовы", "progress": 100, "step": 4},
    "failed": {"label": "Обработка завершилась с ошибкой", "progress": 100, "step": 4},
    # Vision-режим
    "vision_converting_images": {"label": "Конвертируем страницы PDF в изображения", "progress": 20, "step": 1},
    "vision_uploading": {"label": "Отправляем изображения в ChatGPT Vision", "progress": 45, "step": 2},
    "vision_waiting": {"label": "Ожидаем ответ от ChatGPT Vision", "progress": 70, "step": 3},
    "vision_writing": {"label": "Сохраняем результат в CSV", "progress": 90, "step": 4},
}

app = Flask(__name__)
parser = Fim2010Parser()


@app.template_filter("pluralize")
def pluralize_filter(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if 11 <= n % 100 <= 19:
        return many
    r = n % 10
    if r == 1:
        return one
    if 2 <= r <= 4:
        return few
    return many


@app.get("/")
def index():
    return render_template(
        "index.html",
        error="",
        dashboard=build_dashboard_state(),
        role_label=ROLE_LABEL,
    )


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.errorhandler(500)
def internal_error(exc):
    import traceback
    tb = traceback.format_exc()
    app.logger.error("500 Internal Server Error:\n%s", tb)
    return jsonify({"error": "Internal Server Error", "detail": str(exc)}), 500


@app.get("/debug-error")
def debug_error():
    """Diagnostic endpoint — returns live startup/DB status."""
    import traceback
    report: dict[str, Any] = {}
    try:
        from fim_parser.storage import list_templates, list_documents, get_all_settings
        report["templates"] = len(list_templates())
        report["documents"] = len(list_documents())
        report["settings_keys"] = list(get_all_settings(["openai_api_key", "openai_model", "openai_proxy"]).keys())
        report["generated_dir"] = str(GENERATED_DIR)
        report["generated_exists"] = GENERATED_DIR.exists()
        report["status"] = "ok"
    except Exception as exc:
        report["status"] = "error"
        report["error"] = str(exc)
        report["traceback"] = traceback.format_exc()
    return jsonify(report)


@app.post("/parse")
def parse_pdf():
    expects_json = wants_json_response()
    uploaded = request.files.get("pdf_file")
    if not uploaded or not uploaded.filename:
        error_message = "Выберите PDF-файл."
        if expects_json:
            return jsonify({"error": error_message}), 400
        return (
            render_template(
                "index.html",
                error=error_message,
                dashboard=build_dashboard_state(),
                role_label=ROLE_LABEL,
            ),
            400,
        )

    pdf_bytes = uploaded.read()
    template_code, template_error = resolve_requested_template_code(request.form.get("template_code"))
    if template_error:
        if expects_json:
            return jsonify({"error": template_error}), 400
        return (
            render_template(
                "index.html",
                error=template_error,
                dashboard=build_dashboard_state(),
                role_label=ROLE_LABEL,
            ),
            400,
        )
    run_llm_analysis = request.form.get("enable_llm_analysis") == "on"
    uploaded_filename = sanitize_uploaded_filename(uploaded.filename)

    job_id, job_dir, pdf_path = create_job(
        uploaded_filename=uploaded_filename,
        pdf_bytes=pdf_bytes,
        run_llm_analysis=run_llm_analysis,
        template_code=template_code,
    )

    result_url = url_for("result", job_id=job_id)
    status_url = url_for("job_status", job_id=job_id)

    if expects_json and not app.config.get("JOB_RUN_INLINE", False):
        start_background_job(job_id, job_dir, pdf_path, run_llm_analysis, template_code)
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

    metadata = process_job(job_id, job_dir, pdf_path, run_llm_analysis, template_code)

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
        return (
            render_template(
                "index.html",
                error=error_message,
                dashboard=build_dashboard_state(),
                role_label=ROLE_LABEL,
            ),
            400,
        )

    return redirect(result_url)


# ── Vision-режим ─────────────────────────────────────────────────────────────

@app.post("/vision-parse")
def vision_parse():
    new_pdf = request.files.get("pdf_file")

    if not new_pdf or not new_pdf.filename:
        error = "Выберите PDF-документ для извлечения."
        if wants_json_response():
            return jsonify({"error": error}), 400
        return render_template("index.html", error=error,
                               dashboard=build_dashboard_state(), role_label=ROLE_LABEL), 400

    job_id = uuid.uuid4().hex[:10]
    job_dir = GENERATED_DIR / job_id
    job_dir.mkdir(exist_ok=True)

    new_pdf_name = sanitize_uploaded_filename(new_pdf.filename)
    new_pdf_path = job_dir / new_pdf_name
    new_pdf_path.write_bytes(new_pdf.read())

    aircraft_type = request.form.get("aircraft_type", "").strip()

    metadata = {
        "job_id": job_id,
        "uploaded_filename": new_pdf_name,
        "vision_mode": True,
        "aircraft_type": aircraft_type,
        "vision_rows": 0,
        "vision_columns": [],
        "error_message": "",
        "files": [],
        "created_at": iso_timestamp(),
        **stage_fields("pdf_saved"),
    }
    save_job_metadata(job_dir, metadata)
    create_document_record(
        job_id=job_id,
        filename=new_pdf_name,
        filepath=str(new_pdf_path),
        status="uploaded",
        template_code="vision",
        llm_analysis_enabled=True,
        file_size=new_pdf_path.stat().st_size,
        pages_count=try_count_pdf_pages(new_pdf_path),
    )

    status_url = url_for("job_status", job_id=job_id)
    result_url = url_for("result", job_id=job_id)

    _start_vision_background(job_id, job_dir, new_pdf_path, aircraft_type)

    if wants_json_response():
        return jsonify({"job_id": job_id, "status_url": status_url, "redirect_url": result_url}), 202
    return redirect(result_url)


def _run_vision_job(
    job_id: str,
    job_dir: Path,
    new_pdf_path: Path,
    aircraft_type: str,
) -> None:
    llm_q = _get_llm_queue(job_id)
    log_path = job_dir / "llm_log.jsonl"

    def _log(entry: dict) -> None:
        llm_q.put(entry)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _progress(stage: str) -> None:
        fields = stage_fields(stage)
        update_job_metadata(job_dir, **fields)
        _log({"type": "step", "text": JOB_STAGES.get(stage, {}).get("label", stage)})

    try:
        vision_model = get_setting("openai_model") or os.getenv("OPENAI_VISION_MODEL", "gpt-4o")
        extractor = VisionReferenceExtractor(
            model=vision_model,
            log_callback=_log,
        )

        columns, rows = extractor.extract(
            new_pdf_path=new_pdf_path,
            job_dir=job_dir,
            aircraft_type=aircraft_type,
            progress_callback=_progress,
            log_callback=_log,
        )

        _progress("vision_writing")
        csv_path = job_dir / "vision_extracted.csv"
        row_count = write_vision_csv(columns, rows, csv_path)

        zip_path = job_dir / f"vision_{job_id}.zip"
        with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(str(csv_path), csv_path.name)

        metadata = {
            "job_id": job_id,
            "uploaded_filename": new_pdf_path.name,
            "vision_mode": True,
            "aircraft_type": aircraft_type,
            "vision_rows": row_count,
            "vision_columns": columns,
            "op_rows": row_count,
            "error_message": "",
            "files": list_job_files(job_dir),
            "completed_at": iso_timestamp(),
            **stage_fields("completed"),
        }
        save_job_metadata(job_dir, metadata)
        update_document_record(job_id, status="completed", op_rows=row_count)
        record_processing_history(
            job_id=job_id,
            template_code="vision",
            rules_count=row_count,
            status="completed",
            csv_exported=True,
        )
        _close_llm_queue(job_id, "completed")

    except Exception as exc:
        fail_job(job_dir, str(exc), template_code="vision")
        _close_llm_queue(job_id, "failed")


def _start_vision_background(
    job_id: str,
    job_dir: Path,
    new_pdf_path: Path,
    aircraft_type: str,
) -> None:
    thread = threading.Thread(
        target=_run_vision_job,
        args=(job_id, job_dir, new_pdf_path, aircraft_type),
        daemon=True,
        name=f"vision-job-{job_id}",
    )
    thread.start()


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
    _hidden_names = {"llm_log.jsonl", "llm_chat.txt"}
    _hidden_suffixes = {".pdf", ".zip"}
    visible_files = [
        f for f in list_job_files(job_dir)
        if f not in _hidden_names and not any(f.endswith(s) for s in _hidden_suffixes)
    ]
    has_adaptive_csv = any(name.startswith("adaptive_") and name.endswith(".csv") for name in visible_files)
    has_op_dynamic = OP_DYNAMIC_CSV in visible_files
    has_exman_dynamic = EXMAN_DYNAMIC_CSV in visible_files
    return render_template(
        "result.html",
        job_id=job_id,
        files=visible_files,
        metadata=metadata,
        has_adaptive_csv=has_adaptive_csv,
        has_op_dynamic=has_op_dynamic,
        has_exman_dynamic=has_exman_dynamic,
        dashboard=build_dashboard_state(selected_job_id=job_id),
        role_label=ROLE_LABEL,
    )


@app.get("/download/<job_id>/<path:filename>")
def download(job_id: str, filename: str):
    file_path = GENERATED_DIR / job_id / filename
    if not file_path.exists():
        abort(404)
    return send_file(file_path, as_attachment=True, download_name=file_path.name)


@app.get("/editor/<job_id>/<file_type>")
def csv_editor_data(job_id: str, file_type: str):
    """Return CSV content as JSON {filename, headers, rows} for the in-browser editor."""
    if file_type not in ("op", "exman", "adaptive", "op_dynamic", "exman_dynamic"):
        abort(400)
    job_dir = GENERATED_DIR / job_id
    if not job_dir.exists():
        abort(404)

    metadata = load_job_metadata(job_dir)
    files = list_job_files(job_dir)
    csv_name = resolve_editor_csv_name(files, metadata, file_type)

    if not csv_name:
        return jsonify({"filename": None, "headers": [], "rows": []})

    csv_path = job_dir / csv_name
    try:
        with csv_path.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh, delimiter=";"))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    headers = rows[0] if rows else []
    data_rows = rows[1:] if len(rows) > 1 else []
    return jsonify({"filename": csv_name, "headers": headers, "rows": data_rows})


@app.post("/editor/<job_id>/<file_type>")
def csv_editor_save(job_id: str, file_type: str):
    """Persist edited CSV rows back to disk."""
    if file_type not in ("op", "exman", "adaptive", "op_dynamic", "exman_dynamic"):
        abort(400)
    job_dir = GENERATED_DIR / job_id
    if not job_dir.exists():
        abort(404)

    payload = request.get_json(silent=True)
    if not payload or "headers" not in payload or "rows" not in payload:
        return jsonify({"error": "Неверный формат данных."}), 400

    metadata = load_job_metadata(job_dir)
    files = list_job_files(job_dir)
    csv_name = resolve_editor_csv_name(files, metadata, file_type)

    if not csv_name:
        return jsonify({"error": "CSV-файл не найден."}), 404

    csv_path = job_dir / csv_name
    try:
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh, delimiter=";")
            writer.writerow(payload["headers"])
            for row in payload["rows"]:
                writer.writerow(row)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    return jsonify({"ok": True, "rows_saved": len(payload["rows"])})


def resolve_editor_csv_name(files: list[str], metadata: dict[str, Any], file_type: str) -> str:
    if file_type == "op":
        return first_matching(files, lambda n: n.startswith("op_rrj95.") and n.endswith(".csv"))
    if file_type == "exman":
        return first_matching(files, lambda n: n.startswith("exman_rrj95.") and n.endswith(".csv"))
    if file_type == "op_dynamic":
        explicit = str(metadata.get("op_dynamic_filename") or "").strip()
        return explicit if explicit and explicit in files else first_matching(files, lambda n: n == OP_DYNAMIC_CSV)
    if file_type == "exman_dynamic":
        explicit = str(metadata.get("exman_dynamic_filename") or "").strip()
        return explicit if explicit and explicit in files else first_matching(files, lambda n: n == EXMAN_DYNAMIC_CSV)

    explicit = str(metadata.get("adaptive_csv_filename") or "").strip()
    if explicit and explicit in files:
        return explicit
    return first_matching(files, lambda n: n.startswith("adaptive_") and n.endswith(".csv"))


@app.get("/llm-chat/<job_id>")
def llm_chat_log(job_id: str):
    """Return saved LLM reasoning/chat log as plain text."""
    chat_path = GENERATED_DIR / job_id / "llm_chat.txt"
    if not chat_path.exists():
        abort(404)
    return send_file(chat_path, mimetype="text/plain; charset=utf-8", as_attachment=False, download_name="llm_chat.txt")


@app.post("/save-job-template/<job_id>")
def save_job_template(job_id: str):
    """Save the LLM-adapted profile from a completed job as a named reusable template."""
    job_dir = GENERATED_DIR / job_id
    if not job_dir.exists():
        abort(404)

    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Укажите название шаблона."}), 400

    metadata = load_job_metadata(job_dir)
    if not metadata.get("llm_analysis_enabled"):
        return jsonify({"error": "LLM-анализ не был выполнен для этого документа."}), 400

    aircraft_type = str(metadata.get("aircraft_type") or "")
    description = "Сохранённый LLM-профиль"
    if aircraft_type:
        description += f" · ВС: {aircraft_type}"
    filename = str(metadata.get("uploaded_filename") or "")
    if filename:
        description += f" · {filename}"

    # Read OP CSV headers to store as template fields
    files = list_job_files(job_dir)
    op_name = first_matching(files, lambda n: n.startswith("op_rrj95.") and n.endswith(".csv"))
    field_names: list[str] = []
    if op_name:
        try:
            with (job_dir / op_name).open(encoding="utf-8-sig", newline="") as fh:
                field_names = [h.strip() for h in next(csv.reader(fh, delimiter=";"), []) if h.strip()]
        except Exception:
            pass

    code = create_persisted_template(
        name,
        type="LLM-адаптация",
        description=description,
        code=f"saved_{job_id[:8]}",
        field_names=field_names,
    )
    return jsonify({"ok": True, "code": code, "name": name})


@app.get("/llm-stream/<job_id>")
def llm_stream(job_id: str):
    """SSE endpoint — bridges the worker's llm_log queue to the browser in real-time."""
    job_dir = GENERATED_DIR / job_id
    if not job_dir.exists():
        abort(404)

    # Also replay any entries already written (handles page-refresh mid-job)
    log_path = job_dir / "llm_log.jsonl"
    existing: list[str] = []
    if log_path.exists():
        existing = [l.strip() for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]

    llm_q = _get_llm_queue(job_id)

    def generate():
        import time as _t
        # Replay history
        for line in existing:
            yield f"data: {line}\n\n"

        deadline = _t.time() + 700
        while _t.time() < deadline:
            try:
                entry = llm_q.get(timeout=1.5)
                yield f"data: {json.dumps(entry, ensure_ascii=False)}\n\n"
                if entry.get("type") == "done":
                    return
            except queue.Empty:
                meta = load_job_metadata(job_dir)
                if str(meta.get("status") or "") in ("completed", "failed"):
                    yield f"data: {json.dumps({'type': 'done', 'status': meta.get('status')})}\n\n"
                    return

    return app.response_class(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/templates/<template_code>/update")
def update_template(template_code: str):
    name = str(request.form.get("name") or "").strip()
    description = str(request.form.get("description") or "").strip()
    field_names = [
        line.strip()
        for line in str(request.form.get("fields_text") or "").splitlines()
        if line.strip()
    ]

    if not name:
        return jsonify({"error": "Укажите название шаблона."}), 400
    if not field_names:
        return jsonify({"error": "Добавьте хотя бы одно поле шаблона."}), 400

    # Preserve existing type if not submitted
    existing_tpl = get_persisted_template(template_code)
    template_type = str(request.form.get("type") or "").strip() or str(existing_tpl.get("type") or "Стандартный") if existing_tpl else str(request.form.get("type") or "Стандартный").strip()

    updated = update_persisted_template(
        template_code,
        name=name,
        type=template_type,
        description=description,
        field_names=field_names,
    )
    if not updated:
        return jsonify({"error": "Шаблон не найден или не прошел валидацию."}), 404

    template = get_persisted_template(template_code)
    if template is None:
        return jsonify({"error": "Не удалось загрузить обновленный шаблон."}), 500

    return jsonify(
        {
            "message": "Шаблон обновлен.",
            "template": build_template_card(template),
        }
    )


@app.post("/templates/<template_code>/delete")
def delete_template(template_code: str):
    if get_persisted_template(template_code) is None:
        return jsonify({"error": "Шаблон не найден."}), 404

    if count_persisted_templates() <= 1:
        return jsonify({"error": "Нужно оставить хотя бы один шаблон, потому что создание новых шаблонов отключено."}), 400

    deleted = delete_persisted_template(template_code)
    if not deleted:
        return jsonify({"error": "Не удалось удалить шаблон."}), 500

    return jsonify(
        {
            "message": "Шаблон удален.",
            "deleted_code": template_code,
        }
    )


@app.post("/knowledge/<job_id>/rules/<int:rule_id>/update")
def update_knowledge_rule(job_id: str, rule_id: int):
    condition_text = normalize_rule_value(request.form.get("condition_text"), fallback="—")
    result_text = normalize_rule_value(request.form.get("result_text"), fallback="—")
    action_text = normalize_rule_value(request.form.get("action_text"), fallback="—")
    reference_text = normalize_rule_value(request.form.get("reference_text"), fallback="—")
    step_number = normalize_rule_value(request.form.get("step_number"), fallback=str(rule_id))

    structured = split_fim22_symptom(condition_text if condition_text != "—" else "")
    updated = update_persisted_rule(
        job_id,
        rule_id,
        step_number=step_number,
        condition_text=condition_text,
        result_text=result_text,
        action_text=action_text,
        reference_text=reference_text,
        alarm_text=structured.alarm,
        bsto_source=structured.source,
        bsto_index=structured.index,
        fault_short_name=structured.short,
        documentation_text=reference_text if reference_text != "—" else "",
    )
    if not updated:
        abort(404)

    rebuild_job_exports_from_rules(job_id)
    return redirect(url_for("result", job_id=job_id) + "#knowledge")


@app.post("/knowledge/<job_id>/rules/<int:rule_id>/delete")
def delete_knowledge_rule(job_id: str, rule_id: int):
    deleted = delete_persisted_rule(job_id, rule_id)
    if not deleted:
        abort(404)

    rebuild_job_exports_from_rules(job_id)
    return redirect(url_for("result", job_id=job_id) + "#knowledge")


def process_job(
    job_id: str,
    job_dir: Path,
    pdf_path: Path,
    run_llm_analysis: bool,
    template_code: str,
) -> dict[str, Any]:
    parse_error = ""
    analysis_error = ""
    analysis_summary = ""
    analysis_compatibility = ""
    analysis_task_count = 0
    exman_rows = 0
    op_rows = 0
    adaptive_rows = 0
    op_dynamic_rows = 0
    exman_dynamic_rows = 0
    work_items = []
    profile_updated = False

    update_job_metadata(job_dir, **stage_fields("parsing_pdf"))
    update_document_record(job_id, status="running")

    # Detect aircraft family up-front so the parser can use family-specific
    # learned aliases / CID maps that were saved by previous LLM analyses.
    pre_aircraft_type = detect_aircraft_type(pdf_path) if run_llm_analysis else ""
    if pre_aircraft_type:
        reload_patterns(pre_aircraft_type)

    try:
        work_items = Fim2010Parser().parse_bytes(pdf_path.read_bytes())
    except Exception as exc:
        parse_error = str(exc)

    parse_confidence = compute_parse_confidence(work_items)
    llm_extraction_needed = run_llm_analysis and (
        not work_items or parse_confidence < CONFIDENCE_THRESHOLD
    )

    if not work_items and not run_llm_analysis:
        return fail_job(
            job_dir,
            parse_error or NOT_FOUND_WORKS_MESSAGE,
            parse_error=parse_error,
            parse_success=False,
            works=0,
            template_code=template_code,
        )

    section_code = work_items[0].document_code.split("-")[0] if work_items else "analysis"
    exman_name = f"exman_rrj95.{section_code}.csv"
    op_name = f"op_rrj95.{section_code}.csv"
    adaptive_csv_name = ADAPTIVE_LLM_EXPORT_CSV
    adaptive_json_name = ADAPTIVE_LLM_EXPORT_JSON
    exman_path = job_dir / exman_name
    op_path = job_dir / op_name
    adaptive_csv_path = job_dir / adaptive_csv_name
    adaptive_json_path = job_dir / adaptive_json_name
    op_dynamic_path = job_dir / OP_DYNAMIC_CSV
    exman_dynamic_path = job_dir / EXMAN_DYNAMIC_CSV
    zip_path = job_dir / f"rrj95_{section_code}_{job_id}.zip"

    update_job_metadata(
        job_dir,
        section_code=section_code,
        exman_filename=exman_name,
        op_filename=op_name,
        zip_filename=zip_path.name,
        parse_error=parse_error,
        works=len(work_items),
        template_code=template_code,
    )
    update_document_record(
        job_id,
        section_code=section_code,
        template_code=template_code,
        works_count=len(work_items),
    )

    llm_items: list[dict] = []

    # aircraft_type was detected pre-parse so learned family-specific patterns
    # could load. Reuse that result here instead of re-scanning the PDF.
    aircraft_type = pre_aircraft_type

    try:
        if work_items and not llm_extraction_needed:
            update_job_metadata(job_dir, **stage_fields("writing_csv"))
            exman_rows = write_exman_csv(work_items, exman_path)
            op_rows = write_op_csv(work_items, op_path)

        if run_llm_analysis:
            llm_model = get_setting("openai_model") or os.getenv("OPENAI_ANALYSIS_MODEL", "o3")
            analyzer = ParserAdaptationAnalyzer(model=llm_model)
            local_summary = build_local_parse_summary(pdf_path.name, work_items, parse_error or None)
            cb = lambda stage_key: update_job_metadata(job_dir, **stage_fields(stage_key))
            log_path  = job_dir / "llm_log.jsonl"
            chat_path = job_dir / "llm_chat.txt"
            llm_q     = _get_llm_queue(job_id)

            def llm_log(entry: dict[str, Any]) -> None:
                line = json.dumps(entry, ensure_ascii=False)
                with log_path.open("a", encoding="utf-8") as _fh:
                    _fh.write(line + "\n")
                # Also write human-readable text to chat log
                if entry.get("type") in ("reasoning", "step") and entry.get("text"):
                    with chat_path.open("a", encoding="utf-8") as _cfh:
                        _cfh.write(entry["text"])
                        if entry.get("type") == "step":
                            _cfh.write("\n")
                # Push to real-time queue for SSE
                try:
                    llm_q.put_nowait(entry)
                except Exception:
                    pass

            if llm_extraction_needed:
                # ── Single unified call: analysis + extraction + dynamic tables ─
                try:
                    report, llm_items, op_dyn, exman_dyn = analyzer.analyze_and_extract(
                        pdf_path=pdf_path,
                        job_dir=job_dir,
                        local_parse_summary=local_summary,
                        aircraft_type=aircraft_type,
                        progress_callback=cb,
                        log_callback=llm_log,
                    )
                    if llm_items:
                        update_job_metadata(job_dir, **stage_fields("writing_csv"))
                        exman_rows = write_exman_csv_from_llm_data(llm_items, exman_path)
                        op_rows = write_op_csv_from_llm_data(llm_items, op_path)
                        adaptive_columns, adaptive_rows_payload = build_adaptive_llm_export(llm_items)
                        adaptive_rows = write_adaptive_llm_csv(adaptive_columns, adaptive_rows_payload, adaptive_csv_path)
                        adaptive_json_path.write_text(
                            json.dumps(
                                {"columns": adaptive_columns, "rows": adaptive_rows_payload},
                                ensure_ascii=False,
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                    # Write dynamic tables (LLM-chosen columns)
                    if op_dyn.get("columns"):
                        op_dynamic_rows = write_adaptive_llm_csv(
                            op_dyn["columns"], op_dyn["rows"], op_dynamic_path
                        )
                    if exman_dyn.get("columns"):
                        exman_dynamic_rows = write_adaptive_llm_csv(
                            exman_dyn["columns"], exman_dyn["rows"], exman_dynamic_path
                        )
                    write_analysis_artifacts(job_dir, report)
                    analysis_summary = report.get("summary", "")
                    analysis_compatibility = report.get("compatibility_assessment", "")
                    analysis_task_count = len(report.get("rewrite_tasks", []))
                    blueprint = report.get("extraction_blueprint", {})
                    if _lp.update_from_blueprint(blueprint, family=aircraft_type, current_section_keys=set()):
                        reload_patterns(aircraft_type)
                        profile_updated = True
                except Exception as exc:
                    analysis_error = str(exc)
            else:
                # ── Analysis only (confidence is fine, extraction not needed) ─
                try:
                    report = analyzer.analyze_pdf(
                        pdf_path=pdf_path,
                        job_dir=job_dir,
                        local_parse_summary=local_summary,
                        aircraft_type=aircraft_type,
                        progress_callback=cb,
                        log_callback=llm_log,
                    )
                    write_analysis_artifacts(job_dir, report)
                    analysis_summary = report.get("summary", "")
                    analysis_compatibility = report.get("compatibility_assessment", "")
                    analysis_task_count = len(report.get("rewrite_tasks", []))
                    blueprint = report.get("extraction_blueprint", {})
                    if _lp.update_from_blueprint(blueprint, family=aircraft_type, current_section_keys=set()):
                        reload_patterns(aircraft_type)
                        profile_updated = True
                    if work_items:
                        adaptive_columns, adaptive_rows_payload = build_adaptive_llm_export(
                            work_items_to_llm_dicts(work_items)
                        )
                        adaptive_rows = write_adaptive_llm_csv(adaptive_columns, adaptive_rows_payload, adaptive_csv_path)
                        adaptive_json_path.write_text(
                            json.dumps(
                                {"columns": adaptive_columns, "rows": adaptive_rows_payload},
                                ensure_ascii=False,
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                except Exception as exc:
                    analysis_error = str(exc)

        if not work_items and not llm_items and analysis_error:
            return fail_job(
                job_dir,
                analysis_error or parse_error or NOT_FOUND_WORKS_MESSAGE,
                parse_error=parse_error,
                analysis_error=analysis_error,
                parse_success=False,
                works=0,
                section_code=section_code,
                template_code=template_code,
            )

        update_job_metadata(job_dir, **stage_fields("archiving"))
        build_zip_archive(
            job_dir,
            zip_path,
            exman_path,
            op_path,
            extra_paths=[adaptive_csv_path, adaptive_json_path, op_dynamic_path, exman_dynamic_path],
        )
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
            adaptive_rows=adaptive_rows,
            section_code=section_code,
            template_code=template_code,
        )

    metadata = load_job_metadata(job_dir)
    metadata.update(
        stage_fields("completed", status="completed"),
    )
    processing_summary = build_processing_summary(
        works=len(work_items),
        op_rows=op_rows,
        exman_rows=exman_rows,
        adaptive_rows=adaptive_rows,
        op_dynamic_rows=op_dynamic_rows,
        exman_dynamic_rows=exman_dynamic_rows,
        llm_used=bool(llm_items),
        profile_updated=profile_updated,
        aircraft_type=aircraft_type,
        parse_confidence=parse_confidence,
        analysis_task_count=analysis_task_count,
        analysis_compatibility=analysis_compatibility,
    )
    metadata.update(
        {
            "works": len(work_items),
            "exman_rows": exman_rows,
            "op_rows": op_rows,
            "parse_success": bool(work_items) or bool(llm_items),
            "parse_confidence": round(parse_confidence, 3),
            "llm_extraction_used": bool(llm_items),
            "profile_updated": profile_updated,
            "aircraft_type": aircraft_type,
            "parse_error": parse_error,
            "llm_analysis_enabled": run_llm_analysis,
            "analysis_error": analysis_error,
            "analysis_summary": analysis_summary,
            "analysis_compatibility": analysis_compatibility,
            "analysis_task_count": analysis_task_count,
            "adaptive_rows": adaptive_rows,
            "adaptive_csv_filename": adaptive_csv_name if adaptive_csv_path.exists() else "",
            "adaptive_json_filename": adaptive_json_name if adaptive_json_path.exists() else "",
            "op_dynamic_rows": op_dynamic_rows,
            "exman_dynamic_rows": exman_dynamic_rows,
            "op_dynamic_filename": OP_DYNAMIC_CSV if op_dynamic_path.exists() else "",
            "exman_dynamic_filename": EXMAN_DYNAMIC_CSV if exman_dynamic_path.exists() else "",
            "processing_summary": processing_summary,
            "error_message": "",
            "files": list_job_files(job_dir),
            "completed_at": iso_timestamp(),
            "template_code": template_code,
        }
    )
    save_job_metadata(job_dir, metadata)
    _close_llm_queue(job_id, "completed")
    update_document_record(
        job_id,
        status="completed",
        section_code=section_code,
        template_code=template_code,
        works_count=len(work_items),
        exman_rows=exman_rows,
        op_rows=op_rows,
        parse_success=int(bool(work_items) or bool(llm_items)),
    )
    store_generated_rules(job_id, job_dir, template_code)
    record_processing_history(
        job_id=job_id,
        template_code=template_code,
        rules_count=op_rows,
        status="completed",
        csv_exported=bool(exman_rows or op_rows),
    )
    return metadata


# ── Background job queue ─────────────────────────────────────────────────────
# A single worker thread drains the queue sequentially, which prevents
# concurrent SQLite writes and avoids resource contention under load.

# Per-job queues for real-time LLM stream → SSE bridging
_llm_queues: dict[str, "queue.Queue[dict]"] = {}
_llm_queues_lock = threading.Lock()


def _get_llm_queue(job_id: str) -> "queue.Queue[dict]":
    with _llm_queues_lock:
        if job_id not in _llm_queues:
            _llm_queues[job_id] = queue.Queue()
        return _llm_queues[job_id]


def _close_llm_queue(job_id: str, status: str = "completed") -> None:
    with _llm_queues_lock:
        q = _llm_queues.get(job_id)
    if q:
        q.put({"type": "done", "status": status})


_job_queue: queue.Queue = queue.Queue()
_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()


def _queue_worker() -> None:
    while True:
        item = _job_queue.get()
        if item is None:          # poison pill — stops the worker
            _job_queue.task_done()
            break
        job_id, job_dir, pdf_path, run_llm_analysis, template_code = item
        try:
            process_job(job_id, job_dir, pdf_path, run_llm_analysis, template_code)
        except Exception as exc:
            fail_job(job_dir, str(exc), template_code=template_code)
        finally:
            _job_queue.task_done()


def _ensure_worker_running() -> None:
    global _worker_thread
    with _worker_lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = threading.Thread(
                target=_queue_worker,
                daemon=True,
                name="rrj95-job-worker",
            )
            _worker_thread.start()


def start_background_job(
    job_id: str,
    job_dir: Path,
    pdf_path: Path,
    run_llm_analysis: bool,
    template_code: str,
) -> None:
    _ensure_worker_running()
    _job_queue.put((job_id, job_dir, pdf_path, run_llm_analysis, template_code))


def create_job(
    uploaded_filename: str,
    pdf_bytes: bytes,
    run_llm_analysis: bool,
    template_code: str,
) -> tuple[str, Path, Path]:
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
        "template_code": template_code,
        "files": [],
        "created_at": iso_timestamp(),
        **stage_fields("pdf_saved"),
    }
    save_job_metadata(job_dir, metadata)
    create_document_record(
        job_id=job_id,
        filename=uploaded_filename,
        filepath=str(pdf_path),
        status="uploaded",
        template_code=template_code,
        llm_analysis_enabled=run_llm_analysis,
        file_size=len(pdf_bytes),
        pages_count=try_count_pdf_pages(pdf_path),
    )
    return job_id, job_dir, pdf_path


def build_zip_archive(
    job_dir: Path,
    zip_path: Path,
    exman_path: Path,
    op_path: Path,
    *,
    extra_paths: list[Path] | None = None,
) -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if exman_path.exists():
            archive.write(exman_path, arcname=exman_path.name)
        if op_path.exists():
            archive.write(op_path, arcname=op_path.name)
        for extra_path in extra_paths or []:
            if extra_path.exists():
                archive.write(extra_path, arcname=extra_path.name)

        analysis_json = job_dir / ANALYSIS_REPORT_JSON
        if analysis_json.exists():
            archive.write(analysis_json, arcname=analysis_json.name)

        analysis_md = job_dir / ANALYSIS_REPORT_MD
        if analysis_md.exists():
            archive.write(analysis_md, arcname=analysis_md.name)


def build_processing_summary(
    *,
    works: int,
    op_rows: int,
    exman_rows: int,
    adaptive_rows: int,
    op_dynamic_rows: int,
    exman_dynamic_rows: int,
    llm_used: bool,
    profile_updated: bool,
    aircraft_type: str,
    parse_confidence: float,
    analysis_task_count: int,
    analysis_compatibility: str,
) -> dict[str, Any]:
    """Build a human-readable summary of what changed during processing.

    Returns a dict with two views:
      - lines: ordered list of {label, value, tone} entries for UI rendering
      - text: plain-text version for logs / API consumers
    """
    def line(label: str, value: str, tone: str = "info") -> dict[str, str]:
        return {"label": label, "value": value, "tone": tone}

    lines: list[dict[str, str]] = []

    if aircraft_type:
        lines.append(line("Тип ВС", aircraft_type, "muted"))

    lines.append(line("Найдено работ", str(works), "success" if works else "warning"))

    source = "LLM-извлечение" if llm_used else "локальный парсер"
    lines.append(line("Источник данных", source, "info"))

    if not llm_used:
        confidence_pct = int(round(parse_confidence * 100))
        confidence_tone = "success" if confidence_pct >= 80 else "warning" if confidence_pct >= 50 else "danger"
        lines.append(line("Уверенность парсера", f"{confidence_pct}%", confidence_tone))

    if op_rows:
        lines.append(line("Строк OP CSV", str(op_rows), "success"))
    if exman_rows:
        lines.append(line("Строк EXMAN CSV", str(exman_rows), "success"))
    if adaptive_rows:
        lines.append(line("Строк адаптивного экспорта", str(adaptive_rows), "info"))
    if op_dynamic_rows:
        lines.append(line("Строк OP Dynamic", str(op_dynamic_rows), "info"))
    if exman_dynamic_rows:
        lines.append(line("Строк EXMAN Dynamic", str(exman_dynamic_rows), "info"))

    if profile_updated:
        lines.append(line("Профиль парсера", "обновлён LLM", "purple"))

    if analysis_task_count:
        compat_label = {
            "compatible": "полная совместимость",
            "partial": "частичная совместимость",
            "needs_rewrite": "требуется адаптация",
            "unknown": "не определена",
        }.get(analysis_compatibility, analysis_compatibility or "—")
        lines.append(line("LLM-замечаний", f"{analysis_task_count} ({compat_label})", "info"))

    text_lines = [f"{item['label']}: {item['value']}" for item in lines]
    return {"lines": lines, "text": " · ".join(text_lines)}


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
    metadata["failed_at"] = iso_timestamp()
    metadata["files"] = list_job_files(job_dir)
    save_job_metadata(job_dir, metadata)
    job_id = metadata.get("job_id")
    if job_id:
        _close_llm_queue(str(job_id), "failed")
    template_code = str(metadata.get("template_code") or updates.get("template_code") or "fim2022")
    if job_id:
        update_document_record(
            str(job_id),
            status="failed",
            template_code=template_code,
            parse_success=0,
            works_count=int(metadata.get("works") or 0),
            exman_rows=int(metadata.get("exman_rows") or 0),
            op_rows=int(metadata.get("op_rows") or 0),
            section_code=str(metadata.get("section_code") or ""),
        )
        record_processing_history(
            job_id=str(job_id),
            template_code=template_code,
            rules_count=int(metadata.get("op_rows") or 0),
            status="failed",
            csv_exported=False,
        )
    return metadata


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
    temp_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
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


def resolve_requested_template_code(raw_code: Any) -> tuple[str, str]:
    templates = list_persisted_templates()
    if not templates:
        return "", "В системе нет доступных шаблонов извлечения."

    selected_code = str(raw_code or "").strip()
    available_codes = {str(template["code"]) for template in templates}
    if selected_code and selected_code not in available_codes:
        return "", "Выбранный шаблон больше недоступен. Обновите страницу и выберите шаблон заново."

    return selected_code or str(templates[0]["code"]), ""


_STORAGE_SYNCED = False


def _sync_storage_once() -> None:
    """Sync filesystem-only jobs into the database once after server start.

    Previously sync ran on every dashboard render which:
      - reimported OP CSV into the rules table on every page hit, silently
        overwriting any in-DB rule edits with the stale CSV snapshot;
      - rewrote processing_history rows, resetting processed_at;
      - made dashboard renders write-heavy and slow.
    """
    global _STORAGE_SYNCED
    if _STORAGE_SYNCED:
        return
    try:
        sync_storage_from_generated()
    finally:
        _STORAGE_SYNCED = True


def build_dashboard_state(selected_job_id: str | None = None) -> dict[str, Any]:
    _sync_storage_once()
    jobs = collect_dashboard_jobs()
    selected_job = next((job for job in jobs if job["job_id"] == selected_job_id), None)
    if selected_job is None:
        selected_job = next((job for job in jobs if job["status"] == "completed"), jobs[0] if jobs else None)
    knowledge_preview = build_rule_preview(selected_job) if selected_job else []
    knowledge_rows = build_rule_rows(selected_job) if selected_job else []

    return {
        "documents": jobs[:8],
        "history": build_history_rows(),
        "templates": build_template_cards(),
        "stats": {
            "documents_total": len(jobs),
            "processed_total": sum(1 for job in jobs if job["status"] == "completed"),
            "rules_total": sum(int(job["rules"]) for job in jobs),
        },
        "selected_job": selected_job,
        "knowledge_preview": knowledge_preview,
        "knowledge_rows": knowledge_rows,
        "export_url": selected_job["export_url"] if selected_job else "",
    }


def collect_dashboard_jobs() -> list[dict[str, Any]]:
    persisted = list_persisted_documents()
    if not persisted:
        return collect_jobs_from_filesystem()

    jobs: list[dict[str, Any]] = []
    for row in persisted:
        job_id = row["job_id"]
        job_dir = GENERATED_DIR / job_id
        files = list_job_files(job_dir) if job_dir.exists() else []
        zip_name = first_matching(files, lambda name: name.endswith(".zip"))
        csv_name = first_matching(files, lambda name: name.startswith("op_rrj95.") and name.endswith(".csv"))
        status_label, status_tone = humanize_status(str(row.get("status") or "queued"))
        meta = load_job_metadata(job_dir) if job_dir.exists() else {}
        jobs.append(
            {
                "job_id": job_id,
                "job_dir": job_dir,
                "filename": row.get("filename") or infer_uploaded_filename(files),
                "status": str(row.get("status") or "queued"),
                "status_label": status_label,
                "status_tone": status_tone,
                "rules": int(row.get("rules_count") or row.get("op_rows") or row.get("exman_rows") or row.get("works_count") or 0),
                "template_label": row.get("template_name") or infer_template_label({"llm_analysis_enabled": row.get("llm_analysis_enabled")}, str(row.get("filename") or "")),
                "date_label": format_timestamp_label(str(row.get("processed_at") or row.get("updated_at") or row.get("created_at") or "")),
                "date_sort": parse_sort_timestamp(str(row.get("processed_at") or row.get("updated_at") or row.get("created_at") or "")),
                "csv_label": "Экспортировать" if csv_name or zip_name or row.get("csv_exported") else "Нет CSV",
                "csv_tone": "info" if csv_name or zip_name or row.get("csv_exported") else "muted",
                "result_url": url_for("result", job_id=job_id),
                "export_url": url_for("download", job_id=job_id, filename=zip_name or csv_name)
                if (zip_name or csv_name)
                else "",
                "parse_confidence": meta.get("parse_confidence"),
                "profile_updated": bool(meta.get("profile_updated")),
            }
        )

    jobs.sort(key=lambda item: item["date_sort"], reverse=True)
    return jobs


def build_rule_preview(selected_job: dict[str, Any], limit: int = 6) -> list[dict[str, Any]]:
    return build_rule_rows(selected_job, limit=limit)


def build_rule_rows(selected_job: dict[str, Any], limit: int | None = None) -> list[dict[str, Any]]:
    rows = list_persisted_rules(selected_job["job_id"], limit=limit)
    if rows:
        return [
            {
                "id": row.get("id"),
                "step": row.get("step_number") or str(row.get("sort_order") or "—"),
                "condition": row.get("condition_text") or build_condition_summary(row),
                "result": row.get("result_text") or "—",
                "action": row.get("action_text") or "—",
                "reference": row.get("reference_text") or row.get("documentation_text") or "—",
                "editable": True,
            }
            for row in rows
        ]

    job_dir = selected_job.get("job_dir")
    if isinstance(job_dir, Path):
        return preview_rules_from_csv_snapshot(job_dir, limit=limit)
    return []


def preview_rules_from_csv_snapshot(job_dir: Path, limit: int | None = 6) -> list[dict[str, Any]]:
    files = list_job_files(job_dir)
    op_name = first_matching(files, lambda name: name.startswith("op_rrj95.") and name.endswith(".csv"))
    if not op_name:
        return []

    rows: list[dict[str, Any]] = []
    with (job_dir / op_name).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        for index, row in enumerate(reader, 1):
            rows.append(
                {
                    "step": str(index),
                    "condition": build_condition_summary(
                        {
                            "alarm_text": row.get(OP_HEADER[0], ""),
                            "bsto_source": row.get(OP_HEADER[1], ""),
                            "bsto_index": row.get(OP_HEADER[2], ""),
                            "fault_short_name": row.get(OP_HEADER[3], ""),
                            "work_name": row.get(OP_HEADER[6], ""),
                        }
                    ),
                    "result": row.get(OP_HEADER[7]) or "—",
                    "action": row.get(OP_HEADER[8]) or "—",
                    "reference": row.get(OP_HEADER[5]) or "—",
                    "editable": False,
                }
            )
            if limit is not None and len(rows) >= limit:
                break
    return rows


def build_condition_summary(rule: dict[str, Any]) -> str:
    parts = [
        str(rule.get("alarm_text") or "").strip(),
        str(rule.get("bsto_source") or "").strip(),
        str(rule.get("bsto_index") or "").strip(),
        str(rule.get("fault_short_name") or "").strip(),
    ]
    summary = " ".join(part for part in parts if part)
    if summary:
        return summary
    fallback = str(rule.get("condition_text") or rule.get("work_name") or "").strip()
    return fallback or "—"


def normalize_rule_value(value: Any, *, fallback: str) -> str:
    cleaned = str(value or "").strip()
    return cleaned or fallback



def collect_jobs_from_filesystem() -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for job_dir in GENERATED_DIR.iterdir():
        if not job_dir.is_dir():
            continue

        metadata = load_job_metadata(job_dir)
        if not metadata:
            continue

        files = list_job_files(job_dir)
        job_id = metadata.get("job_id") or job_dir.name
        uploaded_filename = metadata.get("uploaded_filename") or infer_uploaded_filename(files)
        status = str(metadata.get("status") or "queued")
        status_label, status_tone = humanize_status(status)
        rules = int(metadata.get("op_rows") or metadata.get("exman_rows") or metadata.get("works") or 0)
        zip_name = first_matching(files, lambda name: name.endswith(".zip"))
        csv_name = first_matching(files, lambda name: name.startswith("op_rrj95.") and name.endswith(".csv"))

        jobs.append(
            {
                "job_id": job_id,
                "job_dir": job_dir,
                "filename": uploaded_filename,
                "status": status,
                "status_label": status_label,
                "status_tone": status_tone,
                "rules": rules,
                "template_label": infer_template_label(metadata, uploaded_filename),
                "date_label": format_job_timestamp(metadata, job_dir),
                "date_sort": build_sort_timestamp(metadata, job_dir),
                "csv_label": "Экспортировать" if csv_name or zip_name else "Нет CSV",
                "csv_tone": "info" if csv_name or zip_name else "muted",
                "result_url": url_for("result", job_id=job_id),
                "export_url": url_for("download", job_id=job_id, filename=zip_name or csv_name)
                if (zip_name or csv_name)
                else "",
                "parse_confidence": metadata.get("parse_confidence"),
                "profile_updated": bool(metadata.get("profile_updated")),
            }
        )

    jobs.sort(key=lambda item: item["date_sort"], reverse=True)
    return jobs


def build_history_rows() -> list[dict[str, Any]]:
    rows = list_processing_history(limit=10)
    if not rows:
        return collect_dashboard_jobs()[:10]

    history: list[dict[str, Any]] = []
    for row in rows:
        status_label, status_tone = humanize_status(str(row.get("status") or "queued"))
        job_id = str(row["job_id"])
        job_dir = GENERATED_DIR / job_id
        files = list_job_files(job_dir) if job_dir.exists() else []
        zip_name = first_matching(files, lambda name: name.endswith(".zip"))
        csv_name = first_matching(files, lambda name: name.startswith("op_rrj95.") and name.endswith(".csv"))
        history.append(
            {
                "job_id": job_id,
                "filename": row.get("filename") or infer_uploaded_filename(files),
                "status": row.get("status") or "queued",
                "status_label": status_label,
                "status_tone": status_tone,
                "rules": int(row.get("rules_count") or 0),
                "template_label": (
                    "LLM-адаптация" if row.get("llm_analysis_enabled")
                    else row.get("template_name") or infer_template_label({}, str(row.get("filename") or ""))
                ),
                "date_label": format_timestamp_label(str(row.get("processed_at") or "")),
                "date_sort": parse_sort_timestamp(str(row.get("processed_at") or "")),
                "csv_label": "Экспортировать" if csv_name or zip_name or row.get("csv_exported") else "Нет CSV",
                "csv_tone": "info" if csv_name or zip_name or row.get("csv_exported") else "muted",
                "result_url": url_for("result", job_id=job_id),
                "export_url": url_for("download", job_id=job_id, filename=zip_name or csv_name)
                if (zip_name or csv_name)
                else "",
            }
        )
    return history


def infer_uploaded_filename(files: list[str]) -> str:
    guessed = first_matching(files, lambda name: name.lower().endswith(".pdf"))
    return guessed or "Без названия"


def infer_template_label(metadata: dict[str, Any], uploaded_filename: str) -> str:
    if metadata.get("template_code") == "autoadapt" or metadata.get("llm_analysis_enabled"):
        return "LLM-адаптация"
    if metadata.get("template_code") == "fim2022" or "2022" in uploaded_filename.lower():
        return "Гибридный профиль FIM 2022"
    return "Гибридный профиль FIM 2022"


def infer_template_code(metadata: dict[str, Any], uploaded_filename: str) -> str:
    explicit = str(metadata.get("template_code") or "").strip()
    if explicit:
        return explicit
    if metadata.get("llm_analysis_enabled"):
        return "autoadapt"
    if "2022" in uploaded_filename.lower():
        return "fim2022"
    return "fim2022"


def humanize_status(status: str) -> tuple[str, str]:
    return {
        "completed": ("Обработан", "success"),
        "failed": ("Ошибка", "danger"),
        "running": ("В работе", "info"),
        "queued": ("Ожидает", "warning"),
    }.get(status, ("Ожидает", "warning"))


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


def store_generated_rules(job_id: str, job_dir: Path, template_code: str) -> None:
    replace_rules_for_job(job_id, parse_rules_from_op_csv(job_dir), template_code)


def parse_rules_from_op_csv(job_dir: Path) -> list[dict[str, str]]:
    files = list_job_files(job_dir)
    op_name = first_matching(files, lambda name: name.startswith("op_rrj95.") and name.endswith(".csv"))
    if not op_name:
        return []

    rules: list[dict[str, str]] = []
    with (job_dir / op_name).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        for index, row in enumerate(reader, 1):
            alarm_text = row.get(OP_HEADER[0], "")
            bsto_source = row.get(OP_HEADER[1], "")
            bsto_index = row.get(OP_HEADER[2], "")
            fault_short_name = row.get(OP_HEADER[3], "")
            system_name = row.get(OP_HEADER[7], "")
            documentation_text = row.get(OP_HEADER[8], "")
            work_name = row.get(OP_HEADER[9], "")
            result_text = row.get(OP_HEADER[10]) or "—"
            action_text = row.get(OP_HEADER[11]) or "—"
            rules.append(
                {
                    "step_number": str(index),
                    "condition_text": build_condition_summary(
                        {
                            "alarm_text": alarm_text,
                            "bsto_source": bsto_source,
                            "bsto_index": bsto_index,
                            "fault_short_name": fault_short_name,
                            "work_name": work_name,
                        }
                    ),
                    "result_text": result_text,
                    "action_text": action_text,
                    "reference_text": documentation_text or "—",
                    "alarm_text": alarm_text,
                    "bsto_source": bsto_source,
                    "bsto_index": bsto_index,
                    "fault_short_name": fault_short_name,
                    "system_name": system_name,
                    "documentation_text": documentation_text,
                    "work_name": work_name,
                    "sort_order": index,
                }
            )
    return rules


def rebuild_job_exports_from_rules(job_id: str) -> None:
    job_dir = GENERATED_DIR / job_id
    if not job_dir.exists():
        return

    metadata = load_job_metadata(job_dir)
    rules = list_persisted_rules(job_id)
    files = list_job_files(job_dir)
    op_name = str(metadata.get("op_filename") or first_matching(files, lambda name: name.startswith("op_rrj95.") and name.endswith(".csv")))
    if not op_name:
        section_code = str(metadata.get("section_code") or "analysis")
        op_name = f"op_rrj95.{section_code}.csv"
    op_path = job_dir / op_name
    op_rows = write_rules_snapshot_csv(op_path, rules)

    exman_name = str(metadata.get("exman_filename") or first_matching(files, lambda name: name.startswith("exman_rrj95.") and name.endswith(".csv")))
    zip_name = str(metadata.get("zip_filename") or first_matching(files, lambda name: name.endswith(".zip")))
    if not zip_name:
        section_code = str(metadata.get("section_code") or "analysis")
        zip_name = f"rrj95_{section_code}_{job_id}.zip"
    zip_path = job_dir / zip_name
    exman_path = job_dir / exman_name if exman_name else job_dir / "__missing_exman__.csv"
    build_zip_archive(job_dir, zip_path, exman_path, op_path)

    template_code = infer_template_code(metadata, str(metadata.get("uploaded_filename") or ""))
    update_job_metadata(
        job_dir,
        op_filename=op_name,
        zip_filename=zip_name,
        op_rows=op_rows,
        files=list_job_files(job_dir),
        template_code=template_code,
    )
    update_document_record(job_id, op_rows=op_rows, template_code=template_code)
    record_processing_history(
        job_id=job_id,
        template_code=template_code,
        rules_count=op_rows,
        status=str(metadata.get("status") or "completed"),
        csv_exported=True,
    )


def write_rules_snapshot_csv(path: Path, rules: list[dict[str, Any]]) -> int:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(OP_HEADER)
        for rule in rules:
            writer.writerow(
                [
                    rule.get("alarm_text", ""),
                    rule.get("bsto_source", ""),
                    rule.get("bsto_index", ""),
                    rule.get("fault_short_name", ""),
                    "",
                    "",
                    "",
                    rule.get("system_name", ""),
                    rule.get("documentation_text") or rule.get("reference_text", ""),
                    rule.get("work_name", ""),
                    rule.get("result_text", ""),
                    rule.get("action_text", ""),
                ]
            )
    return len(rules)


def sync_storage_from_generated() -> None:
    for job_dir in GENERATED_DIR.iterdir():
        if not job_dir.is_dir():
            continue

        metadata = load_job_metadata(job_dir)
        if not metadata:
            continue

        files = list_job_files(job_dir)
        job_id = str(metadata.get("job_id") or job_dir.name)
        filename = str(metadata.get("uploaded_filename") or infer_uploaded_filename(files))
        pdf_name = first_matching(files, lambda name: name.lower().endswith(".pdf"))
        pdf_path = job_dir / pdf_name if pdf_name else job_dir / filename
        template_code = infer_template_code(metadata, filename)

        create_document_record(
            job_id=job_id,
            filename=filename,
            filepath=str(pdf_path),
            status=str(metadata.get("status") or "queued"),
            template_code=template_code,
            llm_analysis_enabled=bool(metadata.get("llm_analysis_enabled")),
            file_size=pdf_path.stat().st_size if pdf_path.exists() else 0,
            pages_count=try_count_pdf_pages(pdf_path) if pdf_path.exists() else None,
        )
        update_document_record(
            job_id,
            section_code=str(metadata.get("section_code") or ""),
            works_count=int(metadata.get("works") or 0),
            exman_rows=int(metadata.get("exman_rows") or 0),
            op_rows=int(metadata.get("op_rows") or 0),
            parse_success=int(bool(metadata.get("parse_success"))),
            template_code=template_code,
            status=str(metadata.get("status") or "queued"),
        )

        if any(name.startswith("op_rrj95.") and name.endswith(".csv") for name in files):
            store_generated_rules(job_id, job_dir, template_code)

        if metadata.get("status"):
            record_processing_history(
                job_id=job_id,
                template_code=template_code,
                rules_count=int(metadata.get("op_rows") or 0),
                status=str(metadata.get("status") or "queued"),
                csv_exported=any(
                    name.endswith(".zip") or (name.startswith("op_rrj95.") and name.endswith(".csv"))
                    for name in files
                ),
            )


def first_matching(files: list[str], predicate: Callable[[str], bool]) -> str:
    for name in files:
        if predicate(name):
            return name
    return ""


def iso_timestamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def build_template_cards() -> list[dict[str, Any]]:
    return [build_template_card(template) for template in list_persisted_templates()]


def build_template_card(template: dict[str, Any]) -> dict[str, Any]:
    field_names = [
        str(field.get("name") or "").strip()
        for field in template.get("fields", [])
        if str(field.get("name") or "").strip()
    ]
    fields_count = int(template.get("fields_count") or len(field_names))
    return {
        "id": str(template["code"]),
        "code": str(template["code"]),
        "title": str(template["name"]),
        "kind": str(template["type"]),
        "fields": f"{fields_count} полей",
        "fields_count": fields_count,
        "description": str(template.get("description") or ""),
        "field_names": field_names,
    }



# ── Settings API ───────────────────────────────────────────────────────────────

@app.get("/api/settings")
def api_get_settings():
    s = get_all_settings(["openai_api_key", "openai_proxy", "openai_model"])
    raw_key = s.get("openai_api_key", "") or os.getenv("OPENAI_API_KEY", "")
    hint = ""
    if raw_key and len(raw_key) >= 8:
        hint = raw_key[:7] + "…" + raw_key[-4:]
    return jsonify({
        "api_key_set": bool(raw_key),
        "api_key_hint": hint,
        "proxy": s.get("openai_proxy", "") or os.getenv("OPENAI_PROXY", ""),
        "model": s.get("openai_model", "") or os.getenv("OPENAI_ANALYSIS_MODEL", ""),
    })


@app.post("/api/settings")
def api_save_settings():
    data = request.get_json(force=True, silent=True) or {}
    key_val = str(data.get("api_key", "")).strip()
    if key_val and "…" not in key_val:
        set_setting("openai_api_key", key_val)
    proxy_val = normalize_proxy(str(data.get("proxy", "")))
    set_setting("openai_proxy", proxy_val)
    model_val = str(data.get("model", "")).strip()
    if model_val:
        set_setting("openai_model", model_val)
    return jsonify({"ok": True})


@app.post("/api/openai/test")
def api_test_openai():
    try:
        import httpx as _hx
    except ImportError:
        return jsonify({"ok": False, "error": "httpx не установлен"}), 500
    api_key = get_setting("openai_api_key") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        return jsonify({"ok": False, "error": "API ключ не настроен"})
    proxy = get_setting("openai_proxy") or os.getenv("OPENAI_PROXY")
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        kw: dict = {"timeout": 12, "headers": headers}
        if proxy:
            kw["proxy"] = proxy
        with _hx.Client(**kw) as client:
            resp = client.get("https://api.openai.com/v1/models")
        if resp.status_code == 200:
            ids = sorted({m["id"] for m in resp.json().get("data", [])
                          if "gpt" in m.get("id", "").lower()})[:8]
            return jsonify({"ok": True, "message": "Соединение успешно", "models": ids})
        err = resp.json().get("error", {}).get("message", f"HTTP {resp.status_code}")
        return jsonify({"ok": False, "error": err})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)})


@app.post("/jobs/<job_id>/delete")
def delete_job(job_id: str):
    import shutil
    job_dir = GENERATED_DIR / job_id
    had_dir = job_dir.exists()
    if had_dir:
        shutil.rmtree(str(job_dir), ignore_errors=True)
    deleted = delete_document_record(job_id)
    if not had_dir and not deleted:
        return jsonify({"error": "Задача не найдена."}), 404
    return jsonify({"ok": True, "job_id": job_id})


@app.get("/api/openai/usage")
def api_openai_usage():
    try:
        import httpx as _hx
    except ImportError:
        return jsonify({"error": "httpx не установлен"}), 500
    api_key = get_setting("openai_api_key") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        return jsonify({"error": "API ключ не настроен"}), 400
    proxy = get_setting("openai_proxy") or os.getenv("OPENAI_PROXY")
    today = datetime.now()
    start = today.replace(day=1).strftime("%Y-%m-%d")
    end = today.strftime("%Y-%m-%d")
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        kw: dict[str, Any] = {"timeout": 20, "headers": headers}
        if proxy:
            kw["proxy"] = proxy
        with _hx.Client(**kw) as client:
            u = client.get(
                "https://api.openai.com/v1/usage",
                params={"date": today.strftime("%Y-%m-%d")},
            )
            # Fallback: legacy billing endpoint (older accounts)
            if u.status_code in (401, 403, 404):
                u = client.get(
                    "https://api.openai.com/v1/dashboard/billing/usage",
                    params={"start_date": start, "end_date": end},
                )
            s = client.get("https://api.openai.com/v1/dashboard/billing/subscription")

        if u.status_code not in (200, 404):
            return jsonify({"error": f"OpenAI вернул {u.status_code}: {u.text[:200]}"}), 502

        usage = u.json() if u.status_code == 200 else {}
        sub   = s.json() if s.status_code == 200 else {}

        # New usage API returns {"object":"list","data":[...]}
        # Legacy returns {"total_usage": <cents>}
        if "data" in usage:
            cents = sum(
                float(item.get("cost", 0) or 0) * 100
                for item in usage.get("data", [])
            )
        else:
            cents = float(usage.get("total_usage", 0) or 0)

        limit = sub.get("hard_limit_usd") or sub.get("system_hard_limit_usd")
        return jsonify({
            "used_usd":      round(cents / 100, 4),
            "limit_usd":     float(limit) if limit is not None else None,
            "remaining_usd": round(float(limit) - cents / 100, 4) if limit is not None else None,
            "period_start":  start,
            "period_end":    end,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG") == "1",
    )
