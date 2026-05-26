from __future__ import annotations

import re
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, Iterator

import pdfplumber

from . import learned_patterns as _lp
from .models import StepNode, Transition, WorkItem


PAGE_HEADER_RE = re.compile(r"^RRJ-95(?:B)?\s+РУКОВОДСТВО ПО ПОИСКУ И УСТРАНЕНИЮ НЕИСПРАВНОСТЕЙ$")
FOOTER_WORK_RE = re.compile(r"^\d{3}-\d{3}$")
FOOTER_SECTION_RE = re.compile(r"^\d{2}-\d{2}-\d{2}(?:\s+Стр\.\s+\d+)?$")
FOOTER_DATE_RE = re.compile(
    r"^(?:Янв|Фев|Мар|Апр|Май|Июн(?:ь)?|Июл(?:ь)?|Авг|Сен|Окт|Ноя|Дек)\s+\d{2}/\d{2}$"
)
COPYRIGHT_RE = re.compile(r"^Собственность .+ защищены$")
BLANK_PAGE_RE = re.compile(r"^НЕ ЗАПОЛНЯЕТСЯ$")
SECTION_CAPTION_RE = re.compile(r"^\d{2}\s+[—-]\s+.+$")
WORK_CODE_PATTERN = r"\d{2}-\d{2}-\d{2}-\d{3}-\d{3}"
WORK_HEADER_RE = re.compile(r"^(?:РАБОТА|Работа)\s+(" + WORK_CODE_PATTERN + r")$")
_WORK_HEADER_RES: list[re.Pattern] = [WORK_HEADER_RE]
# SECTION_HEADER_RE is built dynamically from SECTION_KEYS below (see _build_section_header_re)
TOP_MARKER_RE = re.compile(r"^(?P<marker>[А-ЯA-Z])\.\s+(?P<text>.+)$")
NUM_MARKER_RE = re.compile(r"^\((?P<marker>\d+)\)\s+(?P<text>.+)$")
LETTER_MARKER_RE = re.compile(r"^\((?P<marker>[A-Za-zА-Яа-я])\)\s+(?P<text>.+)$")
OCR_NUM_MARKER_RE = re.compile(
    r"^(?P<marker>\d+)\s+"
    r"(?P<text>(?:Если|Выполнить|Выполните|Заменить|Произвести|Поменять|Измерьте|Демонтируйте).+)$"
)
OCR_LETTER_MARKER_RE = re.compile(
    r"^(?P<marker>[A-Za-zА-Яа-я])\s+"
    r"(?P<text>(?:Если|Выполнить|Выполните|Заменить|Произвести|Поменять|Измерьте|Демонтируйте).+)$"
)
ACTION_BULLET_RE = re.compile(r"^[\-−–]\s*(?P<text>.+)$")
VALUE_BRANCH_RE = re.compile(r"^(?P<value>\([^)]+\)\s*(?:Ω|Ω|V|Ом|В).*)$")
CONTACT_ROW_RE = re.compile(r"^(?:[0-9A-ZА-Я\-‑]+)\s+контакт\b", re.IGNORECASE)
AZS_ROW_RE = re.compile(r"^(?:DB\b|FC[\-‑]?\d+|F\d[\-‑]?\d+|РУ\b|на РУ\b|Обозначение АЗС\b)")
NOTE_RE = re.compile(r"^ПРИМЕЧАНИЕ\b")
SYMPTOM_ROW_RE = re.compile(r"^(?P<row>[1-9]\d?)\s+(?P<body>.+)$")
TABULAR_BSTO_ENTRY_START_RE = re.compile(
    r"(?P<source>[A-Z][A-Z0-9-]*(?:\s+[A-Z][A-Z0-9-]*){0,2})\s+(?P<index>\d{1,5})\s+"
)
TABLE_HEADER_RES = (
    re.compile(r"^Сообщение БСТО$"),
    re.compile(r"^№\s+.+$"),
    re.compile(r"^Источник(?:\s+\S+)*\s+Краткое описание неисправности$"),
    re.compile(r"^1 2 3$"),
    re.compile(r"^(?:РУ\s+)?Обозначение АЗС$"),
    re.compile(r"^РУ$"),
    re.compile(r"^на РУ на электросхеме$"),
    re.compile(r"^Напряжение Контакт$"),
    re.compile(r"^Сопротивление Пункт$"),
    re.compile(r"^От До$"),
    re.compile(r"^Ссылка Наименование$"),
    re.compile(r"^Работа Наименование$"),
)
MODERN_SYMPTOM_TABLE_RES = (
    re.compile(r"^Сообщение БСТО$"),
    re.compile(r"^№\s+Аварийно[‑-]сигнальное сообщение$"),
    re.compile(r"^Источник(?:\s+\S+)*\s+Краткое описание неисправности$"),
    re.compile(r"^1 2 3$"),
    re.compile(r"^Параметр\s+IFDMU\b"),
)
LATIN_LOOKALIKE_MAP = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "У": "Y",
        "Х": "X",
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "у": "y",
        "х": "x",
    }
)
OCR_CYRILLIC_LOOKALIKE_MAP = str.maketrans(
    {
        "A": "А",
        "B": "В",
        "C": "С",
        "E": "Е",
        "H": "Н",
        "K": "К",
        "M": "М",
        "O": "О",
        "P": "Р",
        "T": "Т",
        "X": "Х",
        "Y": "У",
        "a": "а",
        "c": "с",
        "e": "е",
        "o": "о",
        "p": "р",
        "x": "х",
        "y": "у",
    }
)

DEFAULT_SECTION_KEYS = {
    "Признаки неисправности": "symptoms",
    "Возможные причины": "causes",
    "Подготовительная информация": "references",
    "Материально-техническое обеспечение": "references",
    "Подготовительные работы": "preparatory",
    "Подтверждение неисправности": "confirmation",
    "Поиск и устранение неисправности": "search",
    "Подтверждение устранения неисправности": "resolution_confirmation",
    "Заключительные работы": "closing",
    "Дополнительная информация": "notes",
}
SECTION_KEYS = dict(DEFAULT_SECTION_KEYS)
# Merge in learned section aliases (e.g. discovered via LLM blueprint analysis)
SECTION_KEYS.update(_lp.get_section_aliases())


