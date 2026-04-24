"""
Vision-based extraction.

Flow:
  1. Convert PDF pages → JPEG images (base64).
  2. Send images to a vision-capable model.
     The model inspects the document structure itself and decides
     column names and extraction rules — no reference document needed.
  3. Return (columns, rows) — fully dynamic.
  4. Write to a semicolon-delimited CSV.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import os
from pathlib import Path
from typing import Any, Callable

from .env_loader import load_project_env

load_project_env()

DEFAULT_VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "gpt-4o")
DEFAULT_VISION_PAGE_LIMIT = int(os.getenv("OPENAI_VISION_PAGE_LIMIT", "300"))
DEFAULT_VISION_MAX_TOKENS = int(os.getenv("OPENAI_VISION_MAX_TOKENS", "16000"))
DEFAULT_VISION_DPI = int(os.getenv("OPENAI_VISION_DPI", "100"))

VISION_OUTPUT_CSV = "vision_extracted.csv"


# ── PDF → images ─────────────────────────────────────────────────────────────

def pdf_to_base64_images(
    pdf_path: Path,
    page_limit: int,
    dpi: int = DEFAULT_VISION_DPI,
) -> list[str]:
    """
    Convert the first `page_limit` pages of a PDF to base64-encoded JPEG strings.
    Tries pypdfium2 first (no system deps), falls back to PyMuPDF (fitz).
    """
    try:
        return _images_via_pypdfium2(pdf_path, page_limit, dpi)
    except ImportError:
        pass
    try:
        return _images_via_pymupdf(pdf_path, page_limit, dpi)
    except ImportError:
        raise RuntimeError(
            "Для vision-режима нужна библиотека pypdfium2 или PyMuPDF. "
            "Установите: pip install pypdfium2"
        )


def _images_via_pypdfium2(pdf_path: Path, page_limit: int, dpi: int) -> list[str]:
    import pypdfium2 as pdfium  # type: ignore

    doc = pdfium.PdfDocument(str(pdf_path))
    scale = dpi / 72.0
    result: list[str] = []
    for i in range(min(len(doc), page_limit)):
        bitmap = doc[i].render(scale=scale, rotation=0)
        pil_img = bitmap.to_pil()
        buf = io.BytesIO()
        pil_img.save(buf, format="JPEG", quality=85)
        result.append(base64.b64encode(buf.getvalue()).decode())
    return result


def _images_via_pymupdf(pdf_path: Path, page_limit: int, dpi: int) -> list[str]:
    import fitz  # type: ignore  # PyMuPDF

    doc = fitz.open(str(pdf_path))
    mat = fitz.Matrix(dpi / 72, dpi / 72)
    result: list[str] = []
    for i in range(min(len(doc), page_limit)):
        pix = doc[i].get_pixmap(matrix=mat)
        result.append(base64.b64encode(pix.tobytes("jpeg")).decode())
    return result


# ── Prompt builder ────────────────────────────────────────────────────────────

def build_vision_prompt(aircraft_type: str = "") -> str:
    ac = aircraft_type or "неизвестный тип ВС"
    return f"""
Ты — система извлечения структурированных данных из руководств по поиску и устранению \
неисправностей (ФИМ / РПУН) воздушного судна типа "{ac}".

На изображениях — страницы документа РПУН. Твоя задача:
1. Внимательно изучи структуру документа: заголовки таблиц, колонки, повторяющиеся блоки,
   разделы работ, признаки неисправностей, действия и ссылки на документацию.
2. Самостоятельно определи набор столбцов, который наилучшим образом описывает данные.
3. Извлеки все строки данных из документа по этой схеме.

Правила:
1. Сам придумай названия столбцов (рус. или англ.) исходя из содержания документа.
2. Одна строка вывода = одна комбинация (работа × признак неисправности × шаг/причина).
3. Пустые значения — "". Не пропускай строки данных.
4. Сохраняй оригинальный язык значений (рус. / англ. / смешанный).
5. Не придумывай данные — только то, что явно видно на странице.

