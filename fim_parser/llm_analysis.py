from __future__ import annotations

import inspect
import json
import os
import re
import textwrap
import time
from pathlib import Path
from typing import Any, Callable

from . import parser as parser_module
from .env_loader import load_project_env
from .models import WorkItem


load_project_env()

DEFAULT_ANALYSIS_MODEL = os.getenv("OPENAI_ANALYSIS_MODEL", "o3")
DEFAULT_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "high")
DEFAULT_TEMPERATURE_RAW = os.getenv("OPENAI_ANALYSIS_TEMPERATURE", "0.1")
DEFAULT_PAGE_LIMIT = int(os.getenv("OPENAI_ANALYSIS_PAGE_LIMIT", "300"))
DEFAULT_TIMEOUT_SEC = int(os.getenv("OPENAI_ANALYSIS_TIMEOUT_SEC", "600"))
DEFAULT_POLL_INTERVAL_SEC = int(os.getenv("OPENAI_ANALYSIS_POLL_INTERVAL_SEC", "5"))

ANALYSIS_REPORT_JSON = "parser_adaptation_report.json"
ANALYSIS_REPORT_MD = "parser_adaptation_report.md"
ANALYSIS_EXCERPT_PDF = "analysis_excerpt.pdf"

# Pattern to locate pages with actual work/task content (fault isolation procedures).
_CONTENT_SCAN_RE = re.compile(
    r"(?:РАБОТА|Работа|WORK|TASK)\s+\d{2}[-–\u2013]\d{2}",
    re.IGNORECASE,
)

# Aircraft type fingerprints — checked in order, first match wins.
_AIRCRAFT_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"RRJ-?95|SSJ[-\s]?100|Sukhoi\s+Superjet", re.IGNORECASE), "RRJ-95 (Sukhoi Superjet 100)"),
    (re.compile(r"Boeing\s+7[0-9]{2}", re.IGNORECASE), "Boeing 7xx"),
    (re.compile(r"Airbus\s+A[0-9]{3}", re.IGNORECASE), "Airbus Axxx"),
    (re.compile(r"\bATR[-\s]?\d{2}\b", re.IGNORECASE), "ATR"),
    (re.compile(r"Embraer|ERJ[-\s]?\d{3}|E[-\s]?[12]\d{2}", re.IGNORECASE), "Embraer"),
    (re.compile(r"Bombardier|CRJ[-\s]?\d{3}", re.IGNORECASE), "Bombardier"),
]

# Confidence threshold below which LLM extraction is triggered automatically.
CONFIDENCE_THRESHOLD = float(os.getenv("PARSER_CONFIDENCE_THRESHOLD", "0.6"))

# Schema for direct work-item extraction (bypasses rule-based parsing entirely).
EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "work_items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "document_code": {"type": "string"},
                    "system_name": {"type": "string"},
                    "cas_messages": {"type": "array", "items": {"type": "string"}},
                    "sei_signals": {"type": "array", "items": {"type": "string"}},
                    "local_signals": {"type": "array", "items": {"type": "string"}},
                    "observed_faults": {"type": "array", "items": {"type": "string"}},
                    "causes": {"type": "array", "items": {"type": "string"}},
                    "preparatory_steps": {"type": "array", "items": {"type": "string"}},
                    "transitions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "step_type": {"type": "string"},
                                "current_step": {"type": "string"},
                                "result": {"type": "string"},
                                "next_step": {"type": "string"},
                            },
                            "required": ["step_type", "current_step", "result", "next_step"],
                        },
                    },
                    "resolution_confirmation_steps": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "document_code",
                    "system_name",
                    "cas_messages",
                    "sei_signals",
                    "local_signals",
                    "observed_faults",
                    "causes",
                    "preparatory_steps",
                    "transitions",
                    "resolution_confirmation_steps",
                ],
            },
        }
    },
    "required": ["work_items"],
}

