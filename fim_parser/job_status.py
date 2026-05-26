from __future__ import annotations

from typing import Any


NOT_FOUND_WORKS_MESSAGE = "Не удалось найти в PDF работы РУН/РПУН."
LOCAL_TEMPLATE_MISMATCH_MESSAGE = (
    "Шаблон не подошёл к документу. Выберите другой шаблон или запустите LLM-адаптацию вручную."
)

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
}


def stage_fields(stage_key: str, *, status: str = "running") -> dict[str, Any]:
    stage = JOB_STAGES[stage_key]
    return {
        "status": status,
        "stage_key": stage_key,
        "stage_label": stage["label"],
        "progress": stage["progress"],
        "progress_step": stage["step"],
    }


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
    local_template_name: str = "",
) -> dict[str, Any]:
    def line(label: str, value: str, tone: str = "info") -> dict[str, str]:
        return {"label": label, "value": value, "tone": tone}

    lines: list[dict[str, str]] = []

    if aircraft_type:
        lines.append(line("Тип ВС", aircraft_type, "muted"))

    lines.append(line("Найдено работ", str(works), "success" if works else "warning"))

    source = (
        f"локальный шаблон: {local_template_name}"
        if local_template_name and not llm_used
        else "LLM-извлечение" if llm_used else "локальный парсер"
    )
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
