from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fim_parser.llm_analysis import (
    ANALYSIS_REPORT_JSON,
    ANALYSIS_REPORT_MD,
    build_current_parser_logic_snapshot,
    build_local_parse_summary,
    render_analysis_markdown,
    resolve_temperature,
    should_retry_without_temperature,
    write_analysis_artifacts,
)
from fim_parser.models import WorkItem


class LlmAnalysisHelpersTest(unittest.TestCase):
    def test_resolve_temperature_supports_value_or_empty(self) -> None:
        self.assertEqual(resolve_temperature("0.1"), 0.1)
        self.assertEqual(resolve_temperature(0.2), 0.2)
        self.assertIsNone(resolve_temperature(""))
        self.assertIsNone(resolve_temperature(None))

    def test_should_retry_without_temperature_for_unsupported_parameter(self) -> None:
        exc = RuntimeError("Unsupported parameter: temperature is not supported with reasoning")
        self.assertTrue(should_retry_without_temperature(exc))
        self.assertFalse(should_retry_without_temperature(RuntimeError("network timeout")))

    def test_build_current_parser_logic_snapshot_contains_expected_keys(self) -> None:
        snapshot = build_current_parser_logic_snapshot()
        self.assertIn("work_header_regex", snapshot)
        self.assertIn("known_sections", snapshot)
        self.assertIn("source_excerpt", snapshot)
        self.assertTrue(snapshot["source_excerpt"])

    def test_build_local_parse_summary_uses_work_items(self) -> None:
        work = WorkItem(
            document_code="21-21-00-801-801",
            title="Отказ системы подачи и рециркуляции воздуха",
            system_name="СИСТЕМА КОНДИЦИОНИРОВАНИЯ ВОЗДУХА",
            cas_messages=["AIR RECIRC FAULT (CAUTION)"],
            causes=["Электропроводка"],
        )
        summary = build_local_parse_summary("sample.pdf", [work], None)
        self.assertTrue(summary["parse_success"])
        self.assertEqual(summary["work_count"], 1)
        self.assertEqual(summary["first_work_preview"]["document_code"], work.document_code)

    def test_write_analysis_artifacts_creates_json_and_markdown(self) -> None:
        report = {
            "detected_document": {
                "family": "RRJ-95",
                "document_code_or_title": "FIM 2022 section 26",
                "revision_or_version": "02_07",
                "document_year": "2022",
                "evidence_pages": [1, 2, 3],
            },
            "compatibility_assessment": "needs_rewrite",
            "summary": "Новый документ требует переписывания логики секций и CAS.",
            "parser_match": {
                "can_reuse_current_work_header_logic": False,
                "can_reuse_current_section_detection": False,
                "can_reuse_current_cas_extraction": False,
                "can_reuse_current_cause_extraction": True,
                "can_reuse_current_step_tree_logic": False,
                "main_breakpoints": ["section headings changed"],
            },
            "rewrite_tasks": [
                {
                    "priority": "high",
                    "parser_area": "section detection",
                    "current_logic": "SECTION_KEYS expects 2010 headings",
                    "new_document_pattern": "2022 headings differ",
                    "why_it_breaks": "regex mismatch",
                    "what_to_change": "introduce versioned section mapping",
                    "suggested_code_targets": ["fim_parser/parser.py:parse_work_block"],
                    "suggested_regex_or_algorithm": "build version-specific section aliases",
                    "evidence_pages": [5, 6],
                    "confidence": 0.91,
                }
            ],
            "extraction_blueprint": {
                "work_header_patterns": ["РАБОТА 26-.."],
                "section_heading_map": [
                    {"pdf_heading": "Признаки неисправности", "target_field": "symptoms", "notes": "same"}
                ],
                "cas_patterns": ["FIRE ... FAULT"],
                "cause_patterns": ["(1) ..."],
                "step_markers": ["A.", "(1)", "-"],
                "table_handling_notes": ["some tables must be ignored"],
            },
            "migration_plan": ["Add version detector", "Split parser strategies"],
            "risks": ["OCR noise"],
            "analysis_meta": {
                "model": "gpt-5.4",
                "reasoning_effort": "high",
                "temperature_requested": 0.1,
                "temperature_applied": 0.1,
                "page_limit": 30,
                "source_pdf": "sample.pdf",
                "excerpt_pdf": "analysis_first_30_pages.pdf",
            },
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            json_path, md_path = write_analysis_artifacts(Path(temp_dir), report)
            self.assertEqual(json_path.name, ANALYSIS_REPORT_JSON)
            self.assertEqual(md_path.name, ANALYSIS_REPORT_MD)
            self.assertTrue(json.loads(json_path.read_text(encoding="utf-8"))["summary"])
            self.assertIn("# Parser adaptation report", md_path.read_text(encoding="utf-8"))
            self.assertIn("needs_rewrite", render_analysis_markdown(report))
            self.assertIn("Temperature applied: 0.1", render_analysis_markdown(report))


if __name__ == "__main__":
    unittest.main()
