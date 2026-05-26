from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .storage import get_template
from .template_profiles import decode_parser_profile


@dataclass(frozen=True)
class LocalTemplateContext:
    template_code: str
    template: dict[str, Any] | None
    has_profile_json: bool
    profile: dict[str, Any]
    name: str

    @property
    def is_local(self) -> bool:
        return self.has_profile_json

    @property
    def is_readable(self) -> bool:
        return not self.has_profile_json or bool(self.profile)

    @property
    def profile_version(self) -> int:
        if not self.has_profile_json:
            return 0
        if self.profile:
            try:
                return int(self.profile.get("version") or self.template_profile_version or 1)
            except (TypeError, ValueError):
                return 1
        return self.template_profile_version or 1

    @property
    def template_profile_version(self) -> int:
        if not self.template:
            return 0
        try:
            return int(self.template.get("profile_version") or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def aircraft_family(self) -> str:
        if self.profile:
            family = str(self.profile.get("family") or "").strip()
            if family:
                return family
        return str((self.template or {}).get("aircraft_family") or "").strip()


def load_local_template_context(template_code: str) -> LocalTemplateContext:
    template = get_template(template_code)
    raw_profile = str((template or {}).get("parser_profile_json") or "").strip()
    return LocalTemplateContext(
        template_code=template_code,
        template=template,
        has_profile_json=bool(raw_profile),
        profile=decode_parser_profile(template),
        name=str((template or {}).get("name") or template_code),
    )
