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

ADAPTIVE_LLM_EXPORT_CSV = "adaptive_llm_export.csv"
ADAPTIVE_LLM_EXPORT_JSON = "adaptive_llm_export.json"
OP_DYNAMIC_CSV = "op_dynamic.csv"
EXMAN_DYNAMIC_CSV = "exman_dynamic.csv"

_SOURCE_TOKEN_RE = r"[A-Z][A-Z0-9-]*"
ENTRY_START_RE = re.compile(
    rf"(?P<source>{_SOURCE_TOKEN_RE}(?:\s+{_SOURCE_TOKEN_RE}){{0,2}})\s+(?P<index>\d{{1,5}})\s+"
)
LEADING_JOINERS_RE = re.compile(r"^(?:[,;/|]+|\s|и/или|или|и)+", flags=re.IGNORECASE)
TRAILING_JOINERS_RE = re.compile(r"(?:[,;/|]+|\s|и/или|или|и)+$", flags=re.IGNORECASE)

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
    cleaned = prepare_symptom_text(text)
    matches = list(ENTRY_START_RE.finditer(cleaned))
    if not matches:
        return [StructuredSymptom(short=cleaned)] if cleaned else [StructuredSymptom()]

    # Count explicit BSTO separators ("и/или", "или", ",", ";").
    # If there are N separators we expect N+1 real BSTO entries. When the
    # regex yields more matches than that, the leading matches are alarm-text
    # false positives (uppercase words in alarm prefix that happen to precede
    # a number) and must be folded into the alarm field, not emitted as rows.
    separator_count = len(re.findall(r"\bи\s*/\s*или\b|\bили\b", cleaned))
    expected_entries = separator_count + 1 if separator_count > 0 else len(matches)
    start_index = max(0, len(matches) - expected_entries) if expected_entries else 0

    parts: list[StructuredSymptom] = []
    trimmed_matches = matches[start_index:]
    alarm_boundary = trimmed_matches[0].start() if trimmed_matches else len(cleaned)
    alarm = trim_joiners(cleaned[:alarm_boundary])

    # If the first kept match's source is a compound like "FAULT HF1" while
    # every later match uses a shorter source like "HF1", the leading token is
    # alarm overflow absorbed into the regex's greedy source capture. Strip it
    # back and extend the alarm accordingly.
    first_source_override = None
    if len(trimmed_matches) > 1:
        other_sources = [m.group("source") for m in trimmed_matches[1:]]
        if len(set(other_sources)) == 1:
            common = other_sources[0]
            first_source = trimmed_matches[0].group("source")
            if first_source != common and first_source.endswith(" " + common):
                extra_prefix = first_source[: -(len(common) + 1)].strip()
                if extra_prefix:
                    alarm = trim_joiners((alarm + " " + extra_prefix).strip())
                    first_source_override = common

    for index, match in enumerate(trimmed_matches):
        next_start = (
            trimmed_matches[index + 1].start()
            if index + 1 < len(trimmed_matches)
            else len(cleaned)
        )
        description = trim_joiners(cleaned[match.end() : next_start])
        source = first_source_override if (index == 0 and first_source_override) else match.group("source")
        parts.append(
            StructuredSymptom(
                alarm=alarm if index == 0 else "",
                source=source,
                index=match.group("index"),
                short=description,
            )
        )
    return parts


def trim_joiners(text: str) -> str:
    text = LEADING_JOINERS_RE.sub("", text.strip())
    return TRAILING_JOINERS_RE.sub("", text).strip()


def prepare_symptom_text(text: str) -> str:
    normalized = str(text or "").replace("\xa0", " ").replace("_", " ")
    return " ".join(normalized.split())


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