def _build_section_header_re(section_keys: dict[str, str] | None = None) -> re.Pattern:
    """Build SECTION_HEADER_RE dynamically from the current SECTION_KEYS dict."""
    keys = section_keys or SECTION_KEYS
    names = "|".join(re.escape(k) for k in sorted(keys, key=len, reverse=True))
    return re.compile(r"^(?:\d+|[А-ЯA-Z])\.\s+(" + names + r")[:.]?$")


# CID→character replacement table loaded from learned_patterns (and built-ins)
_CID_MAP: dict[str, str] = _lp.get_cid_map()

SECTION_HEADER_RE: re.Pattern = _build_section_header_re()


_ACTIVE_FAMILY: str = "default"


def reload_patterns(family: str = "default") -> None:
    """
    Reload learned_patterns from disk and refresh all module-level matching
    state: CID replacement table, SECTION_KEYS aliases, SECTION_HEADER_RE.

    Family-specific learned aliases (saved by `update_from_blueprint(family=...)`)
    are merged on top of the global defaults so subsequent parser runs actually
    use the adaptation that was learned for this aircraft type.
    """
    global SECTION_HEADER_RE, SECTION_KEYS, _CID_MAP, _ACTIVE_FAMILY
    _lp.invalidate_cache()
    _ACTIVE_FAMILY = family or "default"
    _CID_MAP = _lp.get_cid_map(_ACTIVE_FAMILY)
    SECTION_KEYS = dict(DEFAULT_SECTION_KEYS)
    SECTION_KEYS.update(_lp.get_section_aliases(_ACTIVE_FAMILY))
    SECTION_HEADER_RE = _build_section_header_re()


def get_active_family() -> str:
    return _ACTIVE_FAMILY


SECTION_NUMBERS = {
    "symptoms": "1",
    "causes": "2",
    "references": "3",
    "preparatory": "4",
    "confirmation": "5",
    "search": "6",
    "resolution_confirmation": "7",
    "closing": "8",
    "notes": "9",
}


def _match_work_header(line: str) -> re.Match | None:
    for pattern in _WORK_HEADER_RES:
        match = pattern.match(line)
        if match:
            return match
    return None


def _work_header_code(match: re.Match) -> str:
    try:
        return str(match.group("code"))
    except IndexError:
        return str(match.group(1))


def _clean_profile_cid_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, str] = {}
    for raw_key, raw_replacement in value.items():
        key = str(raw_key or "").strip()
        replacement = str(raw_replacement if raw_replacement is not None else "")
        if key.isdigit() and 1 <= len(replacement) <= 4:
            cleaned[key] = replacement
    return cleaned