Верни ТОЛЬКО валидный JSON без markdown и объяснений:
{{
  "columns": ["столбец1", "столбец2", ...],
  "rows": [["знач1", "знач2", ...], ...]
}}
""".strip()


# ── Main extractor ────────────────────────────────────────────────────────────

class VisionReferenceExtractor:
    """
    Extracts structured data from a PDF purely via LLM vision.
    The model inspects the document itself and decides column names and schema.
    """

    def __init__(
        self,
        model: str = DEFAULT_VISION_MODEL,
        page_limit: int = DEFAULT_VISION_PAGE_LIMIT,
        max_tokens: int = DEFAULT_VISION_MAX_TOKENS,
        dpi: int = DEFAULT_VISION_DPI,
        log_callback: Callable[[dict], None] | None = None,
    ) -> None:
        self.model = model
        self.page_limit = page_limit
        self.max_tokens = max_tokens
        self.dpi = dpi
        self._global_log = log_callback

    def extract(
        self,
        new_pdf_path: Path,
        job_dir: Path,
        aircraft_type: str = "",
        progress_callback: Callable[[str], None] | None = None,
        log_callback: Callable[[dict], None] | None = None,
    ) -> tuple[list[str], list[list[str]]]:
        """
        Returns (columns, rows).
        columns and rows are determined entirely by the LLM from the document.
        """

        def _log(text: str) -> None:
            if log_callback:
                log_callback({"type": "step", "text": text})

        # 1. Convert PDF to images
        if progress_callback:
            progress_callback("vision_converting_images")
        _log("Конвертирую страницы PDF в изображения…")
        images = pdf_to_base64_images(new_pdf_path, self.page_limit, self.dpi)
        _log(f"Документ: {len(images)} стр. готово.")

        # 2. Build API request content
        prompt_text = build_vision_prompt(aircraft_type)

        content: list[dict[str, Any]] = [
            {"type": "text", "text": prompt_text},
            {"type": "text", "text": "=== СТРАНИЦЫ ДОКУМЕНТА ==="},
        ]
        for img_b64 in images:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{img_b64}",
                        "detail": "auto",
                    },
                }
            )

        # 3. Call vision model
        if progress_callback:
            progress_callback("vision_uploading")
        _log(f"Отправляю {len(images)} страниц в {self.model}…")

        client = self._build_client()
        response = client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": content}],
            max_completion_tokens=self.max_tokens,
            response_format={"type": "json_object"},
        )

        raw = response.choices[0].message.content or ""
        _log("Ответ получен. Разбираю JSON…")

        result = json.loads(raw)
        columns: list[str] = result.get("columns") or []
        rows: list[list[str]] = result.get("rows") or []

        if not columns:
            raise RuntimeError(
                "Модель не вернула столбцы. "
                "Попробуйте ещё раз или уменьшите количество страниц."
            )
        _log(f"Итого: {len(rows)} строк, {len(columns)} столбцов.")

        return columns, rows

    def _build_client(self) -> Any:
        from .storage import get_setting as _gs

        api_key = _gs("openai_api_key") or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError(
                "Не найден OPENAI_API_KEY. Укажите ключ в разделе Настройки."
            )
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise RuntimeError(
                "Не установлена библиотека openai."
            ) from exc

        proxy = _gs("openai_proxy") if hasattr(_gs, "__call__") else None
        if proxy:
            import httpx as _httpx  # type: ignore
            return OpenAI(api_key=api_key, http_client=_httpx.Client(proxy=proxy))
        return OpenAI(api_key=api_key)


# ── CSV writer ────────────────────────────────────────────────────────────────

def write_vision_csv(
    columns: list[str],
    rows: list[list[str]],
    path: Path,
) -> int:
    """Write dynamic-column semicolon CSV from vision extraction results."""
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(columns)
        for row in rows:
            padded = list(row) + [""] * max(0, len(columns) - len(row))
            writer.writerow(padded[: len(columns)])
    return len(rows)
