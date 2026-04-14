from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_PATTERNS_PATH = Path(__file__).parent / "learned_patterns.json"

# Built-in CID mappings discovered from FIM 2022 chapter 74 font encoding issues.
# cid:3  → space   (non-printable glyph used instead of U+0020)
# cid:995 → hyphen (non-printable glyph used instead of U+002D)
_BUILTIN_CID_MAP: dict[str, str] = {"3": " ", "995": "-"}

_VALID_SECTION_TARGETS = frozenset(
    {
        "symptoms",
        "causes",
        "references",
        "preparatory",
        "confirmation",
        "search",
        "resolution_confirmation",
        "closing",
        "notes",
    }
)

_CID_NOTE_RE = re.compile(
    r"\(cid:(\d+)\)\s*(?:→\s*|(?:represents|means|is\s+a?\s*)[ \t]+)([a-zа-яё]+)",
    re.IGNORECASE,
)

# Simple in-process cache so callers don't hit the filesystem repeatedly.
_cache: dict[str, Any] | None = None


def _load() -> dict[str, Any]:
    global _cache
    if _cache is not None:
        return _cache
    if _PATTERNS_PATH.exists():
        try:
            data = json.loads(_PATTERNS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _cache = data
                return _cache
        except Exception:
            pass
    _cache = {}
    return _cache


def load_patterns() -> dict[str, Any]:
    """Return a copy of the currently cached (or freshly loaded) patterns dict."""
    return dict(_load())


def save_patterns(patterns: dict[str, Any]) -> None:
    """Persist patterns to disk and update in-process cache."""
    _save(patterns)


def _save(patterns: dict[str, Any]) -> None:
    global _cache
    _PATTERNS_PATH.write_text(
        json.dumps(patterns, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _cache = patterns


def invalidate_cache() -> None:
    global _cache
    _cache = None


# ── Family-aware helpers ─────────────────────────────────────────────────────

def _family_key(family: str) -> str:
    """Normalise family name to a safe JSON key."""
    return family.strip().lower().replace(" ", "_") or "default"


def get_cid_map(family: str = "default") -> dict[str, str]:
    """
    Return merged CID→character map.

    Layers (last wins):
      1. Built-in defaults (_BUILTIN_CID_MAP)
      2. Global learned mappings (applies to all families)
      3. Family-specific learned mappings
    """
    result = dict(_BUILTIN_CID_MAP)
    data = _load()
    result.update(data.get("cid_mappings", {}))
    fk = _family_key(family)
    result.update(data.get("families", {}).get(fk, {}).get("cid_mappings", {}))
    return result


def get_section_aliases(family: str = "default") -> dict[str, str]:
    """
    Return section-name → field-key aliases.

    Layers (last wins):
      1. Global learned aliases
      2. Family-specific learned aliases
    """
    data = _load()
    result: dict[str, str] = dict(data.get("section_aliases", {}))
    fk = _family_key(family)
    result.update(data.get("families", {}).get(fk, {}).get("section_aliases", {}))
    return result


def update_from_blueprint(
    blueprint: dict[str, Any],
    family: str = "default",
    current_section_keys: set[str] | None = None,
) -> bool:
    """
    Extract learnable patterns from an LLM extraction_blueprint and persist them.

    Patterns are stored under the given document *family* namespace so they don't
    contaminate CID or section maps for other document families.

    Returns True if any new patterns were saved.
    """
    changed = False
    fk = _family_key(family)
    patterns = dict(_load())
    families: dict[str, Any] = dict(patterns.get("families", {}))
    fam_data: dict[str, Any] = dict(families.get(fk, {}))

    # ── CID mappings from table_handling_notes ──────────────────────────────
    cid_map: dict[str, str] = dict(fam_data.get("cid_mappings", {}))
    for note in blueprint.get("table_handling_notes", []):
        for m in _CID_NOTE_RE.finditer(note):
            cid_num, meaning = m.group(1), m.group(2).lower()
            if cid_num in cid_map:
                continue
            if meaning in ("space", "пробел"):
                cid_map[cid_num] = " "
                changed = True
            elif meaning in ("hyphen", "dash", "дефис", "тире"):
                cid_map[cid_num] = "-"
                changed = True

    # ── Section aliases from section_heading_map ─────────────────────────────
    section_aliases: dict[str, str] = dict(fam_data.get("section_aliases", {}))
    for item in blueprint.get("section_heading_map", []):
        heading = (item.get("pdf_heading") or "").strip()
        target = (item.get("target_field") or "").strip()
        if (
            heading
            and target in _VALID_SECTION_TARGETS
            and heading not in section_aliases
            and (current_section_keys is None or heading not in current_section_keys)
        ):
            section_aliases[heading] = target
            changed = True

    if changed:
        fam_data["cid_mappings"] = cid_map
        fam_data["section_aliases"] = section_aliases
        families[fk] = fam_data
        patterns["families"] = families
        _save(patterns)

    return changed
