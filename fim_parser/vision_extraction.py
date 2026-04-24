"""
Vision-based reference extraction.

Flow:
  1. Convert reference PDF pages → JPEG images (base64).
  2. Read reference Excel → column names + N sample rows.
  3. Convert new PDF pages → JPEG images (base64).
  4. Send everything to a vision-capable model with a prompt that says:
     "Here is an example document + its correct extracted table.
      Now extract the same way from the new document.
      If you find data that has no matching column, add a new one."
  5. Return (columns, rows) — dynamic, not hardcoded.
  6. Write to a semicolon-delimited CSV.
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
DEFAULT_VISION_PAGE_LIMIT = int(os.getenv("OPENAI_VISION_PAGE_LIMIT", "15"))
DEFAULT_VISION_REF_PAGES = int(os.getenv("OPENAI_VISION_REF_PAGES", "8"))
DEFAULT_VISION_REF_ROWS = int(os.getenv("OPENAI_VISION_REF_ROWS", "6"))
DEFAULT_VISION_MAX_TOKENS = int(os.getenv("OPENAI_VISION_MAX_TOKENS", "16000"))
DEFAULT_VISION_DPI = int(os.getenv("OPENAI_VISION_DPI", "150"))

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


# ── Reference Excel reader ────────────────────────────────────────────────────

def read_reference_excel(
    excel_path: Path,
    max_sample_rows: int = DEFAULT_VISION_REF_ROWS,
) -> tuple[list[str], list[list[str]]]:
    """
    Returns (column_names, sample_rows).
    Supports .xlsx / .xls / .csv.
    """
    suffix = excel_path.suffix.lower()
    if suffix == ".csv":
        return _read_reference_csv(excel_path, max_sample_rows)

    try:
        import openpyxl  # type: ignore
    except ImportError:
        raise RuntimeError(
            "Для чтения Excel нужна библиотека openpyxl: pip install openpyxl"
        )

    wb = openpyxl.load_workbook(str(excel_path), read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    if not rows:
        return [], []

    columns = [str(c or "").strip() for c in rows[0]]
    sample = [
        [str(cell or "").strip() for cell in row]
        for row in rows[1 : 1 + max_sample_rows]
    ]
    return columns, sample


def _read_reference_csv(
    csv_path: Path,
    max_sample_rows: int,
) -> tuple[list[str], list[list[str]]]:
    with csv_path.open(encoding="utf-8-sig") as fh:
        reader = csv.reader(fh, delimiter=";")
        all_rows = list(reader)
    if not all_rows:
        return [], []
    return all_rows[0], all_rows[1 : 1 + max_sample_rows]


# ── Prompt builder ────────────────────────────────────────────────────────────

def build_vision_prompt(
    ref_columns: list[str],
    ref_sample_rows: list[list[str]],
    aircraft_type: str = "",
) -> str:
    ac = aircraft_type or "неизвестный тип ВС"
    sample_lines = "\n".join(
        f"  Строка {i + 1}: {dict(zip(ref_columns, row))}"
        for i, row in enumerate(ref_sample_rows)
    )
    columns_json = json.dumps(ref_columns, ensure_ascii=False)

    return f"""
Ты — система извлечения структурированных данных из руководств по поиску и устранению \
неисправностей (ФИМ / РПУН) воздушного судна типа "{ac}".

═══════════════════════════════════════════════════════
ЧАСТЬ 1 — ЭТАЛОН (REFERENCE)
═══════════════════════════════════════════════════════
Первая группа изображений — страницы ЭТАЛОННОГО документа.
Из этого документа уже извлечены данные. Столбцы таблицы:
{columns_json}

Несколько примеров строк из эталонного вывода:
{sample_lines}

Изучи: какой визуальный элемент страницы попадает в какой столбец.

═══════════════════════════════════════════════════════
ЧАСТЬ 2 — НОВЫЙ ДОКУМЕНТ
═══════════════════════════════════════════════════════
Вторая группа изображений — страницы НОВОГО документа.
Извлеки из него данные по тем же правилам.

Правила:
1. Используй те же столбцы в том же порядке, что в эталоне.
2. Если в новом документе есть данные, которым НЕТ подходящего столбца в эталоне —
   добавь новый столбец с понятным названием (рус. или англ.) в конец списка.
3. Одна строка вывода = одна комбинация (работа × признак неисправности × шаг/причина).
4. Пустые значения — "". Не пропускай строки данных.
5. Сохраняй оригинальный язык значений (рус. / англ. / смешанный).
6. Не придумывай данные — только то, что явно видно на странице.

