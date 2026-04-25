from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

import app
from fim_parser.csv_export import (
    OP_HEADER,
    split_fim22_symptom,
    symptoms_for_export,
    write_op_csv_from_llm_data,
)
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

BSTO_TRIPLET_SYMPTOM = (
    "COM HF 1 FAULT HF1 8 Ant. Coupler Failure "
    "и/или HF1 9 Ant. Cplr Pressure Warng "
    "и/или HF1 10 Ant. Cplr Pressure Fail"
)


def _identity(text: str) -> str:
    return text


class SymptomExpansionTests(unittest.TestCase):
    def test_symptoms_for_export_splits_triplet_into_separate_rows(self) -> None:
        symptoms = symptoms_for_export(BSTO_TRIPLET_SYMPTOM, _identity)

        self.assertEqual(len(symptoms), 3)
        self.assertEqual([s.source for s in symptoms], ["HF1", "HF1", "HF1"])
        self.assertEqual([s.index for s in symptoms], ["8", "9", "10"])
        self.assertIn("Ant. Coupler Failure", symptoms[0].short)
        self.assertIn("Ant. Cplr Pressure Warng", symptoms[1].short)
        self.assertIn("Ant. Cplr Pressure Fail", symptoms[2].short)
        # Alarm text is propagated to every row
        alarms = {s.alarm for s in symptoms}
        self.assertEqual(len(alarms), 1)
        self.assertIn("COM HF 1 FAULT", next(iter(alarms)))

    def test_symptoms_for_export_preserves_llm_underscored_entries(self) -> None:
        symptoms = symptoms_for_export(LLM_STYLE_SYMPTOM, _identity)

        # Eight entries with distinct sources + indices
        self.assertEqual(len(symptoms), 8)
        sources = [s.source for s in symptoms]
        self.assertEqual(
            sources,
            [
                "AFA COM1", "AFA COM1",
                "AFA MON1", "AFA MON1",
                "AFA COM2", "AFA COM2",
                "AFA MON2", "AFA MON2",
            ],
        )
        indices = [s.index for s in symptoms]
        self.assertEqual(indices, ["11", "51", "11", "51", "11", "51", "11", "51"])

    def test_symptoms_for_export_unstructured_falls_back_to_raw_short(self) -> None:
        symptoms = symptoms_for_export("Just a free text, not structured.", _identity)

        self.assertEqual(len(symptoms), 1)
        self.assertEqual(symptoms[0].source, "")
        self.assertEqual(symptoms[0].index, "")
        self.assertIn("free text", symptoms[0].short)

    def test_split_fim22_symptom_still_joins_for_legacy_use(self) -> None:
        # split_fim22_symptom keeps the joined-with-| behavior for any code
        # path that still needs a single condensed representation.
        structured = split_fim22_symptom(LLM_STYLE_SYMPTOM)

        self.assertIn("AFA COM1", structured.source)
        self.assertIn("AFA MON2", structured.source)
        self.assertEqual(structured.index, "11 | 51 | 11 | 51 | 11 | 51 | 11 | 51")

    def test_normalize_symptom_row_keeps_all_bsto_entries(self) -> None:
        normalized = normalize_symptom_row(TABLE_STYLE_SYMPTOM)

        self.assertIn("AFA COM1 11 A429 invalid from IRS1", normalized)
        self.assertIn("AFA MON2 51 IRS1 discarded", normalized)


class ExportRoundTripTests(unittest.TestCase):
    def test_write_op_csv_from_llm_data_emits_one_row_per_bsto_entry(self) -> None:
        llm_items = [
            {
                "document_code": "22-00-00-000-000",
                "system_name": "TEST SYSTEM",
                "cas_messages": [BSTO_TRIPLET_SYMPTOM],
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

        # Expect 1 header + 3 data rows (one per BSTO entry), not a single joined row
        self.assertEqual(len(rows), 4)
        data_rows = rows[1:]
        # Every row must expose a single clean source/index/short without '|'
        for row in data_rows:
            self.assertNotIn(" | ", row[1])
            self.assertNotIn(" | ", row[2])
            self.assertNotIn(" | ", row[3])

        self.assertEqual([r[1] for r in data_rows], ["HF1", "HF1", "HF1"])
        self.assertEqual([r[2] for r in data_rows], ["8", "9", "10"])
        self.assertIn("Ant. Coupler Failure", data_rows[0][3])
        self.assertIn("Ant. Cplr Pressure Warng", data_rows[1][3])
        self.assertIn("Ant. Cplr Pressure Fail", data_rows[2][3])

    def test_parse_rules_from_op_csv_uses_current_column_layout(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            job_dir = Path(temp_dir)
            op_path = job_dir / "op_rrj95.22.csv"
            with op_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle, delimiter=";")
                writer.writerow(OP_HEADER)
                writer.writerow(
                    [
                        "",                         # 0 alarm
                        "AFA COM1",                 # 1 bsto_source
                        "11",                       # 2 bsto_index
                        "A429 invalid from IRS1",   # 3 short
                        "",                         # 4 sei
                        "",                         # 5 local
                        "",                         # 6 observed
                        "NAV",                      # 7 system
                        "22-00-00-000-000",         # 8 documentation
                        "Check IRS1",               # 9 work_name
                        "Done",                     # 10 result
                        "Next step",                # 11 action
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