def _clean_profile_section_aliases(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    valid_targets = set(DEFAULT_SECTION_KEYS.values())
    cleaned: dict[str, str] = {}
    for raw_heading, raw_target in value.items():
        heading = str(raw_heading or "").strip()
        target = str(raw_target or "").strip()
        if heading and len(heading) <= 160 and target in valid_targets:
            cleaned[heading] = target
    return cleaned


def _compile_work_prefix(prefix: str) -> re.Pattern | None:
    cleaned = normalize_spaces(str(prefix or ""))
    if not cleaned or len(cleaned) > 48:
        return None
    if not re.fullmatch(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё ._-]{0,47}", cleaned):
        return None
    return re.compile(
        r"^" + re.escape(cleaned) + r"\s+(?P<code>" + WORK_CODE_PATTERN + r")$",
        re.IGNORECASE,
    )


def _clean_profile_work_headers(value: Any) -> list[re.Pattern]:
    if not isinstance(value, list):
        return []
    patterns: list[re.Pattern] = []
    seen: set[str] = set()
    for item in value[:20]:
        prefix = normalize_spaces(str(item or ""))
        key = prefix.lower()
        if not prefix or key in seen:
            continue
        pattern = _compile_work_prefix(prefix)
        if pattern is None:
            continue
        seen.add(key)
        patterns.append(pattern)
    return patterns


@contextmanager
def _temporary_parser_profile(profile: dict[str, Any] | None) -> Iterator[None]:
    if not profile:
        yield
        return

    cid_overrides = _clean_profile_cid_map(profile.get("cid_mappings"))
    section_aliases = _clean_profile_section_aliases(profile.get("section_aliases"))
    work_header_res = _clean_profile_work_headers(profile.get("work_header_prefixes"))
    if not cid_overrides and not section_aliases and not work_header_res:
        yield
        return

    global _CID_MAP, SECTION_KEYS, SECTION_HEADER_RE, _WORK_HEADER_RES
    previous_cid_map = _CID_MAP
    previous_section_keys = SECTION_KEYS
    previous_section_header_re = SECTION_HEADER_RE
    previous_work_header_res = _WORK_HEADER_RES

    try:
        base_section_keys = dict(DEFAULT_SECTION_KEYS)
        base_section_keys.update(_lp.get_section_aliases("default"))
        _CID_MAP = {**_lp.get_cid_map("default"), **cid_overrides}
        SECTION_KEYS = {**base_section_keys, **section_aliases}
        SECTION_HEADER_RE = _build_section_header_re(SECTION_KEYS)
        _WORK_HEADER_RES = [WORK_HEADER_RE, *work_header_res]
        yield
    finally:
        _CID_MAP = previous_cid_map
        SECTION_KEYS = previous_section_keys
        SECTION_HEADER_RE = previous_section_header_re
        _WORK_HEADER_RES = previous_work_header_res


class Fim2010Parser:
    def __init__(self, profile: dict[str, Any] | None = None) -> None:
        self.profile = profile if isinstance(profile, dict) else None

    def parse_file(self, path: str | Path) -> list[WorkItem]:
        with Path(path).open("rb") as handle:
            return self.parse_bytes(handle.read())

    def parse_bytes(self, content: bytes) -> list[WorkItem]:
        with _temporary_parser_profile(self.profile):
            with pdfplumber.open(BytesIO(content)) as pdf:
                blocks = extract_work_blocks(pdf)
            return [parse_work_block(block) for block in blocks]


def extract_work_blocks(pdf: pdfplumber.pdf.PDF) -> list[dict[str, object]]:
    blocks: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    last_system_name = ""

    for page in pdf.pages:
        lines = clean_page_lines(page.extract_text() or "")
        if not lines:
            continue

        work_idx = next((idx for idx, line in enumerate(lines) if _match_work_header(line)), None)
        if work_idx is not None:
            if current:
                blocks.append(current)
            current_system_name = extract_system_name(lines[:work_idx]) or last_system_name
            last_system_name = current_system_name or last_system_name
            current = {
                "system_name": current_system_name,
                "lines": lines[work_idx:],
            }
            continue

        if current:
            current["lines"].extend(lines)

    if current:
        blocks.append(current)

    return blocks


def clean_page_lines(text: str) -> list[str]:
    cleaned: list[str] = []
    for raw_line in text.splitlines():
        line = normalize_spaces(raw_line)
        if not line or should_skip_page_line(line):
            continue
        cleaned.append(line)
    return cleaned


def extract_system_name(lines: list[str]) -> str:
    if not lines:
        return ""

    joined = cleanup_text(" ".join(lines).replace("–", "-"))
    marker = "РАБОТЫ ПО ПОИСКУ И УСТРАНЕНИЮ НЕИСПРАВНОСТЕЙ"
    if marker in joined:
        return cleanup_text(joined.split(marker, 1)[0].strip(" -"))
    return cleanup_text(joined.strip(" -"))


def parse_work_block(block: dict[str, object]) -> WorkItem:
    lines = list(block["lines"])
    header_match = _match_work_header(lines[0])
    if not header_match:
        raise ValueError(f"Не найден заголовок работы: {lines[:3]}")

    document_code = _work_header_code(header_match)
    sections: dict[str, list[str]] = {key: [] for key in SECTION_KEYS.values()}
    current_section = ""
    title_lines: list[str] = []

    for line in lines[1:]:
        section_match = SECTION_HEADER_RE.match(line)
        if section_match:
            current_section = SECTION_KEYS[section_match.group(1)]
            continue
        if not current_section:
            title_lines.append(line)
            continue
        sections[current_section].append(line)

    work = WorkItem(
        document_code=document_code,
        title=cleanup_text(" ".join(title_lines)),
        system_name=cleanup_text(str(block["system_name"])),
    )
    reference_map = build_section_reference_map(sections)
    (work.cas_messages, work.sei_signals,
     work.local_signals, work.observed_faults) = parse_symptoms_section(sections["symptoms"])
    work.causes = parse_simple_bullets(sections["causes"])
    work.preparatory_steps = parse_linear_steps(sections["preparatory"])
    work.confirmation_steps = parse_linear_steps(sections["confirmation"])
    work.search_steps = parse_nested_steps(sections["search"])
    work.resolution_confirmation_steps = parse_linear_steps(sections["resolution_confirmation"])
    work.closing_steps = parse_linear_steps(sections["closing"])
    work.notes = parse_simple_bullets(sections["notes"])
    work.preparatory_steps = resolve_step_references(work.preparatory_steps, reference_map)
    work.confirmation_steps = resolve_step_references(work.confirmation_steps, reference_map)
    work.resolution_confirmation_steps = resolve_step_references(work.resolution_confirmation_steps, reference_map)
    work.closing_steps = resolve_step_references(work.closing_steps, reference_map)
    return work


def parse_cas_messages(lines: list[str]) -> list[str]:
    if has_tabular_symptom_layout(lines):
        tabular_messages = parse_tabular_symptom_rows(lines)
        if tabular_messages:
            return tabular_messages

    messages: list[str] = []
    fragments: list[str] = []

    for raw_line in lines:
        line = cleanup_text(raw_line)
        if not line or line in {"CAS", "ИЛИ", "№ CAS LOCAL"}:
            continue
        if line.startswith("ПРИМЕЧАНИЕ") or re.match(r"^\(\d+\)\s+Признаки неисправности", line):
            break
        if is_cas_fragment(line):
            fragments.append(line)
            joined = cleanup_text(" ".join(fragments))
            if re.search(r"\((Advisory|Caution|Warning)\)", joined, re.IGNORECASE):
                messages.append(normalize_cas_message(joined))
                fragments = []
            continue

    return unique_preserve_order(messages)


def parse_simple_bullets(lines: list[str]) -> list[str]:
    items: list[str] = []
    current = ""

    for raw_line in lines:
        line = cleanup_text(raw_line)
        if not line:
            continue
        if line in {"Ссылка Наименование", "Отсутствует"} or looks_like_reference_row(line):
            continue
        stripped = strip_marker(line)
        if is_condition_text(stripped):
            continue
        if stripped != line:
            if current:
                items.append(current)
            current = cleanup_text(stripped)
            continue
        if current:
            current = cleanup_text(f"{current} {line}")
        else:
            current = line

    if current:
        items.append(current)

    return [item.rstrip(":. ") for item in items if item]


def parse_linear_steps(lines: list[str]) -> list[str]:
    steps: list[str] = []
    for line in build_logical_lines(lines):
        text = strip_marker(line)
        if is_condition_text(text):
            continue
        if looks_like_reference_row(text) or text in {"Ссылка Наименование", "Отсутствует"}:
            continue
        steps.append(cleanup_text(text.rstrip(":. ")))
    return unique_preserve_order(steps)


def build_section_reference_map(sections: dict[str, list[str]]) -> dict[str, str]:
    reference_map: dict[str, str] = {}
    for section_key, section_number in SECTION_NUMBERS.items():
        for line in build_logical_lines(sections.get(section_key, [])):
            match = TOP_MARKER_RE.match(line)
            if not match:
                continue
            reference_map[f"{section_number}.{match.group('marker')}"] = cleanup_text(match.group("text").rstrip(":. "))
    return reference_map


def resolve_step_references(steps: list[str], reference_map: dict[str, str]) -> list[str]:
    resolved: list[str] = []
    for step in steps:
        resolved.append(resolve_internal_step_reference(step, reference_map))
    return unique_preserve_order(resolved)


def resolve_internal_step_reference(text: str, reference_map: dict[str, str]) -> str:
    match = re.fullmatch(r"Выполните пункт\s*\(?(\d+)\.([А-ЯA-Z])\)?\.?", cleanup_text(text))
    if not match:
        return text
    reference_key = f"{match.group(1)}.{match.group(2)}"
    return reference_map.get(reference_key, text)


def parse_nested_steps(lines: list[str]) -> list[StepNode]:
    nodes: list[StepNode] = []
    stack: list[StepNode] = []
    explicit_stack: list[StepNode] = []

    for line in build_logical_lines(lines):
        parsed = parse_marker_line(line)
        if not parsed:
            continue
        level, kind, text, marker_type = parsed

        if marker_type in {"ocr_num", "ocr_letter"}:
            if kind == "action" and explicit_stack and level <= explicit_stack[-1].level:
                level = explicit_stack[-1].level + 1
            elif kind == "condition":
                explicit_action = nearest_explicit_action(explicit_stack)
                if explicit_action and level <= explicit_action.level:
                    level = explicit_action.level + 1

        node = StepNode(kind=kind, text=cleanup_text(text.rstrip(":. ")), level=level)

        if marker_type == "dash":
            parent = explicit_stack[-1] if explicit_stack else (stack[-1] if stack else None)
            if parent:
                node.level = parent.level + 1
                while stack and stack[-1].level > parent.level:
                    stack.pop()
                parent.children.append(node)
            else:
                node.level = 1
                while stack and stack[-1].level >= node.level:
                    stack.pop()
                nodes.append(node)
            stack.append(node)
            continue

        if marker_type == "value":
            parent = explicit_stack[-1] if explicit_stack else (stack[-1] if stack else None)
            if parent:
                node.level = parent.level + 1
                while stack and stack[-1].level > parent.level:
                    stack.pop()
                parent.children.append(node)
            else:
                node.level = 1
                while stack and stack[-1].level >= node.level:
                    stack.pop()
                nodes.append(node)
            stack.append(node)
            continue

        while stack and stack[-1].level >= node.level:
            stack.pop()

        if stack:
            stack[-1].children.append(node)
        else:
            nodes.append(node)

        stack.append(node)
        while explicit_stack and explicit_stack[-1].level >= node.level:
            explicit_stack.pop()
        explicit_stack.append(node)

    return nodes


def build_logical_lines(lines: list[str]) -> list[str]:
    logical_lines: list[str] = []
    current = ""
    skip_table = False
    skip_note = False

    for raw_line in lines:
        line = normalize_spaces(raw_line)
        if not line:
            continue

        if skip_note:
            if is_new_item_line(line):
                skip_note = False
            else:
                continue
        if NOTE_RE.match(line):
            skip_note = True
            continue

        if is_table_header(line):
            skip_table = True
            if current:
                logical_lines.append(current)
                current = ""
            continue

        if skip_table:
            if is_new_item_line(line) and not VALUE_BRANCH_RE.match(line):
                skip_table = False
            else:
                continue

        if is_new_item_line(line):
            if current:
                logical_lines.append(current)
            current = line
        else:
            current = cleanup_text(f"{current} {line}") if current else line

    if current:
        logical_lines.append(current)

    return logical_lines


def is_new_item_line(line: str) -> bool:
    return any(
        regex.match(line)
        for regex in (
            TOP_MARKER_RE,
            NUM_MARKER_RE,
            LETTER_MARKER_RE,
            OCR_NUM_MARKER_RE,
            OCR_LETTER_MARKER_RE,
            ACTION_BULLET_RE,
            VALUE_BRANCH_RE,
        )
    )


def parse_marker_line(line: str) -> tuple[int, str, str, str] | None:
    marker_specs = (
        (TOP_MARKER_RE, 1, "top"),
        (NUM_MARKER_RE, 2, "num"),
        (LETTER_MARKER_RE, 3, "letter"),
        (OCR_NUM_MARKER_RE, 2, "ocr_num"),
        (OCR_LETTER_MARKER_RE, 3, "ocr_letter"),
    )
    for regex, level, marker_type in marker_specs:
        match = regex.match(line)
        if match:
            text = match.group("text")
            return level, infer_node_kind(text), text, marker_type

    match = ACTION_BULLET_RE.match(line)
    if match:
        return 0, "action", match.group("text"), "dash"

    match = VALUE_BRANCH_RE.match(line)
    if match:
        return 0, "condition", match.group("value"), "value"

    return None


def infer_node_kind(text: str) -> str:
    return "condition" if is_condition_text(text) else "action"


def is_condition_text(text: str) -> bool:
    lowered = cleanup_text(text).lower()
    return (
        lowered.startswith("если ")
        or lowered.startswith("при признаках ")
        or lowered.startswith("в зависимости ")
        or lowered.startswith("после выполнения ")
        or lowered.startswith("обнаружены ")
        or lowered.startswith("повреждения ")
        or lowered.startswith("напряжение ")
        or lowered.startswith("(")
    )


def build_transitions(work: WorkItem) -> list[Transition]:
    transitions: list[Transition] = []

    confirm_entry = work.confirmation_steps[0] if work.confirmation_steps else ""
    search_entry = first_entry(work.search_steps)
    resolution_entry = work.resolution_confirmation_steps[0] if work.resolution_confirmation_steps else ""
    closing_entry = work.closing_steps[0] if work.closing_steps else ""

    add_linear_transitions(transitions, ["Начальная", *work.preparatory_steps], "Подготовительные работы")
    if confirm_entry:
        prep_last = work.preparatory_steps[-1] if work.preparatory_steps else "Начальная"
        transitions.append(
            Transition(prep_last, "Выполнено", confirm_entry, "Подтверждение неисправности")
        )

    if work.confirmation_steps:
        add_confirmation_transitions(
            transitions,
            work.confirmation_steps,
            search_entry=search_entry,
            closing_entry=closing_entry if not work.resolution_confirmation_steps else "",
        )

    if work.search_steps:
        process_nodes(
            transitions,
            work.search_steps,
            success_target=resolution_entry or confirm_entry or closing_entry,
            failure_after_list="",
        )

    if work.resolution_confirmation_steps:
        add_resolution_confirmation_transitions(
            transitions,
            work.resolution_confirmation_steps,
            search_entry=search_entry,
            closing_entry=closing_entry,
        )

    if work.closing_steps:
        add_linear_transitions(
            transitions,
            work.closing_steps,
            "Заключительные работы",
        )

    return dedupe_transitions(transitions)


def add_linear_transitions(
    transitions: list[Transition],
    steps: list[str],
    step_type: str,
    final_next: str | None = None,
) -> None:
    if len(steps) < 2:
        if steps and final_next is not None:
            transitions.append(Transition(steps[0], "Выполнено", final_next, step_type))
        return

    for index in range(len(steps) - 1):
        transitions.append(Transition(steps[index], "Выполнено", steps[index + 1], step_type))

    if final_next is not None:
        transitions.append(Transition(steps[-1], "Выполнено", final_next, step_type))


def add_confirmation_transitions(
    transitions: list[Transition],
    steps: list[str],
    search_entry: str,
    closing_entry: str,
) -> None:
    if len(steps) > 1:
        add_linear_transitions(transitions, steps[:-1], "Подтверждение неисправности", final_next=steps[-1])

    final_step = steps[-1]
    if search_entry:
        transitions.append(
            Transition(
                final_step,
                infer_confirmation_result(final_step, present=True),
                search_entry,
                "Подтверждение неисправности",
            )
        )
    if closing_entry:
        transitions.append(
            Transition(
                final_step,
                infer_confirmation_result(final_step, present=False),
                closing_entry,
                "Подтверждение неисправности",
            )
        )


def add_resolution_confirmation_transitions(
    transitions: list[Transition],
    steps: list[str],
    search_entry: str,
    closing_entry: str,
) -> None:
    if len(steps) > 1:
        add_linear_transitions(
            transitions,
            steps[:-1],
            "Подтверждение устранения неисправности",
            final_next=steps[-1],
        )

    final_step = steps[-1]
    if closing_entry:
        transitions.append(
            Transition(
                final_step,
                infer_resolution_result(final_step, resolved=True),
                closing_entry,
                "Подтверждение устранения неисправности",
            )
        )
    if search_entry:
        transitions.append(
            Transition(
                final_step,
                infer_resolution_result(final_step, resolved=False),
                search_entry,
                "Подтверждение устранения неисправности",
            )
        )


def process_nodes(
    transitions: list[Transition],
    nodes: list[StepNode],
    success_target: str,
    failure_after_list: str,
) -> None:
    for index, node in enumerate(nodes):
        next_entry = first_entry(nodes[index + 1 :]) or failure_after_list
        if node.kind == "action":
            process_action_node(transitions, node, success_target, next_entry)
        else:
            process_nodes(transitions, node.children, success_target, next_entry)


def process_action_node(
    transitions: list[Transition],
    node: StepNode,
    success_target: str,
    failure_target: str,
) -> None:
    current_text = entry_text(node)
    node.text = current_text
    child_conditions = [child for child in node.children if child.kind == "condition"]
    child_actions = [child for child in node.children if child.kind == "action"]

    for index, child in enumerate(node.children):
        next_entry = first_entry(node.children[index + 1 :]) or failure_target
        if child.kind == "condition":
            next_entry = condition_fallback_target(node, index, failure_target)
            target = first_entry(child.children) or next_entry
            if target:
                transitions.append(
                    Transition(
                        current_text,
                        normalize_condition_result(child.text),
                        target,
                        "Поиск и устранение неисправности",
                    )
                )
            process_nodes(transitions, child.children, success_target, next_entry)
        elif is_descriptive_action(child.text):
            continue
        else:
            transitions.append(
                Transition(node.text, "Выполнено", child.text, "Поиск и устранение неисправности")
            )
            process_action_node(transitions, child, success_target, next_entry)

    if child_actions and not child_conditions:
        return

    if child_conditions:
        if any(condition_implies_failure(child.text) for child in child_conditions) and success_target:
            transitions.append(
                Transition(
                    node.text,
                    "Неисправность устранена",
                    success_target,
                    "Поиск и устранение неисправности",
                )
            )
        return

    if failure_target and is_setup_search_action(node.text):
        transitions.append(
            Transition(
                node.text,
                "Выполнено",
                failure_target,
                "Поиск и устранение неисправности",
            )
        )
        return

    if failure_target:
        transitions.append(
            Transition(
                node.text,
                "Неисправность не устранена",
                failure_target,
                "Поиск и устранение неисправности",
            )
        )
    if success_target:
        transitions.append(
            Transition(
                node.text,
                "Неисправность устранена" if failure_target else "Выполнено для подтверждения устранения неисправности",
                success_target,
                "Поиск и устранение неисправности",
            )
        )


def first_entry(nodes: list[StepNode]) -> str:
    for node in nodes:
        if node.kind == "action" and not is_descriptive_action(node.text):
            return entry_text(node)
        entry = first_entry(node.children)
        if entry:
            return entry
    return ""


def entry_text(node: StepNode) -> str:
    if node.kind != "action":
        return node.text

    descriptive_children = [
        cleanup_text(child.text).rstrip(",;:")
        for child in node.children
        if child.kind == "action" and is_descriptive_action(child.text)
    ]
    if not descriptive_children:
        return node.text

    base_text = cleanup_text(node.text)
    if base_text.lower().endswith("между"):
        return f"{base_text}: {'; '.join(descriptive_children)}"
    return node.text


def condition_fallback_target(node: StepNode, index: int, failure_target: str) -> str:
    next_entry = first_entry(node.children[index + 1 :]) or failure_target
    child = node.children[index]
    if not is_measurement_condition(child.text):
        return next_entry
    return failure_target


def is_measurement_condition(text: str) -> bool:
    lowered = cleanup_text(strip_marker(text)).lower()
    return (
        "значение измеренного сопротивления" in lowered
        or lowered.startswith("напряжение ")
        or "напряжение равно" in lowered
        or "напряжение не равно" in lowered
    )


def infer_confirmation_result(step: str, present: bool) -> str:
    lowered = step.lower()
    if "имеются признаки неисправности" in lowered:
        return "Имеются признаки неисправности" if present else "Отсутствуют признаки неисправности"
    if "отсутствуют признаки неисправности" in lowered:
        return "Имеются признаки неисправности" if present else "Отсутствуют признаки неисправности"
    return "Выполнено" if present else "Не выполнено"


def infer_resolution_result(step: str, resolved: bool) -> str:
    lowered = step.lower()
    if "отсутствуют признаки неисправности" in lowered:
        return "Отсутствуют признаки неисправности" if resolved else "Имеются признаки неисправности"
    if "имеются признаки неисправности" in lowered:
        return "Отсутствуют признаки неисправности" if resolved else "Имеются признаки неисправности"
    return "Неисправность устранена" if resolved else "Неисправность не устранена"


def condition_implies_failure(text: str) -> bool:
    lowered = text.lower()
    return "неисправность не устранена" in lowered or "после выполнения" in lowered


def normalize_condition_result(text: str) -> str:
    text = cleanup_text(strip_marker(text)).rstrip(":. ")
    if text.startswith("Если "):
        text = text[5:]

    lowered = text.lower()
    if "не обнаружена неисправность в электропроводке" in lowered:
        return "Не обнаружена неисправность в электропроводке"
    if "неисправность не устранена" in lowered:
        return "Неисправность не устранена"
    if "неисправность устранена" in lowered:
        return "Неисправность устранена"
    if "повреждения не обнаружены" in lowered:
        return "Повреждения не обнаружены"
    if "обнаружены повреждения" in lowered:
        return "Обнаружены повреждения"
    if "обнаружена неисправность в электропроводке" in lowered:
        return "Обнаружена неисправность в электропроводке"
    if "есть неисправность в электропроводке" in lowered:
        return "Есть неисправность в электропроводке"
    if lowered.startswith("напряжение "):
        return capitalize_first(text)
    if text.startswith("("):
        return text
    return capitalize_first(text)


def normalize_cas_message(text: str) -> str:
    text = cleanup_text(text)
    text = text.translate(LATIN_LOOKALIKE_MAP)
    text = re.sub(r"\((\d+)\)\s+[ИI]\b", r"(\1)", text)
    text = re.sub(r"\s+[ИI]\s+FAULT", " FAULT", text)
    return re.sub(
        r"\((Advisory|Caution|Warning)\)",
        lambda match: f"({match.group(1).upper()})",
        text,
        flags=re.IGNORECASE,
    )


def normalize_for_exman(text: str) -> str:
    text = normalize_for_op(text).replace("∆", "")
    text = re.sub(r"[\"'`]", "", text)
    text = text.replace("_", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_for_op(text: str) -> str:
    text = cleanup_text(text)
    text = text.replace("Caution", "CAUTION").replace("Warning", "WARNING").replace("Advisory", "ADVISORY")
    text = re.sub(r"\(\s*(CAUTION|WARNING|ADVISORY)\s*\)", r"(\1)", text)
    text = text.replace("_", " ")
    return re.sub(r"\s+", " ", text).strip()


def strip_marker(text: str) -> str:
    for regex in (TOP_MARKER_RE, NUM_MARKER_RE, LETTER_MARKER_RE, OCR_NUM_MARKER_RE, OCR_LETTER_MARKER_RE):
        match = regex.match(text)
        if match:
            return match.group("text")
    match = ACTION_BULLET_RE.match(text)
    if match:
        return match.group("text")
    return text


def looks_like_reference_row(text: str) -> bool:
    return text.startswith(("РЭ ", "АЭ ", "РЭ,", "АЭ,", "РЭ12"))


def cleanup_text(text: str) -> str:
    text = re.sub(r"[\uf000-\uf8ff]", "", text)
    text = normalize_spaces(text)
    text = text.replace("СИСТЕИМА", "СИСТЕМА")
    text = text.replace("AUTО", "AUTO")
    text = text.replace("IASC1 (1-H210), IASC1 (1-H210)", "IASC1 (1-H210), IASC2 (2-H210)")
    text = repair_known_ocr_text(text)
    text = re.sub(r"(?<=\d)-\s+(?=\d)", "-", text)
    text = re.sub(r"(?<=[^\s(])\((?=см\.)", " (", text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"\s+([,.;:])", r"\1", text)
    return text.strip()


def repair_known_ocr_text(text: str) -> str:
    repairs = {
        "Проверьте наличие напряжения питания на разъеме блока противопожарной":
        "Проверьте наличие напряжения питания на разъеме блока противопожарной защиты (20‑W260) (см. АЭ 26-00-00)",
    }
    return repairs.get(text, text)


def normalize_spaces(text: str) -> str:
    text = re.sub(r"\(cid:\d+\)", _cid_replace, text)
    return " ".join(text.replace("\xa0", " ").replace("\u2009", " ").split())


def _cid_replace(m: re.Match) -> str:
    # Use the module-level _CID_MAP which merges built-ins with learned patterns.
    return _CID_MAP.get(m.group(0)[5:-1], "")


def capitalize_first(text: str) -> str:
    return text if not text else text[0].upper() + text[1:]


def has_cyrillic(text: str) -> bool:
    return any("А" <= char <= "я" or char in "Ёё" for char in text)


def is_cas_fragment(text: str) -> bool:
    if not has_cyrillic(text):
        return True
    return bool(re.fullmatch(r"\(\d+\)(?:\s+[A-ZА-ЯI])?", text))


def should_skip_page_line(line: str) -> bool:
    if PAGE_HEADER_RE.match(line):
        return True
    if line.startswith("ДЕЙСТВИТЕЛЬНО: ВСЕ"):
        return True
    if line.startswith("Стр. "):
        return True
    if FOOTER_WORK_RE.match(line):
        return True
    if FOOTER_SECTION_RE.match(line):
        return True
    if FOOTER_DATE_RE.match(line):
        return True
    if COPYRIGHT_RE.match(line):
        return True
    if BLANK_PAGE_RE.match(line):
        return True
    if SECTION_CAPTION_RE.match(line):
        return True
    if "ЛИСТ РЕГИСТРАЦИИ ИЗМЕНЕНИЙ" in line:
        return True
    if "ПЕРЕЧЕНЬ ДЕЙСТВУЮЩИХ СТРАНИЦ" in line:
        return True
    if line.endswith("– CAS") or line.endswith("- CAS"):
        return True
    if line.endswith("– СОДЕРЖАНИЕ") or line.endswith("- СОДЕРЖАНИЕ"):
        return True
    if line.endswith("– ЛИСТ РЕГИСТРАЦИИ ИЗМЕНЕНИЙ"):
        return True
    if line.endswith("– ПЕРЕЧЕНЬ ДЕЙСТВУЮЩИХ СТРАНИЦ"):
        return True
    return False


def parse_tabular_symptom_rows(lines: list[str]) -> list[str]:
    rows: list[str] = []
    current = ""
    saw_table_header = False
    skip_secondary_block = False

    for raw_line in lines:
        line = cleanup_text(raw_line)
        if not line:
            continue
        if line.startswith("ПРИМЕЧАНИЕ") or re.match(r"^\(\d+\)\s+Признаки неисправности", line):
            break
        if is_secondary_symptom_header_line(line):
            skip_secondary_block = True
            continue
        if is_symptom_table_header(line):
            saw_table_header = True
            continue

        row_match = SYMPTOM_ROW_RE.match(line)
        if row_match and not re.fullmatch(r"(?:\d+\s+)+\d+", line):
            if current:
                rows.append(current)
            current = row_match.group("body")
            skip_secondary_block = False
            continue

        if skip_secondary_block:
            if current and not has_primary_cas_signature(current):
                current = line if re.fullmatch(r"\d+", current) else cleanup_text(f"{current} {line}")
            continue

        if current:
            current = cleanup_text(f"{current} {line}")
        elif saw_table_header:
            current = line

    if current:
        rows.append(current)

    messages = [normalize_symptom_row(row) for row in rows]
    return unique_preserve_order([message for message in messages if message])


def normalize_symptom_row(row: str) -> str:
    row = cleanup_text(strip_secondary_symptom_columns(row))
    row = cleanup_text(re.sub(r"^\d+\s+", "", row))
    if not row or is_symptom_table_header(row) or is_secondary_symptom_header_line(row):
        return ""
    if has_primary_cas_signature(row):
        return normalize_cas_message(row)

    source_first_match = re.match(
        r"^(?P<source>[A-Z][A-Z0-9_-]*(?:,\s*[A-Z][A-Z0-9_-]*)*)\s+(?P<index>\d+)\s+(?P<fault>[A-Z0-9_\-А-Я ]+)\b",
        row,
    )
    if source_first_match:
        return normalize_cas_message(
            " ".join(
                [
                    source_first_match.group("source"),
                    source_first_match.group("index"),
                    source_first_match.group("fault"),
                ]
            )
        )

    if re.search(r"[A-Z][A-Z0-9_-]*(?:,\s*[A-Z][A-Z0-9_-]*)*\s+\d{3,5}", row):
        return normalize_cas_message(row)
    return row


def strip_secondary_symptom_columns(row: str) -> str:
    row = cleanup_text(row)
    normalized = row.translate(OCR_CYRILLIC_LOOKALIKE_MAP).lower()
    marker = "сигнализация сэи локальная сигнализация наблюдаемая неисправность"
    marker_index = normalized.find(marker)
    if marker_index != -1:
        row = cleanup_text(row[:marker_index] + " " + row[marker_index + len(marker) :])
    row = cleanup_text(re.sub(r"\b(?:\d+\s+){2,}\d+\b", "", row))
    return row


_SEI_MARKER   = "сигнализация сэи"
_LOCAL_MARKER = "локальная сигнализация"
_OBS_MARKER   = "наблюдаемая неисправность"


def _split_primary_secondary(row_text: str) -> tuple[str, str, str, str]:
    """Split row text into (primary_cas, sei, local, observed) by detecting inline secondary-column subheaders."""
    row = cleanup_text(row_text)
    normalized = row.translate(OCR_CYRILLIC_LOOKALIKE_MAP).lower()

    sei_i = normalized.find(_SEI_MARKER)
    if sei_i == -1:
        return (row, "", "", "")

    primary = cleanup_text(row[:sei_i])
    rest      = row[sei_i:]
    rest_norm = normalized[sei_i:]

    loc_i = rest_norm.find(_LOCAL_MARKER)
    obs_i = rest_norm.find(_OBS_MARKER)

    sei_end = loc_i if loc_i != -1 else (obs_i if obs_i != -1 else len(rest))
    sei_val = cleanup_text(rest[len(_SEI_MARKER):sei_end])

    loc_val = ""
    if loc_i != -1:
        loc_end = obs_i if obs_i != -1 else len(rest)
        loc_val = cleanup_text(rest[loc_i + len(_LOCAL_MARKER):loc_end])

    obs_val = ""
    if obs_i != -1:
        obs_val = cleanup_text(rest[obs_i + len(_OBS_MARKER):])

    return (primary, sei_val, loc_val, obs_val)


def _parse_secondary_block(lines: list[str]) -> tuple[str, str, str]:
    """Parse collected secondary-block lines (separate-line layout) into (sei, local, observed)."""
    if not lines:
        return ("", "", "")
    text = " ".join(lines)
    _, sei, loc, obs = _split_primary_secondary("Сигнализация СЭИ " + text)
    if not sei and not loc and not obs:
        parts = [l.strip() for l in lines if l.strip()]
        sei = parts[0] if len(parts) > 0 else ""
        loc = parts[1] if len(parts) > 1 else ""
        obs = " ".join(parts[2:]) if len(parts) > 2 else ""
    return (sei, loc, obs)


def _parse_tabular_symptoms_structured(lines: list[str]) -> list[tuple[str, str, str, str]]:
    """Like parse_tabular_symptom_rows but returns (cas, sei, local, observed) per row."""
    rows: list[tuple[str, str, str, str]] = []
    current_primary   = ""
    current_secondary: list[str] = []
    saw_table_header  = False
    in_secondary_block = False

    def flush() -> None:
        nonlocal current_primary, current_secondary, in_secondary_block
        if not current_primary:
            return
        primary, inline_sei, inline_loc, inline_obs = _split_primary_secondary(current_primary)
        block_sei, block_loc, block_obs = _parse_secondary_block(current_secondary)
        rows.append((
            normalize_symptom_row(primary),
            inline_sei or block_sei,
            inline_loc or block_loc,
            inline_obs or block_obs,
        ))
        current_primary = ""
        current_secondary = []
        in_secondary_block = False

    for raw_line in lines:
        line = cleanup_text(raw_line)
        if not line:
            continue
        if line.startswith("ПРИМЕЧАНИЕ") or re.match(r"^\(\d+\)\s+Признаки неисправности", line):
            break
        if is_secondary_symptom_header_line(line):
            in_secondary_block = True
            continue
        if is_symptom_table_header(line):
            saw_table_header = True
            continue

        row_match = SYMPTOM_ROW_RE.match(line)
        if row_match and not re.fullmatch(r"(?:\d+\s+)+\d+", line):
            flush()
            current_primary = row_match.group("body")
            in_secondary_block = False
            continue

        if in_secondary_block:
            if current_primary and not has_primary_cas_signature(current_primary):
                current_primary = line if re.fullmatch(r"\d+", current_primary) else cleanup_text(f"{current_primary} {line}")
            else:
                current_secondary.append(line)
            continue

        if current_primary:
            current_primary = cleanup_text(f"{current_primary} {line}")
        elif saw_table_header:
            current_primary = line

    flush()
    return [(cas, sei, loc, obs) for cas, sei, loc, obs in rows if cas]


def parse_symptoms_section(lines: list[str]) -> tuple[list[str], list[str], list[str], list[str]]:
    """Return (cas_messages, sei_signals, local_signals, observed_faults) for a symptoms section."""
    if has_tabular_symptom_layout(lines):
        structured = _parse_tabular_symptoms_structured(lines)
        if structured:
            # Deduplicate preserving first occurrence and aligned secondary values
            seen: set[str] = set()
            cas_out, sei_out, loc_out, obs_out = [], [], [], []
            for cas, sei, loc, obs in structured:
                if cas and cas not in seen:
                    seen.add(cas)
                    cas_out.append(cas)
                    sei_out.append(sei)
                    loc_out.append(loc)
                    obs_out.append(obs)
            return (cas_out, sei_out, loc_out, obs_out)

    messages = parse_cas_messages(lines)
    empty: list[str] = [""] * len(messages)
    return (messages, list(empty), list(empty), list(empty))


def has_multiple_cas_signatures(row: str) -> bool:
    return count_tabular_bsto_entries(row) > 1 or "**" in row


def has_primary_cas_signature(row: str) -> bool:
    return count_tabular_bsto_entries(row) > 0


def count_tabular_bsto_entries(row: str) -> int:
    normalized = cleanup_text(row).replace("_", " ")
    return sum(1 for _ in TABULAR_BSTO_ENTRY_START_RE.finditer(normalized))


def is_symptom_table_header(line: str) -> bool:
    if any(regex.match(line) for regex in MODERN_SYMPTOM_TABLE_RES):
        return True
    normalized = line.translate(OCR_CYRILLIC_LOOKALIKE_MAP).lower()
    return normalized in {
        "№ аварийно‑сигнальное сообщение краткое описание",
        "№ аварийно-сигнальное сообщение краткое описание",
        "№ аварийно‑сигнальное сообщение",
        "№ аварийно-сигнальное сообщение",
        "источник ин",
        "источник ин краткое описание неисправности",
        "неисправности",
        "1 2 3",
    }


def is_secondary_symptom_header_line(line: str) -> bool:
    normalized = line.translate(OCR_CYRILLIC_LOOKALIKE_MAP).lower()
    if normalized == "4 5 6":
        return True
    return "сигнализация сэи локальная сигнализация наблюдаемая неисправность" in normalized


def has_tabular_symptom_layout(lines: list[str]) -> bool:
    return any(is_symptom_table_header(cleanup_text(line)) for line in lines)


def is_table_header(line: str) -> bool:
    return any(regex.match(line) for regex in TABLE_HEADER_RES)


def nearest_explicit_action(explicit_stack: list[StepNode]) -> StepNode | None:
    for node in reversed(explicit_stack):
        if node.kind == "action":
            return node
    return None


def is_descriptive_action(text: str) -> bool:
    cleaned = cleanup_text(text)
    if not cleaned:
        return False
    lowered = cleaned.lower()
    if lowered.startswith(("между ", "блоком ", "разъем ", "контакт ", "корпус ", "оборудованием ")):
        return True
    if lowered.startswith("в зависимости "):
        return True
    return cleaned[0].islower()


def is_setup_search_action(text: str) -> bool:
    lowered = cleanup_text(text).lower()
    return lowered.startswith(("демонтируйте ", "снимите ", "отсоедините "))


def unique_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def dedupe_transitions(transitions: list[Transition]) -> list[Transition]:
    seen: set[tuple[str, str, str, str]] = set()
    result: list[Transition] = []
    for transition in transitions:
        key = (
            transition.current_step,
            transition.result,
            transition.next_step,
            transition.step_type,
        )
        if key not in seen:
            seen.add(key)
            result.append(transition)
    return result
