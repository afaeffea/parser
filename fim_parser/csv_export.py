from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .models import WorkItem
from .parser import (
    OCR_CYRILLIC_LOOKALIKE_MAP,
    build_transitions,
    cleanup_text,
    entry_text,
    normalize_for_exman,
    normalize_for_op,
)


EXMAN_HEADER = [
    "Неисправность::Аварийно-сигнальные сообщения",
    "Неисправность::Сообщение БСТО - Источник",
    "Неисправность::Сообщение БСТО - ИН",
    "Неисправность::Сообщение БСТО - Краткое описание неисправности",
    "Неисправность::Сигнализация СЭИ",
    "Неисправность::Локальная сигнализация",
    "Неисправность::Наблюдаемая неисправность",
    "ВС::Тип",
    "ВС::Наработка СНЭ",
    "ВС::Наработка ППР",
    "#Ремонт::Система",
    "#Ремонт::Возможные причины",
    "#Ремонт::Документация",
]

OP_HEADER = [
    "Работа::Аварийно-сигнальные сообщения",
    "Работа::Сообщение БСТО - Источник",
    "Работа::Сообщение БСТО - ИН",
    "Работа::Сообщение БСТО - Краткое описание неисправности",
    "Работа::Сигнализация СЭИ",
    "Работа::Локальная сигнализация",
    "Работа::Наблюдаемая неисправность",
    "Работа::Система",
    "Работа::Документация",
    "Работа::Наименование",
    "Работа::Результат",
    "#Работа::Наименование",
]

SOURCE_AND_CODE_RE = re.compile(
    r"(?P<source>[A-Z][A-Z0-9_-]*(?:,\s*[A-Z][A-Z0-9_-]*)*)\s+(?P<index>\d{3,5})\s+(?P<short>[A-Z][A-Z0-9_]+)\b"
)
LEADING_JOINERS_RE = re.compile(r"^(?:[,;/]+|\s|и/или|или|и)+", flags=re.IGNORECASE)
TRAILING_JOINERS_RE = re.compile(r"(?:[,;/]+|\s|и/или|или|и)+$", flags=re.IGNORECASE)

GENERIC_WIRING_CAUSE = "\u044d\u043b\u0435\u043a\u0442\u0440\u043e\u043f\u0440\u043e\u0432\u043e\u0434\u043a\u0430"
WIRING_CHECK_ELECTRICAL = "\u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0443 \u044d\u043b\u0435\u043a\u0442\u0440\u043e\u043f\u0440\u043e\u0432\u043e\u0434\u043a\u0438"
WIRING_CHECK_GENERIC = "\u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0443 \u043f\u0440\u043e\u0432\u043e\u0434\u043a\u0438"
CONNECTING_SEGMENT = "\u0441\u043e\u0435\u0434\u0438\u043d\u044f\u044e\u0449\u0435\u0439 "
BETWEEN_SEGMENT = "\u043c\u0435\u0436\u0434\u0443 "
CONNECTING_LABEL = "\u042d\u043b\u0435\u043a\u0442\u0440\u043e\u043f\u0440\u043e\u0432\u043e\u0434\u043a\u0430, \u0441\u043e\u0435\u0434\u0438\u043d\u044f\u044e\u0449\u0430\u044f"
BETWEEN_LABEL = "\u042d\u043b\u0435\u043a\u0442\u0440\u043e\u043f\u0440\u043e\u0432\u043e\u0434\u043a\u0430 \u043c\u0435\u0436\u0434\u0443"


@dataclass(frozen=True, slots=True)
class StructuredSymptom:
    alarm: str = ""
    source: str = ""
    index: str = ""
    short: str = ""


def split_fim22_symptom(text: str) -> StructuredSymptom:
    parts = extract_structured_symptoms(text)
    return StructuredSymptom(
        alarm=join_symptom_values([part.alarm for part in parts]),
        source=join_symptom_values([part.source for part in parts]),
        index=join_symptom_values([part.index for part in parts]),
        short=join_symptom_values([part.short for part in parts]),
    )


