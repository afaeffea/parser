from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

import app
from fim_parser.csv_export import OP_HEADER, split_fim22_symptom, write_op_csv_from_llm_data
from fim_parser.parser import normalize_symptom_row


LLM_STYLE_SYMPTOM = (
    "AFA_COM1_11_A429_invalid_from_IRS1_и/или_"
    "AFA_COM1_51_IRS1_discarded_и/или_"
    "AFA_MON1_11_A429_invalid_from_IRS1_и/или_"
    "AFA_MON1_51_IRS1_discarded_и/или_"
    "AFA_COM2_11_A429_invalid_from_IRS1_и/или_"
    "AFA_COM2_51_IRS1_discarded_и/или_"
    "AFA_MON2_11_A429_invalid_from_IRS1_и/или_"
    "AFA_MON2_51_IRS1_discarded"
)

TABLE_STYLE_SYMPTOM = (
    "AFA COM1 11 A429 invalid from IRS1 и/или "
    "AFA COM1 51 IRS1 discarded и/или "
    "AFA MON1 11 A429 invalid from IRS1 и/или "
    "AFA MON1 51 IRS1 discarded и/или "
    "AFA COM2 11 A429 invalid from IRS1 и/или "
    "AFA COM2 51 IRS1 discarded и/или "
    "AFA MON2 11 A429 invalid from IRS1 и/или "
    "AFA MON2 51 IRS1 discarded"
)


class ParserExportRegressionTests(unittest.TestCase):
    def test_split_fim22_symptom_handles_llm_underscored_value(self) -> None:
        structured = split_fim22_symptom(LLM_STYLE_SYMPTOM)

        self.assertIn("AFA COM1", structured.source)
        self.assertIn("AFA MON2", structured.source)
        self.assertEqual(structured.index, "11 | 51 | 11 | 51 | 11 | 51 | 11 | 51")
        self.assertIn("A429 invalid from IRS1", structured.short)
        self.assertIn("IRS1 discarded", structured.short)

    def test_normalize_symptom_row_keeps_all_bsto_entries(self) -> None:
        normalized = normalize_symptom_row(TABLE_STYLE_SYMPTOM)

        self.assertIn("AFA COM1 11 A429 invalid from IRS1", normalized)
        self.assertIn("AFA MON2 51 IRS1 discarded", normalized)

    def test_write_op_csv_from_llm_data_populates_neighbor_columns(self) -> None:
        llm_items = [
            {
                "document_code": "22-00-00-000-000",
                "system_name": "TEST SYSTEM",
                "cas_messages": [LLM_STYLE_SYMPTOM],
                "sei_signals": [""],
                "local_signals": [""],
                "observed_faults": [""],
                "causes": ["Cause"],
                "preparatory_steps": [],
                "transitions": [
                    {
                        "step_type": "Поиск и устранение неисправности",
                        "current_step": "Check",
                        "result": "Done",
                        "next_step": "Next",
                    }
                ],
                "resolution_confirmation_steps": [],
            }
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "op.csv"
            write_op_csv_from_llm_data(llm_items, csv_path)

            with csv_path.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle, delimiter=";"))

        data_row = rows[1]
        self.assertEqual(data_row[1], "AFA COM1 | AFA COM1 | AFA MON1 | AFA MON1 | AFA COM2 | AFA COM2 | AFA MON2 | AFA MON2")
        self.assertEqual(data_row[2], "11 | 51 | 11 | 51 | 11 | 51 | 11 | 51")
        self.assertIn("A429 invalid from IRS1", data_row[3])
        self.assertIn("IRS1 discarded", data_row[3])

    def test_parse_rules_from_op_csv_uses_current_column_layout(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            job_dir = Path(temp_dir)
            op_path = job_dir / "op_rrj95.22.csv"
            with op_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle, delimiter=";")
                writer.writerow(OP_HEADER)
                writer.writerow(
                    [
                        "",
                        "AFA COM1",
                        "11",
                        "A429 invalid from IRS1",
                        "",
                        "",
                        "",
                        "NAV",
                        "22-00-00-000-000",
                        "Check IRS1",
                        "Done",
                        "Next step",
                    ]
                )

            rules = app.parse_rules_from_op_csv(job_dir)
            self.assertEqual(len(rules), 1)
            rule = rules[0]
            self.assertEqual(rule["system_name"], "NAV")
            self.assertEqual(rule["documentation_text"], "22-00-00-000-000")
            self.assertEqual(rule["work_name"], "Check IRS1")
            self.assertEqual(rule["result_text"], "Done")
            self.assertEqual(rule["action_text"], "Next step")

            snapshot_path = job_dir / "snapshot.csv"
            app.write_rules_snapshot_csv(snapshot_path, rules)
            with snapshot_path.open(encoding="utf-8-sig", newline="") as handle:
                snapshot_rows = list(csv.reader(handle, delimiter=";"))

        self.assertEqual(len(snapshot_rows[1]), len(OP_HEADER))
        self.assertEqual(snapshot_rows[1][7], "NAV")
        self.assertEqual(snapshot_rows[1][8], "22-00-00-000-000")
        self.assertEqual(snapshot_rows[1][9], "Check IRS1")
        self.assertEqual(snapshot_rows[1][10], "Done")
        self.assertEqual(snapshot_rows[1][11], "Next step")


if __name__ == "__main__":
    unittest.main()
