from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fim_parser import storage


class StorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "test.sqlite3"
        self.db_patch = patch.object(storage, "DB_PATH", self.db_path)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        storage.init_storage()

    def test_init_storage_seeds_default_templates(self) -> None:
        templates = storage.list_templates()
        codes = [template["code"] for template in templates]
        self.assertIn("fim2010", codes)
        self.assertIn("fim2022", codes)
        self.assertIn("autoadapt", codes)

    def test_document_rules_and_history_roundtrip(self) -> None:
        storage.create_document_record(
            job_id="job123",
            filename="sample.pdf",
            filepath="C:/tmp/sample.pdf",
            status="uploaded",
            template_code="fim2022",
            llm_analysis_enabled=False,
            file_size=1024,
            pages_count=12,
        )
        storage.update_document_record(
            "job123",
            status="completed",
            section_code="26",
            works_count=5,
            exman_rows=10,
            op_rows=15,
            parse_success=1,
        )
        storage.replace_rules_for_job(
            "job123",
            [
                {
                    "step_number": "1",
                    "condition_text": "FIRE DET AND IND FAULT FPS1 100 LOST_PWR_A",
                    "result_text": "YES",
                    "action_text": "Check controller",
                    "reference_text": "26-10-00-810-801",
                    "alarm_text": "FIRE DET AND IND FAULT",
                    "bsto_source": "FPS1",
                    "bsto_index": "100",
                    "fault_short_name": "LOST_PWR_A",
                    "system_name": "FIRE PROTECTION",
                    "documentation_text": "26-10-00-810-801",
                    "work_name": "Controller test",
                    "sort_order": 1,
                }
            ],
            "fim2022",
        )
        storage.record_processing_history(
            job_id="job123",
            template_code="fim2022",
            rules_count=15,
            status="completed",
            csv_exported=True,
        )

        documents = storage.list_documents()
        self.assertEqual(documents[0]["job_id"], "job123")
        self.assertEqual(documents[0]["status"], "completed")
        self.assertEqual(documents[0]["rules_count"], 15)

        rules = storage.list_rules("job123")
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["action_text"], "Check controller")
        self.assertEqual(rules[0]["alarm_text"], "FIRE DET AND IND FAULT")
        self.assertEqual(rules[0]["system_name"], "FIRE PROTECTION")

        history = storage.list_processing_history()
        self.assertEqual(history[0]["job_id"], "job123")
        self.assertEqual(history[0]["status"], "completed")
        self.assertEqual(history[0]["csv_exported"], 1)

    def test_update_and_delete_rule(self) -> None:
        storage.create_document_record(
            job_id="job321",
            filename="another.pdf",
            filepath="C:/tmp/another.pdf",
            status="completed",
            template_code="fim2022",
            llm_analysis_enabled=False,
            file_size=2048,
            pages_count=10,
        )
        storage.replace_rules_for_job(
            "job321",
            [
                {
                    "step_number": "1",
                    "condition_text": "INITIAL CONDITION",
                    "result_text": "NO",
                    "action_text": "Inspect harness",
                    "reference_text": "26-20-00-810-801",
                    "documentation_text": "26-20-00-810-801",
                    "work_name": "Harness inspection",
                    "sort_order": 1,
                }
            ],
            "fim2022",
        )

        initial_rule = storage.list_rules("job321")[0]
        updated = storage.update_rule(
            "job321",
            initial_rule["id"],
            condition_text="UPDATED CONDITION",
            result_text="YES",
            action_text="Replace unit",
            documentation_text="26-20-00-810-802",
        )
        self.assertTrue(updated)

        updated_rule = storage.list_rules("job321")[0]
        self.assertEqual(updated_rule["condition_text"], "UPDATED CONDITION")
        self.assertEqual(updated_rule["result_text"], "YES")
        self.assertEqual(updated_rule["documentation_text"], "26-20-00-810-802")

        deleted = storage.delete_rule("job321", updated_rule["id"])
        self.assertTrue(deleted)
        self.assertEqual(storage.list_rules("job321"), [])


if __name__ == "__main__":
    unittest.main()