def extract_structured_symptoms(text: str) -> list[StructuredSymptom]:
    cleaned = " ".join(text.split())
    matches = list(SOURCE_AND_CODE_RE.finditer(cleaned))
    if not matches:
        return [StructuredSymptom(short=cleaned)] if cleaned else [StructuredSymptom()]

    parts: list[StructuredSymptom] = []
    cursor = 0
    for match in matches:
        alarm = trim_joiners(cleaned[cursor : match.start()])
        parts.append(
            StructuredSymptom(
                alarm=alarm,
                source=match.group("source"),
                index=match.group("index"),
                short=match.group("short"),
            )
        )
        cursor = match.end()

    tail = trim_joiners(cleaned[cursor:])
    if tail:
        parts.append(StructuredSymptom(alarm=tail))
    return parts


def trim_joiners(text: str) -> str:
    text = LEADING_JOINERS_RE.sub("", text.strip())
    return TRAILING_JOINERS_RE.sub("", text).strip()


def join_symptom_values(values: list[str]) -> str:
    return " | ".join(value for value in values if value)


def normalize_symptom_for_export(text: str, normalizer) -> StructuredSymptom:
    symptom = split_fim22_symptom(text)
    return StructuredSymptom(
        alarm=normalizer(symptom.alarm) if symptom.alarm else "",
        source=normalizer(symptom.source) if symptom.source else "",
        index=normalizer(symptom.index) if symptom.index else "",
        short=normalizer(symptom.short) if symptom.short else "",
    )


def expand_exman_causes(work: WorkItem) -> list[str]:
    detailed_wiring_causes = extract_specific_wiring_causes(work)
    causes: list[str] = []
    for cause in work.causes:
        if is_generic_wiring_cause(cause) and detailed_wiring_causes:
            causes.extend(detailed_wiring_causes)
        else:
            causes.append(cause)
    return unique_preserve_order(causes)


def extract_specific_wiring_causes(work: WorkItem) -> list[str]:
    details: list[str] = []
    for node in iter_step_nodes(work.search_steps):
        details.extend(extract_wiring_cause_variants(entry_text(node)))
    return unique_preserve_order(details)


def iter_step_nodes(nodes) -> Iterator:
    for node in nodes:
        yield node
        yield from iter_step_nodes(node.children)


def extract_wiring_cause_variants(text: str) -> list[str]:
    cleaned = cleanup_text(text).rstrip(":. ")
    normalized = normalize_ocr_cyrillic(cleaned).lower()
    if WIRING_CHECK_ELECTRICAL not in normalized and WIRING_CHECK_GENERIC not in normalized:
        return []

    if CONNECTING_SEGMENT in normalized:
        start = normalized.index(CONNECTING_SEGMENT) + len(CONNECTING_SEGMENT)
        suffix = cleaned[start:].strip(" ,;:")
        return [f"{CONNECTING_LABEL} {suffix}"] if suffix else []

    if ":" in cleaned:
        suffix = cleaned.split(":", 1)[1].strip(" ,;:")
        normalized_suffix = normalize_ocr_cyrillic(suffix).lower()
        if normalized_suffix.startswith(BETWEEN_SEGMENT) or ";" in suffix:
            return split_between_segments(suffix)

    if BETWEEN_SEGMENT in normalized:
        start = normalized.index(BETWEEN_SEGMENT) + len(BETWEEN_SEGMENT)
        suffix = cleaned[start:].strip(" ,;:")
        return [f"{BETWEEN_LABEL} {suffix}"] if suffix else []

    return []


def split_between_segments(text: str) -> list[str]:
    details: list[str] = []
    for part in text.split(";"):
        cleaned_part = cleanup_text(part).strip(" ,;:")
        if not cleaned_part:
            continue
        normalized_part = normalize_ocr_cyrillic(cleaned_part).lower()
        if normalized_part.startswith(BETWEEN_SEGMENT):
            details.append(f"{GENERIC_WIRING_CAUSE.capitalize()} {cleaned_part}")
        else:
            details.append(f"{BETWEEN_LABEL} {cleaned_part}")
    return details


def is_generic_wiring_cause(text: str) -> bool:
    return normalize_ocr_cyrillic(text).lower() == GENERIC_WIRING_CAUSE


def normalize_ocr_cyrillic(text: str) -> str:
    return cleanup_text(text).translate(OCR_CYRILLIC_LOOKALIKE_MAP)