# Combined schema: returns analysis report + extracted work items in one API call.
# Used by analyze_and_extract() when confidence is low.
UNIFIED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "detected_document": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "family": {"type": "string"},
                "document_code_or_title": {"type": "string"},
                "revision_or_version": {"type": "string"},
                "document_year": {"type": "string"},
                "evidence_pages": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["family", "document_code_or_title", "revision_or_version", "document_year", "evidence_pages"],
        },
        "compatibility_assessment": {"type": "string", "enum": ["compatible", "partial", "needs_rewrite", "unknown"]},
        "summary": {"type": "string"},
        "parser_match": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "can_reuse_current_work_header_logic": {"type": "boolean"},
                "can_reuse_current_section_detection": {"type": "boolean"},
                "can_reuse_current_cas_extraction": {"type": "boolean"},
                "can_reuse_current_cause_extraction": {"type": "boolean"},
                "can_reuse_current_step_tree_logic": {"type": "boolean"},
                "main_breakpoints": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "can_reuse_current_work_header_logic", "can_reuse_current_section_detection",
                "can_reuse_current_cas_extraction", "can_reuse_current_cause_extraction",
                "can_reuse_current_step_tree_logic", "main_breakpoints",
            ],
        },
        "rewrite_tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                    "parser_area": {"type": "string"},
                    "current_logic": {"type": "string"},
                    "new_document_pattern": {"type": "string"},
                    "why_it_breaks": {"type": "string"},
                    "what_to_change": {"type": "string"},
                    "suggested_code_targets": {"type": "array", "items": {"type": "string"}},
                    "suggested_regex_or_algorithm": {"type": "string"},
                    "evidence_pages": {"type": "array", "items": {"type": "integer"}},
                    "confidence": {"type": "number"},
                },
                "required": [
                    "priority", "parser_area", "current_logic", "new_document_pattern",
                    "why_it_breaks", "what_to_change", "suggested_code_targets",
                    "suggested_regex_or_algorithm", "evidence_pages", "confidence",
                ],
            },
        },
        "extraction_blueprint": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_header_patterns": {"type": "array", "items": {"type": "string"}},
                "section_heading_map": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "pdf_heading": {"type": "string"},
                            "target_field": {"type": "string"},
                            "notes": {"type": "string"},
                        },
                        "required": ["pdf_heading", "target_field", "notes"],
                    },
                },
                "cas_patterns": {"type": "array", "items": {"type": "string"}},
                "cause_patterns": {"type": "array", "items": {"type": "string"}},
                "step_markers": {"type": "array", "items": {"type": "string"}},
                "table_handling_notes": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["work_header_patterns", "section_heading_map", "cas_patterns", "cause_patterns", "step_markers", "table_handling_notes"],
        },
        "migration_plan": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "op_dynamic_table": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "columns": {"type": "array", "items": {"type": "string"}},
                "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
            },
            "required": ["columns", "rows"],
        },
        "exman_dynamic_table": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "columns": {"type": "array", "items": {"type": "string"}},
                "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
            },
            "required": ["columns", "rows"],
        },
        "work_items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "document_code": {"type": "string"},
                    "system_name": {"type": "string"},
                    "cas_messages": {"type": "array", "items": {"type": "string"}},
                    "sei_signals": {"type": "array", "items": {"type": "string"}},
                    "local_signals": {"type": "array", "items": {"type": "string"}},
                    "observed_faults": {"type": "array", "items": {"type": "string"}},
                    "causes": {"type": "array", "items": {"type": "string"}},
                    "preparatory_steps": {"type": "array", "items": {"type": "string"}},
                    "transitions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "step_type": {"type": "string"},
                                "current_step": {"type": "string"},
                                "result": {"type": "string"},
                                "next_step": {"type": "string"},
                            },
                            "required": ["step_type", "current_step", "result", "next_step"],
                        },
                    },
                    "resolution_confirmation_steps": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["document_code", "system_name", "cas_messages", "sei_signals", "local_signals", "observed_faults", "causes", "preparatory_steps", "transitions", "resolution_confirmation_steps"],
            },
        },
    },
    "required": [
        "detected_document", "compatibility_assessment", "summary", "parser_match",
        "rewrite_tasks", "extraction_blueprint", "migration_plan", "risks",
        "op_dynamic_table", "exman_dynamic_table", "work_items",
    ],
}

ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "detected_document": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "family": {"type": "string"},
                "document_code_or_title": {"type": "string"},
                "revision_or_version": {"type": "string"},
                "document_year": {"type": "string"},
                "evidence_pages": {"type": "array", "items": {"type": "integer"}},
            },
            "required": [
                "family",
                "document_code_or_title",
                "revision_or_version",
                "document_year",
                "evidence_pages",
            ],
        },
        "compatibility_assessment": {
            "type": "string",
            "enum": ["compatible", "partial", "needs_rewrite", "unknown"],
        },
        "summary": {"type": "string"},
        "parser_match": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "can_reuse_current_work_header_logic": {"type": "boolean"},
                "can_reuse_current_section_detection": {"type": "boolean"},
                "can_reuse_current_cas_extraction": {"type": "boolean"},
                "can_reuse_current_cause_extraction": {"type": "boolean"},
                "can_reuse_current_step_tree_logic": {"type": "boolean"},
                "main_breakpoints": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "can_reuse_current_work_header_logic",
                "can_reuse_current_section_detection",
                "can_reuse_current_cas_extraction",
                "can_reuse_current_cause_extraction",
                "can_reuse_current_step_tree_logic",
                "main_breakpoints",
            ],
        },
        "rewrite_tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                    "parser_area": {"type": "string"},
                    "current_logic": {"type": "string"},
                    "new_document_pattern": {"type": "string"},
                    "why_it_breaks": {"type": "string"},
                    "what_to_change": {"type": "string"},
                    "suggested_code_targets": {"type": "array", "items": {"type": "string"}},
                    "suggested_regex_or_algorithm": {"type": "string"},
                    "evidence_pages": {"type": "array", "items": {"type": "integer"}},
                    "confidence": {"type": "number"},
                },
                "required": [
                    "priority",
                    "parser_area",
                    "current_logic",
                    "new_document_pattern",
                    "why_it_breaks",
                    "what_to_change",
                    "suggested_code_targets",
                    "suggested_regex_or_algorithm",
                    "evidence_pages",
                    "confidence",
                ],
            },
        },
        "extraction_blueprint": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_header_patterns": {"type": "array", "items": {"type": "string"}},
                "section_heading_map": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "pdf_heading": {"type": "string"},
                            "target_field": {"type": "string"},
                            "notes": {"type": "string"},
                        },
                        "required": ["pdf_heading", "target_field", "notes"],
                    },
                },
                "cas_patterns": {"type": "array", "items": {"type": "string"}},
                "cause_patterns": {"type": "array", "items": {"type": "string"}},
                "step_markers": {"type": "array", "items": {"type": "string"}},
                "table_handling_notes": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "work_header_patterns",
                "section_heading_map",
                "cas_patterns",
                "cause_patterns",
                "step_markers",
                "table_handling_notes",
            ],
        },
        "migration_plan": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "detected_document",
        "compatibility_assessment",
        "summary",
        "parser_match",
        "rewrite_tasks",
        "extraction_blueprint",
        "migration_plan",
        "risks",
    ],
}