def symptoms_for_export(text: str, normalizer) -> list[StructuredSymptom]:
    """
    Split a raw CAS/BSTO message into per-entry StructuredSymptom records.

    Each tabular BSTO entry (source + index + description) becomes its own row
    instead of being joined with ' | ' into a single cell. The alarm prefix is
    propagated to every entry so every row is self-contained.

    Returns at least one element (may contain only raw fallback text when the
    message has no recognisable BSTO structure).
    """
    parts = extract_structured_symptoms(text)
    meaningful = [p for p in parts if p.source or p.index or p.short]
    if not meaningful:
        raw = prepare_symptom_text(text)
        return [StructuredSymptom(short=normalizer(raw) if raw else "")]

    alarm = next((p.alarm for p in parts if p.alarm), "")
    normalized_alarm = normalizer(alarm) if alarm else ""
    return [
        StructuredSymptom(
            alarm=normalized_alarm,
            source=normalizer(p.source) if p.source else "",
            index=normalizer(p.index) if p.index else "",
            short=normalizer(p.short) if p.short else "",
        )
        for p in meaningful
    ]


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
                symptoms = symptoms_for_export(cas, normalize_for_exman)
                sei      = work.sei_signals[i]    if i < len(work.sei_signals)    else ""
                local    = work.local_signals[i]  if i < len(work.local_signals)  else ""
                observed = work.observed_faults[i] if i < len(work.observed_faults) else ""
                for symptom in symptoms:
                    for cause in causes:
                        writer.writerow(
                            [
                                symptom.alarm,
                                symptom.source,
                                symptom.index,
                                symptom.short,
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
                symptoms = symptoms_for_export(cas, normalize_for_op)
                sei      = work.sei_signals[i]    if i < len(work.sei_signals)    else ""
                local    = work.local_signals[i]  if i < len(work.local_signals)  else ""
                observed = work.observed_faults[i] if i < len(work.observed_faults) else ""
                for symptom in symptoms:
                    for transition in transitions:
                        writer.writerow(
                            [
                                symptom.alarm,
                                symptom.source,
                                symptom.index,
                                symptom.short,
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
                symptoms = symptoms_for_export(cas, normalize_for_exman)
                sei      = sei_list[i]  if i < len(sei_list)  else ""
                local    = loc_list[i]  if i < len(loc_list)  else ""
                observed = obs_list[i]  if i < len(obs_list)  else ""
                for symptom in symptoms:
                    for cause in causes:
                        writer.writerow(
                            [
                                symptom.alarm,
                                symptom.source,
                                symptom.index,
                                symptom.short,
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
                symptoms = symptoms_for_export(cas, normalize_for_op)
                sei      = sei_list[i]  if i < len(sei_list)  else ""
                local    = loc_list[i]  if i < len(loc_list)  else ""
                observed = obs_list[i]  if i < len(obs_list)  else ""
                for symptom in symptoms:
                    for t in transitions:
                        writer.writerow(
                            [
                                symptom.alarm,
                                symptom.source,
                                symptom.index,
                                symptom.short,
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


def build_adaptive_llm_export(llm_items: list[dict]) -> tuple[list[str], list[list[str]]]:
    rows_payload = list(iter_adaptive_llm_rows(llm_items))
    max_bsto_parts = max((len(row["bsto_parts"]) for row in rows_payload), default=0)

    headers = [
        "Код работы",
        "Система",
        "Аварийно-сигнальное сообщение",
    ]
    for index in range(1, max_bsto_parts + 1):
        headers.extend(
            [
                f"БСТО {index} — Источник",
                f"БСТО {index} — ИН",
                f"БСТО {index} — Описание неисправности",
            ]
        )
    headers.extend(
        [
            "Сигнализация СЭИ",
            "Локальная сигнализация",
            "Наблюдаемая неисправность",
            "Возможные причины",
            "Подготовительные работы",
            "Переходы",
            "Подтверждение устранения",
        ]
    )

    rows: list[list[str]] = []
    for row in rows_payload:
        current = [
            row["document_code"],
            row["system_name"],
            row["alarm_text"],
        ]
        for index in range(max_bsto_parts):
            part = row["bsto_parts"][index] if index < len(row["bsto_parts"]) else StructuredSymptom()
            current.extend([part.source, part.index, part.short])
        current.extend(
            [
                row["sei_signal"],
                row["local_signal"],
                row["observed_fault"],
                row["causes_text"],
                row["preparatory_text"],
                row["transitions_text"],
                row["resolution_text"],
            ]
        )
        rows.append(current)

    return headers, rows


def iter_adaptive_llm_rows(llm_items: list[dict]) -> Iterator[dict[str, str | list[StructuredSymptom]]]:
    for item in llm_items:
        document_code = str(item.get("document_code", ""))
        system_name = str(item.get("system_name", ""))
        causes_text = join_multiline(item.get("causes") or [])
        preparatory_text = join_multiline(item.get("preparatory_steps") or [])
        resolution_text = join_multiline(item.get("resolution_confirmation_steps") or [])
        transitions_text = join_multiline(format_transition_lines(item.get("transitions") or []))

        cas_list = item.get("cas_messages") or [""]
        sei_list = item.get("sei_signals") or []
        loc_list = item.get("local_signals") or []
        obs_list = item.get("observed_faults") or []

        for index, cas in enumerate(cas_list):
            parts = [
                part
                for part in extract_structured_symptoms(cas)
                if part.source or part.index or part.short
            ]
            alarm_text = join_symptom_values([part.alarm for part in parts]) or infer_alarm_text(cas)
            yield {
                "document_code": document_code,
                "system_name": system_name,
                "alarm_text": alarm_text,
                "bsto_parts": parts,
                "sei_signal": str(sei_list[index]) if index < len(sei_list) else "",
                "local_signal": str(loc_list[index]) if index < len(loc_list) else "",
                "observed_fault": str(obs_list[index]) if index < len(obs_list) else "",
                "causes_text": causes_text,
                "preparatory_text": preparatory_text,
                "transitions_text": transitions_text,
                "resolution_text": resolution_text,
            }


def infer_alarm_text(cas_text: str) -> str:
    parts = extract_structured_symptoms(cas_text)
    if any(part.source or part.index or part.short for part in parts):
        return join_symptom_values([part.alarm for part in parts])
    return prepare_symptom_text(cas_text)


def format_transition_lines(transitions: list[dict]) -> list[str]:
    lines: list[str] = []
    for transition in transitions:
        current_step = str(transition.get("current_step", "")).strip()
        result = str(transition.get("result", "")).strip()
        next_step = str(transition.get("next_step", "")).strip()
        if current_step or result or next_step:
            lines.append(f"{current_step} -> [{result}] -> {next_step}".strip())
    return lines


def join_multiline(values: list[str]) -> str:
    return "\n".join(str(value).strip() for value in values if str(value).strip())


def work_items_to_llm_dicts(work_items: list[WorkItem]) -> list[dict]:
    result = []
    for work in work_items:
        transitions = [
            {"current_step": t.current_step, "result": t.result, "next_step": t.next_step}
            for t in build_transitions(work)
        ]
        result.append(
            {
                "document_code": work.document_code,
                "system_name": work.system_name,
                "cas_messages": work.cas_messages,
                "sei_signals": work.sei_signals,
                "local_signals": work.local_signals,
                "observed_faults": work.observed_faults,
                "causes": work.causes,
                "preparatory_steps": work.preparatory_steps,
                "resolution_confirmation_steps": work.resolution_confirmation_steps,
                "transitions": transitions,
            }
        )
    return result


def write_adaptive_llm_csv(columns: list[str], rows: list[list[str]], path: Path) -> int:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(columns)
        for row in rows:
            padded = list(row) + [""] * max(0, len(columns) - len(row))
            writer.writerow(padded[: len(columns)])
    return len(rows)