def unique_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def write_exman_csv(work_items: list[WorkItem], path: Path) -> int:
    count = 0
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(EXMAN_HEADER)
        for work in work_items:
            system = normalize_for_exman(work.system_name)
            causes = expand_exman_causes(work)
            for i, cas in enumerate(work.cas_messages):
                normalized_cas = normalize_symptom_for_export(cas, normalize_for_exman)
                sei      = work.sei_signals[i]    if i < len(work.sei_signals)    else ""
                local    = work.local_signals[i]  if i < len(work.local_signals)  else ""
                observed = work.observed_faults[i] if i < len(work.observed_faults) else ""
                for cause in causes:
                    writer.writerow(
                        [
                            normalized_cas.alarm,
                            normalized_cas.source,
                            normalized_cas.index,
                            normalized_cas.short,
                            sei,
                            local,
                            observed,
                            "",
                            "",
                            "",
                            system,
                            normalize_for_exman(cause),
                            work.document_code,
                        ]
                    )
                    count += 1
    return count


def write_op_csv(work_items: list[WorkItem], path: Path) -> int:
    count = 0
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(OP_HEADER)
        for work in work_items:
            transitions = build_transitions(work)
            system = normalize_for_op(work.system_name)
            for i, cas in enumerate(work.cas_messages):
                normalized_cas = normalize_symptom_for_export(cas, normalize_for_op)
                sei      = work.sei_signals[i]    if i < len(work.sei_signals)    else ""
                local    = work.local_signals[i]  if i < len(work.local_signals)  else ""
                observed = work.observed_faults[i] if i < len(work.observed_faults) else ""
                for transition in transitions:
                    writer.writerow(
                        [
                            normalized_cas.alarm,
                            normalized_cas.source,
                            normalized_cas.index,
                            normalized_cas.short,
                            sei,
                            local,
                            observed,
                            system,
                            work.document_code,
                            transition.current_step,
                            transition.result,
                            transition.next_step,
                        ]
                    )
                    count += 1
    return count


def write_exman_csv_from_llm_data(llm_items: list[dict], path: Path) -> int:
    """
    Write EXMAN CSV from LLM-extracted work items (list of dicts matching
    EXTRACTION_SCHEMA["work_items"]).  Mirrors write_exman_csv() but accepts
    the raw dicts returned by ParserAdaptationAnalyzer.extract_work_items().
    """
    count = 0
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(EXMAN_HEADER)
        for item in llm_items:
            system = normalize_for_exman(item.get("system_name", ""))
            causes = item.get("causes") or [""]
            cas_list  = item.get("cas_messages") or [""]
            sei_list  = item.get("sei_signals") or []
            loc_list  = item.get("local_signals") or []
            obs_list  = item.get("observed_faults") or []
            for i, cas in enumerate(cas_list):
                normalized_cas = normalize_symptom_for_export(cas, normalize_for_exman)
                sei      = sei_list[i]  if i < len(sei_list)  else ""
                local    = loc_list[i]  if i < len(loc_list)  else ""
                observed = obs_list[i]  if i < len(obs_list)  else ""
                for cause in causes:
                    writer.writerow(
                        [
                            normalized_cas.alarm,
                            normalized_cas.source,
                            normalized_cas.index,
                            normalized_cas.short,
                            sei,
                            local,
                            observed,
                            "",
                            "",
                            "",
                            system,
                            normalize_for_exman(cause),
                            item.get("document_code", ""),
                        ]
                    )
                    count += 1
    return count


def write_op_csv_from_llm_data(llm_items: list[dict], path: Path) -> int:
    """
    Write OP CSV from LLM-extracted work items.  Uses the pre-built transitions
    list returned by the LLM instead of building a step tree.
    """
    count = 0
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(OP_HEADER)
        for item in llm_items:
            system = normalize_for_op(item.get("system_name", ""))
            transitions = item.get("transitions") or []
            cas_list  = item.get("cas_messages") or [""]
            sei_list  = item.get("sei_signals") or []
            loc_list  = item.get("local_signals") or []
            obs_list  = item.get("observed_faults") or []
            for i, cas in enumerate(cas_list):
                normalized_cas = normalize_symptom_for_export(cas, normalize_for_op)
                sei      = sei_list[i]  if i < len(sei_list)  else ""
                local    = loc_list[i]  if i < len(loc_list)  else ""
                observed = obs_list[i]  if i < len(obs_list)  else ""
                for t in transitions:
                    writer.writerow(
                        [
                            normalized_cas.alarm,
                            normalized_cas.source,
                            normalized_cas.index,
                            normalized_cas.short,
                            sei,
                            local,
                            observed,
                            system,
                            item.get("document_code", ""),
                            t.get("current_step", ""),
                            t.get("result", ""),
                            t.get("next_step", ""),
                        ]
                    )
                    count += 1
    return count