class ParserAdaptationAnalyzer:
    def __init__(
        self,
        model: str = DEFAULT_ANALYSIS_MODEL,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        temperature: float | str | None = DEFAULT_TEMPERATURE_RAW,
        page_limit: int = DEFAULT_PAGE_LIMIT,
        timeout_sec: int = DEFAULT_TIMEOUT_SEC,
        poll_interval_sec: int = DEFAULT_POLL_INTERVAL_SEC,
        background: bool = True,
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.temperature = resolve_temperature(temperature)
        self.page_limit = page_limit
        self.timeout_sec = timeout_sec
        self.poll_interval_sec = poll_interval_sec
        self.background = background

    def analyze_pdf(
        self,
        pdf_path: Path,
        job_dir: Path,
        local_parse_summary: dict[str, Any],
        aircraft_type: str = "",
        progress_callback: Callable[[str], None] | None = None,
        log_callback: Callable[[dict], None] | None = None,
    ) -> dict[str, Any]:
        def _log(text: str) -> None:
            if log_callback:
                log_callback({"type": "step", "text": text})

        if progress_callback:
            progress_callback("llm_extracting_excerpt")
        _log("Ищу страницы с заданиями в PDF…")
        excerpt_path, page_count = extract_relevant_pages(
            pdf_path,
            job_dir / ANALYSIS_EXCERPT_PDF,
            self.page_limit,
        )
        _log(f"Найдено {page_count} страниц для анализа.")

        client = self._build_client()
        if progress_callback:
            progress_callback("llm_uploading_excerpt")
        _log("Загружаю фрагмент документа в OpenAI…")
        file_id = self._upload_pdf_excerpt(client, excerpt_path)
        _log("Документ загружен. Запускаю GPT-5.4 reasoning-анализ…")

        if progress_callback:
            progress_callback("llm_requesting_analysis")

        api_payload = self._build_base_payload(
            build_analysis_prompt(local_parse_summary, page_count, aircraft_type),
            file_id,
            "parser_adaptation_report",
            ANALYSIS_SCHEMA,
        )
        response = self._run_call(client, api_payload, log_callback=log_callback, progress_callback=progress_callback)

        _log("Анализ завершён. Обрабатываю результаты…")
        payload = json.loads(extract_response_text(response))
        payload["analysis_meta"] = {
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "page_limit": page_count,
            "source_pdf": pdf_path.name,
            "excerpt_pdf": excerpt_path.name,
        }
        return payload

    def _build_client(self) -> Any:
        from .storage import get_setting as _gs
        api_key = _gs("openai_api_key") or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("Не найден OPENAI_API_KEY. Укажите ключ API в разделе Настройки.")

        try:
            from openai import OpenAI
            import httpx as _httpx
        except ImportError as exc:
            raise RuntimeError("Не установлена библиотека openai. Выполните установку зависимостей.") from exc

        proxy = _gs("openai_proxy") or os.getenv("OPENAI_PROXY")
        http_client = _httpx.Client(proxy=proxy, timeout=DEFAULT_TIMEOUT_SEC) if proxy else None
        return OpenAI(api_key=api_key, http_client=http_client)

    def _upload_pdf_excerpt(self, client: Any, excerpt_path: Path) -> str:
        with excerpt_path.open("rb") as handle:
            uploaded = client.files.create(file=handle, purpose="user_data")
        return uploaded.id

    def _build_base_payload(
        self,
        prompt_text: str,
        file_id: str,
        schema_name: str,
        schema: dict,
    ) -> dict:
        payload: dict[str, Any] = {
            "model": self.model,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": prompt_text},
                        {"type": "input_file", "file_id": file_id},
                    ],
                }
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "schema": schema,
                    "strict": True,
                }
            },
        }
        if is_reasoning_model(self.model):
            payload["reasoning"] = {"effort": self.reasoning_effort, "summary": "detailed"}
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        return payload

    def _run_call(
        self,
        client: Any,
        payload: dict,
        log_callback: Callable[[dict], None] | None = None,
        progress_callback: Callable[[str], None] | None = None,
    ) -> Any:
        """
        Execute an API call in streaming mode so that reasoning summary
        deltas are forwarded to log_callback in real-time.
        Falls back to background polling when streaming is unavailable.
        """
        # .stream() is the streaming method — strip the "stream" key and "background"
        stream_payload = {k: v for k, v in payload.items() if k not in ("background", "stream")}

        def _try_temperature(tp: dict) -> Any:
            try:
                with client.responses.stream(**tp) as stream:
                    for event in stream:
                        etype = getattr(event, "type", "") or ""
                        if etype == "response.reasoning_summary_text.delta":
                            delta = getattr(event, "delta", "") or ""
                            if delta and log_callback:
                                log_callback({"type": "reasoning", "text": delta})
                        elif etype in ("response.failed", "response.incomplete"):
                            raise RuntimeError(f"Ответ завершился с ошибкой: {etype}")
                    return stream.get_final_response()
            except TypeError:
                # .stream() unavailable in this SDK version — fall back to background polling
                if log_callback:
                    log_callback({"type": "step", "text": "Streaming недоступен, жду ответ…"})
                response = client.responses.create(**tp, background=self.background)
                if getattr(response, "status", None) not in (None, "completed") and getattr(response, "id", None):
                    if progress_callback:
                        progress_callback("llm_waiting_for_result")
                    return self._poll_response(client, response.id, progress_callback, log_callback)
                return response

        try:
            return _try_temperature(stream_payload)
        except Exception as exc:
            if self.temperature is None or not should_retry_without_temperature(exc):
                raise
            return _try_temperature({k: v for k, v in stream_payload.items() if k != "temperature"})

    def _poll_response(
        self,
        client: Any,
        response_id: str,
        progress_callback: Callable[[str], None] | None = None,
        log_callback: Callable[[dict], None] | None = None,
    ) -> Any:
        deadline = time.time() + self.timeout_sec
        poll_num = 0
        while time.time() < deadline:
            response = client.responses.retrieve(response_id)
            status = getattr(response, "status", None)
            if status in (None, "completed"):
                return response
            if status in {"failed", "cancelled", "incomplete"}:
                raise RuntimeError(f"LLM завершился со статусом: {status}")
            if progress_callback:
                progress_callback("llm_waiting_for_result")
            poll_num += 1
            if log_callback and poll_num % 3 == 1:
                elapsed = int(time.time() - (deadline - self.timeout_sec))
                log_callback({"type": "step", "text": f"Жду ответ… {elapsed} сек."})
            time.sleep(self.poll_interval_sec)
        raise TimeoutError(f"LLM не завершился за {self.timeout_sec} секунд.")

    def extract_work_items(
        self,
        pdf_path: Path,
        job_dir: Path,
        progress_callback: Callable[[str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Directly extract structured work items from a PDF when the rule-based
        parser returns no results or produces low-confidence output.

        Returns a list of raw dicts matching EXTRACTION_SCHEMA["work_items"].
        These are ready to be written to CSV via csv_export.write_*_from_llm_data().
        """
        if progress_callback:
            progress_callback("llm_extracting_excerpt")
        excerpt_path, page_count = extract_relevant_pages(
            pdf_path,
            job_dir / ANALYSIS_EXCERPT_PDF,
            self.page_limit,
        )

        client = self._build_client()
        if progress_callback:
            progress_callback("llm_uploading_excerpt")
        file_id = self._upload_pdf_excerpt(client, excerpt_path)

        if progress_callback:
            progress_callback("llm_requesting_analysis")

        request_payload: dict[str, Any] = {
            "model": self.model,
            "background": self.background,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": build_extraction_prompt(page_count)},
                        {"type": "input_file", "file_id": file_id},
                    ],
                }
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "fim_work_item_extraction",
                    "schema": EXTRACTION_SCHEMA,
                    "strict": True,
                }
            },
        }
        if is_reasoning_model(self.model):
            request_payload["reasoning"] = {"effort": self.reasoning_effort}
        if self.temperature is not None:
            request_payload["temperature"] = self.temperature

        try:
            response = client.responses.create(**request_payload)
        except Exception as exc:
            if self.temperature is None or not should_retry_without_temperature(exc):
                raise
            request_payload.pop("temperature", None)
            response = client.responses.create(**request_payload)

        if getattr(response, "status", None) not in (None, "completed") and getattr(response, "id", None):
            if progress_callback:
                progress_callback("llm_waiting_for_result")
            response = self._wait_for_response(client, response.id, progress_callback=progress_callback)

        payload = json.loads(extract_response_text(response))
        return payload.get("work_items", [])

    def analyze_and_extract(
        self,
        pdf_path: Path,
        job_dir: Path,
        local_parse_summary: dict[str, Any],
        aircraft_type: str = "",
        progress_callback: Callable[[str], None] | None = None,
        log_callback: Callable[[dict], None] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        """
        Single LLM call that returns the structural analysis report, extracted
        work items, and two dynamic tables (OP and EXMAN) with LLM-chosen columns.

        Returns: (analysis_report_dict, work_items_list, op_dynamic_table, exman_dynamic_table)
        """
        def _log(text: str) -> None:
            if log_callback:
                log_callback({"type": "step", "text": text})

        if progress_callback:
            progress_callback("llm_extracting_excerpt")
        _log("Ищу страницы с заданиями в PDF…")
        excerpt_path, page_count = extract_relevant_pages(
            pdf_path,
            job_dir / ANALYSIS_EXCERPT_PDF,
            self.page_limit,
        )
        _log(f"Найдено {page_count} страниц для анализа.")

        client = self._build_client()
        if progress_callback:
            progress_callback("llm_uploading_excerpt")
        _log("Загружаю фрагмент документа в OpenAI…")
        file_id = self._upload_pdf_excerpt(client, excerpt_path)
        _log("Документ загружен. Запускаю единый reasoning-анализ и извлечение…")

        if progress_callback:
            progress_callback("llm_requesting_analysis")

        api_payload = self._build_base_payload(
            build_unified_prompt(local_parse_summary, page_count, aircraft_type),
            file_id,
            "fim_unified_analysis",
            UNIFIED_SCHEMA,
        )
        response = self._run_call(client, api_payload, log_callback=log_callback, progress_callback=progress_callback)

        _log("Анализ и извлечение завершены. Формирую CSV…")
        payload = json.loads(extract_response_text(response))
        payload["analysis_meta"] = {
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "page_limit": page_count,
            "source_pdf": pdf_path.name,
            "excerpt_pdf": excerpt_path.name,
        }
        work_items = payload.pop("work_items", [])
        op_dynamic = payload.pop("op_dynamic_table", {"columns": [], "rows": []})
        exman_dynamic = payload.pop("exman_dynamic_table", {"columns": [], "rows": []})
        return payload, work_items, op_dynamic, exman_dynamic


def _find_content_start_page(pdf_path: Path, total_pages: int, scan_limit: int = 250) -> int:
    """
    Scan the PDF to find the first page with actual work/task content.
    Normalises CID sequences before matching so encoding quirks don't block detection.
    Returns 0-based page index (2 context pages before the first hit).
    Falls back to 0 if nothing found.
    """
    try:
        import pdfplumber as _plumber

        limit = min(scan_limit, total_pages)
        with _plumber.open(str(pdf_path)) as pdf:
            for i in range(limit):
                raw = pdf.pages[i].extract_text() or ""
                normalized = re.sub(r"\(cid:\d+\)", " ", raw)
                if _CONTENT_SCAN_RE.search(normalized):
                    return max(0, i - 2)
    except Exception:
        pass
    return 0


def extract_relevant_pages(pdf_path: Path, target_path: Path, page_limit: int) -> tuple[Path, int]:
    """
    Extract a smart window of pages starting where actual work content begins.
    Falls back to the first `page_limit` pages when no content markers are found.
    """
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:
        raise RuntimeError("Не установлена библиотека pypdf. Выполните установку зависимостей.") from exc

    reader = PdfReader(str(pdf_path))
    total_pages = len(reader.pages)
    start = _find_content_start_page(pdf_path, total_pages)
    end = min(total_pages, start + page_limit)

    writer = PdfWriter()
    for i in range(start, end):
        writer.add_page(reader.pages[i])

    with target_path.open("wb") as handle:
        writer.write(handle)

    return target_path, end - start


def detect_aircraft_type(pdf_path: Path, scan_pages: int = 10) -> str:
    """
    Scan the first few pages to identify the aircraft type.
    Returns a human-readable string, e.g. 'RRJ-95 (Sukhoi Superjet 100)'.
    """
    try:
        import pdfplumber as _plumber

        combined = ""
        with _plumber.open(str(pdf_path)) as pdf:
            limit = min(scan_pages, len(pdf.pages))
            for i in range(limit):
                combined += pdf.pages[i].extract_text() or ""
        combined = re.sub(r"\(cid:\d+\)", " ", combined)
        for pattern, name in _AIRCRAFT_PATTERNS:
            if pattern.search(combined):
                return name
    except Exception:
        pass
    return "неизвестный тип ВС"


def extract_response_text(response: Any) -> str:
    output_text = getattr(response, "output_text", None)
    if output_text is None and isinstance(response, dict):
        output_text = response.get("output_text")
    if output_text:
        return output_text

    output_items = getattr(response, "output", None) or []
    if not output_items and isinstance(response, dict):
        output_items = response.get("output", [])
    text_fragments: list[str] = []
    for item in output_items:
        content_items = getattr(item, "content", None) or []
        if not content_items and isinstance(item, dict):
            content_items = item.get("content", [])
        for content in content_items:
            text_value = getattr(content, "text", None)
            if text_value is None and isinstance(content, dict):
                text_value = content.get("text")
            if isinstance(text_value, str):
                text_fragments.append(text_value)
            elif isinstance(text_value, dict) and isinstance(text_value.get("value"), str):
                text_fragments.append(text_value["value"])

    if text_fragments:
        return "\n".join(text_fragments)

    raise RuntimeError("OpenAI не вернул текстовый JSON-ответ для анализа.")


def resolve_temperature(value: float | str | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    stripped = str(value).strip()
    if not stripped:
        return None
    return float(stripped)


def is_reasoning_model(model: str) -> bool:
    """True for o1, o1-mini, o3, o3-mini, o4-mini, etc."""
    import re
    return bool(re.match(r"^o\d", model.strip().lower()))


def should_retry_without_temperature(exc: Exception) -> bool:
    message = str(exc).lower()
    return "temperature" in message and any(
        token in message
        for token in (
            "unsupported",
            "not supported",
            "unknown parameter",
            "invalid parameter",
            "reasoning",
        )
    )


def build_analysis_prompt(
    local_parse_summary: dict[str, Any],
    page_count: int,
    aircraft_type: str = "",
) -> str:
    ac = aircraft_type or "unknown aircraft type"
    parser_snapshot = build_current_parser_logic_snapshot()
    return textwrap.dedent(
        f"""
        You are analyzing a Fault Isolation Manual (FIM / РПУН) PDF for aircraft type "{ac}".
        A fragment of {page_count} pages is attached. Use BOTH the visual page layout and
        the extracted PDF text when forming your conclusions.

        ## Current Parser Logic
        {json.dumps(parser_snapshot, indent=2)}

        ## Parser Run Result on This Document
        {json.dumps(local_parse_summary, indent=2)}

        ## Task
        Compare this document's structure against the parser logic above and answer:
        1. Assess compatibility: "compatible" (parser works as-is), "partial" (some sections
           fail or produce empty output), or "needs_rewrite" (parser extracts little or nothing).
        2. For every incompatibility, identify the exact parser function or regex pattern
           that fails and explain precisely how the document deviates from the expected pattern.
        3. Propose concrete, actionable rewrite tasks with priority HIGH / MEDIUM / LOW.
        4. Only reference pages from the attached fragment — never invent evidence.
           Populate evidence_pages for every finding.
        5. If a parser component already handles this document correctly, state that explicitly.

        ## Focus Areas
        - Work/task header format: lines starting with "Работа" or "РАБОТА" + code DD-DD-DD-DDD-DDD
        - Section headings: "Признаки неисправности", "Возможные причины",
          "Поиск и устранение неисправности", "Подтверждение устранения", etc.
        - CAS / BSTO alarm messages and surrounding text
        - Decision branches (Yes/No/fault-cleared outcomes) and step numbering style
        - Table vs. free-text layout differences
        - OCR artifacts that may confuse regexes

        Return ONLY valid JSON matching the provided schema. No prose outside JSON.
        """
    ).strip()


def build_unified_prompt(
    local_parse_summary: dict[str, Any],
    page_count: int,
    aircraft_type: str = "",
) -> str:
    """
    Prompt for the unified analyze_and_extract() call.
    Asks for both the structural analysis report and direct work-item extraction
    in a single response.
    """
    ac = aircraft_type or "unknown aircraft type"
    parser_snapshot = build_current_parser_logic_snapshot()
    return textwrap.dedent(
        f"""
        You are analyzing a Fault Isolation Manual (FIM / РПУН) for aircraft type "{ac}".
        A fragment of {page_count} pages is attached.

        ═══════════════════════════════════════════════════════
        PART 1 — STRUCTURAL ANALYSIS
        ═══════════════════════════════════════════════════════
        Compare this document's structure against the Python parser logic below.

        Current parser logic:
        {json.dumps(parser_snapshot, indent=2)}

        Parser run result on this document:
        {json.dumps(local_parse_summary, indent=2)}

        Assess compatibility: "compatible" / "partial" / "needs_rewrite" / "unknown".
        List rewrite tasks with priority HIGH / MEDIUM / LOW.
        Cite evidence_pages for every finding. Do not reference pages outside the fragment.

        ═══════════════════════════════════════════════════════
        PART 2 — WORK-ITEM EXTRACTION
        ═══════════════════════════════════════════════════════
        For EVERY WORK/TASK block (header line beginning with "Работа XX-XX-XX-XXX-XXX"
        or "РАБОТА XX-XX-XX-XXX-XXX") extract:

          document_code             — task code, format DD-DD-DD-DDD-DDD
          system_name               — system/subsystem name on lines before the task header
          cas_messages              — array of CAS / BSTO alarm texts (see formatting rule below)
          causes                    — probable causes from "Возможные причины"
          preparatory_steps         — steps from "Подготовительные работы" / "Подготовительная информация"
          transitions               — ALL decision rows from "Поиск и устранение неисправности":
              step_type               = "Поиск и устранение неисправности" (constant)
              current_step            = verbatim text of the check or action at this node
              result                  = branch label ("Да", "Нет", "Неисправность устранена", etc.)
              next_step               = verbatim text of the following action or step
          resolution_confirmation_steps — steps from "Подтверждение устранения неисправности"

        ## Extraction Rules
        - Extract ONLY what is explicitly present in the document. Do NOT infer or fabricate.
        - If a section is absent for a task, set its array to [].
        - Preserve original language (Russian / English / mixed) for all string values.
        - Capture EVERY transition row — omitting steps is worse than an incomplete result.
        - Preserve original step numbering (1., A., NOTE:, etc.) as part of the step text.

        ## CAS / BSTO Formatting Rule (CRITICAL)
        The "Признаки неисправности" table has columns: Аварийно-сигнальное сообщение,
        Источник (BSTO), ИН (BSTO), Краткое описание неисправности.
        One ALARM may correspond to multiple BSTO sub-rows (different ИН and description).

        For each top-level alarm produce ONE element in cas_messages with this exact format:

            "<ALARM_TEXT> <SOURCE_1> <INDEX_1> <DESC_1> и/или <SOURCE_2> <INDEX_2> <DESC_2> и/или ..."

        Example for "COM HF 1 FAULT" with three BSTO rows (HF1 8, HF1 9, HF1 10):
            "COM HF 1 FAULT HF1 8 Ant. Coupler Failure и/или HF1 9 Ant. Cplr Pressure Warng и/или HF1 10 Ant. Cplr Pressure Fail"

        Use the literal separator " и/или " (Russian) between BSTO sub-entries. Do not
        merge fields together with other punctuation. Keep SOURCE, INDEX and DESCRIPTION
        in that order so the downstream splitter can decompose them deterministically.

        ═══════════════════════════════════════════════════════
        PART 3 — DYNAMIC TABLE EXTRACTION
        ═══════════════════════════════════════════════════════
        Create two tables with column names you choose yourself based on the document structure.

        op_dynamic_table — operations / work procedure table:
        - Choose columns that best describe how work procedures are organised in THIS document.
        - Typical candidates: work code, system name, BSTO source, alarm index, fault description,
          procedure step, check result, next action, documentation reference, etc.
        - One row = one procedure step or transition.

        exman_dynamic_table — fault / maintenance table:
        - Choose columns that best describe fault data in THIS document.
        - Typical candidates: fault code, BSTO source, index, short description,
          SEI signal, local signal, observed fault, possible cause, documentation, system, etc.
        - One row = one fault / cause combination.

        Rules for dynamic tables:
        - Use column names in the same language as the document (Russian if mixed).
        - Do NOT copy the fixed OP_HEADER / EXMAN_HEADER names — adapt to this document.
        - Cover ALL extracted data. Empty value = "".
        - Keep rows consistent with the chosen columns (same count per row).

        Return ONLY valid JSON matching the provided schema. No markdown, no explanations.
        """
    ).strip()


def build_current_parser_logic_snapshot() -> dict[str, Any]:
    source = inspect.getsource(parser_module)
    return {
        "parser_module": "fim_parser/parser.py",
        "work_header_regex": parser_module.WORK_HEADER_RE.pattern,
        "section_header_regex": parser_module.SECTION_HEADER_RE.pattern,
        "known_sections": list(parser_module.SECTION_KEYS.keys()),
        "top_markers": [
            parser_module.TOP_MARKER_RE.pattern,
            parser_module.NUM_MARKER_RE.pattern,
            parser_module.LETTER_MARKER_RE.pattern,
            parser_module.OCR_NUM_MARKER_RE.pattern,
            parser_module.OCR_LETTER_MARKER_RE.pattern,
            parser_module.ACTION_BULLET_RE.pattern,
            parser_module.VALUE_BRANCH_RE.pattern,
        ],
        "algorithm_outline": [
            "Extract page text with pdfplumber.",
            "Drop headers and footers with regexes.",
            "Split document into work blocks by WORK_HEADER_RE.",
            "Map section headings by SECTION_KEYS.",
            "Extract CAS messages from symptom section.",
            "Extract causes and steps with marker-based heuristics.",
            "Build transitions for op/exman CSV export.",
        ],
        "source_excerpt": source[:18000],
    }


def build_local_parse_summary(
    pdf_name: str,
    work_items: list[WorkItem],
    parse_error: str | None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "pdf_name": pdf_name,
        "parse_success": not parse_error and bool(work_items),
        "parse_error": parse_error or "",
        "work_count": len(work_items),
        "document_codes": [item.document_code for item in work_items[:12]],
        "system_names": [item.system_name for item in work_items[:8]],
        "sample_cas_messages": [cas for item in work_items[:6] for cas in item.cas_messages[:2]][:12],
    }
    if work_items:
        summary["first_work_preview"] = {
            "document_code": work_items[0].document_code,
            "title": work_items[0].title,
            "system_name": work_items[0].system_name,
            "cas_messages": work_items[0].cas_messages[:4],
            "causes": work_items[0].causes[:6],
        }
    return summary


def write_analysis_artifacts(job_dir: Path, report: dict[str, Any]) -> tuple[Path, Path]:
    json_path = job_dir / ANALYSIS_REPORT_JSON
    md_path = job_dir / ANALYSIS_REPORT_MD
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_analysis_markdown(report), encoding="utf-8")
    return json_path, md_path


def render_analysis_markdown(report: dict[str, Any]) -> str:
    document = report.get("detected_document", {})
    parser_match = report.get("parser_match", {})
    rewrite_tasks = report.get("rewrite_tasks", [])
    blueprint = report.get("extraction_blueprint", {})
    meta = report.get("analysis_meta", {})

    lines = [
        "# Parser adaptation report",
        "",
        "## Document",
        f"- Family: {document.get('family', '')}",
        f"- Code or title: {document.get('document_code_or_title', '')}",
        f"- Revision or version: {document.get('revision_or_version', '')}",
        f"- Year: {document.get('document_year', '')}",
        f"- Evidence pages: {', '.join(map(str, document.get('evidence_pages', [])))}",
        "",
        "## Assessment",
        f"- Compatibility: {report.get('compatibility_assessment', '')}",
        f"- Summary: {report.get('summary', '')}",
        f"- Model: {meta.get('model', '')}",
        f"- Reasoning effort: {meta.get('reasoning_effort', '')}",
        f"- Temperature requested: {meta.get('temperature_requested', '')}",
        f"- Temperature applied: {meta.get('temperature_applied', '')}",
        f"- Page limit: {meta.get('page_limit', '')}",
        "",
        "## Parser Match",
        f"- Work headers reusable: {parser_match.get('can_reuse_current_work_header_logic', False)}",
        f"- Section detection reusable: {parser_match.get('can_reuse_current_section_detection', False)}",
        f"- CAS extraction reusable: {parser_match.get('can_reuse_current_cas_extraction', False)}",
        f"- Cause extraction reusable: {parser_match.get('can_reuse_current_cause_extraction', False)}",
        f"- Step tree reusable: {parser_match.get('can_reuse_current_step_tree_logic', False)}",
        "",
        "## Rewrite Tasks",
    ]

    if not rewrite_tasks:
        lines.append("- No rewrite tasks returned.")
    else:
        for index, task in enumerate(rewrite_tasks, 1):
            lines.extend(
                [
                    f"### Task {index}",
                    f"- Priority: {task.get('priority', '')}",
                    f"- Parser area: {task.get('parser_area', '')}",
                    f"- Current logic: {task.get('current_logic', '')}",
                    f"- New pattern: {task.get('new_document_pattern', '')}",
                    f"- Why it breaks: {task.get('why_it_breaks', '')}",
                    f"- What to change: {task.get('what_to_change', '')}",
                    f"- Code targets: {', '.join(task.get('suggested_code_targets', []))}",
                    f"- Suggested regex or algorithm: {task.get('suggested_regex_or_algorithm', '')}",
                    f"- Evidence pages: {', '.join(map(str, task.get('evidence_pages', [])))}",
                    f"- Confidence: {task.get('confidence', '')}",
                    "",
                ]
            )

    lines.extend(
        [
            "## Extraction Blueprint",
            f"- Work header patterns: {', '.join(blueprint.get('work_header_patterns', []))}",
            f"- CAS patterns: {', '.join(blueprint.get('cas_patterns', []))}",
            f"- Cause patterns: {', '.join(blueprint.get('cause_patterns', []))}",
            f"- Step markers: {', '.join(blueprint.get('step_markers', []))}",
            "",
            "## Section Mapping",
        ]
    )

    for item in blueprint.get("section_heading_map", []):
        lines.append(
            f"- {item.get('pdf_heading', '')} -> {item.get('target_field', '')}: {item.get('notes', '')}"
        )

    lines.extend(["", "## Migration Plan"])
    for step in report.get("migration_plan", []):
        lines.append(f"- {step}")

    lines.extend(["", "## Risks"])
    for risk in report.get("risks", []):
        lines.append(f"- {risk}")

    return "\n".join(lines).strip() + "\n"


# ── Self-adaptation helpers ──────────────────────────────────────────────────


def compute_parse_confidence(work_items: list[WorkItem]) -> float:
    """
    Weighted confidence score (0.0 – 1.0) for rule-based parse completeness.

    Per WorkItem four components are evaluated:
      • CAS (30 %): presence (binary) + quantity saturation (up to 3 messages → 1.0)
      • Causes (25 %): presence + quantity saturation (up to 3 causes → 1.0)
      • Steps (35 %): presence + depth saturation (up to 5 step-nodes → 1.0)
      • Preparatory (10 %): any preparatory steps present

    Returns the mean score across all work items (0.0 if none found).
    """
    if not work_items:
        return 0.0

    scores: list[float] = []
    for w in work_items:
        cas_score = 0.5 * int(bool(w.cas_messages)) + 0.5 * min(1.0, len(w.cas_messages) / 3.0)
        cause_score = 0.5 * int(bool(w.causes)) + 0.5 * min(1.0, len(w.causes) / 3.0)
        steps_score = 0.5 * int(bool(w.search_steps)) + 0.5 * min(1.0, len(w.search_steps) / 5.0)
        prep_score = float(bool(w.preparatory_steps))
        item = 0.30 * cas_score + 0.25 * cause_score + 0.35 * steps_score + 0.10 * prep_score
        scores.append(item)

    return sum(scores) / len(scores)


def build_extraction_prompt(page_count: int) -> str:
    """
    Prompt for direct work-item extraction (used when the rule-based parser
    returns no results or low-confidence output).
    """
    return textwrap.dedent(
        f"""
        You are a structured-data extractor for aircraft Fault Isolation Manuals (FIM / РПУН).
        A fragment of the first {page_count} pages is attached.

        For EVERY WORK/TASK block (header line matching "Работа XX-XX-XX-XXX-XXX"
        or "РАБОТА XX-XX-XX-XXX-XXX") extract these fields:

          document_code             — task code, format DD-DD-DD-DDD-DDD (e.g. 36-11-00-810-001)
          system_name               — system/subsystem name on the lines immediately before the header
          cas_messages              — CAS / BSTO alarm messages from "Признаки неисправности"
          causes                    — probable causes from "Возможные причины"
          preparatory_steps         — step texts from "Подготовительные работы" / "Подготовительная информация"
          transitions               — every row from "Поиск и устранение неисправности":
              step_type               = "Поиск и устранение неисправности" (constant string)
              current_step            = verbatim text of the check, verification, or action at this node
              result                  = branch label ("Да", "Нет", "Неисправность устранена", numeric, etc.)
              next_step               = verbatim text of the action or next step following this result
          resolution_confirmation_steps — steps from "Подтверждение устранения неисправности"

        ## Strict Rules
        1. Extract ONLY what is explicitly present on the page. Never infer or fabricate content.
        2. If a section does not exist for a given task, set its array to [].
        3. Keep all string values in their original language (Russian / English / mixed).
        4. Do NOT merge or summarize adjacent steps — output each step as a separate transition object.
        5. Capture EVERY transition row, including intermediate Yes/No branches.
        6. Preserve original step numbering (1., A., NOTE:, etc.) as part of the step text.
        7. If the same alarm appears in multiple rows, include it once per occurrence.

        ## CAS / BSTO Formatting (CRITICAL)
        For each top-level alarm with N BSTO sub-rows, produce ONE element in cas_messages
        with this exact shape:
            "<ALARM> <SRC_1> <IDX_1> <DESC_1> и/или <SRC_2> <IDX_2> <DESC_2> и/или ..."
        Example:
            "COM HF 1 FAULT HF1 8 Ant. Coupler Failure и/или HF1 9 Ant. Cplr Pressure Warng и/или HF1 10 Ant. Cplr Pressure Fail"
        Always use the literal " и/или " separator between BSTO sub-entries. Keep the
        order SOURCE → INDEX → DESCRIPTION inside every sub-entry. Never glue BSTO
        descriptions to the next alarm or to the system name.

        Return ONLY valid JSON matching the provided schema. No markdown, no additional text.
        """
    ).strip()