Верни ТОЛЬКО валидный JSON без markdown и объяснений:
{{
  "columns": ["столбец1", "столбец2", ...],
  "rows": [["знач1", "знач2", ...], ...]
}}
""".strip()


# ── Main extractor ────────────────────────────────────────────────────────────

class VisionReferenceExtractor:
    """
    Extracts structured data from a new PDF by showing GPT-4o a reference
    document + its pre-extracted Excel so the model learns the output schema.
    """

    def __init__(
        self,
        model: str = DEFAULT_VISION_MODEL,
        page_limit: int = DEFAULT_VISION_PAGE_LIMIT,
        ref_pages: int = DEFAULT_VISION_REF_PAGES,
        ref_sample_rows: int = DEFAULT_VISION_REF_ROWS,
        max_tokens: int = DEFAULT_VISION_MAX_TOKENS,
        dpi: int = DEFAULT_VISION_DPI,
        log_callback: Callable[[dict], None] | None = None,
    ) -> None:
        self.model = model
        self.page_limit = page_limit
        self.ref_pages = ref_pages
        self.ref_sample_rows = ref_sample_rows
        self.max_tokens = max_tokens
        self.dpi = dpi
        self._global_log = log_callback

    def extract(
        self,
        new_pdf_path: Path,
        reference_pdf_path: Path,
        reference_excel_path: Path,
        job_dir: Path,
        aircraft_type: str = "",
        progress_callback: Callable[[str], None] | None = None,
        log_callback: Callable[[dict], None] | None = None,
    ) -> tuple[list[str], list[list[str]]]:
        """
        Returns (columns, rows).
        columns — dynamic: reference columns + any extras the model found.
        rows    — list of string lists, one per data row.
        """

        def _log(text: str) -> None:
            if log_callback:
                log_callback({"type": "step", "text": text})

        # 1. Read reference Excel
        _log("Читаю эталонный Excel…")
        ref_columns, ref_rows = read_reference_excel(
            reference_excel_path, self.ref_sample_rows
        )
        if not ref_columns:
            raise RuntimeError(
                f"Эталонный файл пуст или не читается: {reference_excel_path.name}"
            )
        _log(
            f"Эталон: {len(ref_columns)} столбцов, "
            f"{len(ref_rows)} строк-примеров."
        )

        # 2. Convert PDFs to images
        if progress_callback:
            progress_callback("vision_converting_images")
        _log("Конвертирую страницы эталонного PDF в изображения…")
        ref_images = pdf_to_base64_images(reference_pdf_path, self.ref_pages, self.dpi)
        _log(f"Эталон: {len(ref_images)} стр. готово.")

        _log("Конвертирую страницы нового PDF…")
        new_images = pdf_to_base64_images(new_pdf_path, self.page_limit, self.dpi)
        _log(f"Новый документ: {len(new_images)} стр. готово.")

        # 3. Build API request content
        prompt_text = build_vision_prompt(ref_columns, ref_rows, aircraft_type)

        content: list[dict[str, Any]] = [
            {"type": "text", "text": prompt_text},
            {"type": "text", "text": "=== ЭТАЛОННЫЙ ДОКУМЕНТ — СТРАНИЦЫ ==="},
        ]
        for img_b64 in ref_images:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{img_b64}",
                        "detail": "high",
                    },
                }
            )

        content.append({"type": "text", "text": "=== НОВЫЙ ДОКУМЕНТ — СТРАНИЦЫ ==="})
        for img_b64 in new_images:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{img_b64}",
                        "detail": "high",
                    },
                }
            )

        # 4. Call vision model
        if progress_callback:
            progress_callback("vision_requesting_extraction")
        _log(
            f"Отправляю {len(ref_images) + len(new_images)} страниц "
            f"в {self.model}…"
        )

        client = self._build_client()
        response = client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": content}],
            max_tokens=self.max_tokens,
            response_format={"type": "json_object"},
        )

        raw = response.choices[0].message.content or ""
        _log("Ответ получен. Разбираю JSON…")

        result = json.loads(raw)
        columns: list[str] = result.get("columns") or ref_columns
        rows: list[list[str]] = result.get("rows") or []

        new_cols = [c for c in columns if c not in ref_columns]
        if new_cols:
            _log(f"Модель добавила новые столбцы: {new_cols}")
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
