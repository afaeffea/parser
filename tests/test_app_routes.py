from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module
from fim_parser import storage
from fim_parser.csv_export import OP_HEADER
from fim_parser.models import WorkItem


class AppRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.generated_dir = Path(self.temp_dir.name) / "generated"
        self.generated_patch = patch.object(app_module, "GENERATED_DIR", self.generated_dir)
        self.generated_patch.start()
        self.addCleanup(self.generated_patch.stop)
        self.generated_dir.mkdir(exist_ok=True)

        self.db_path = Path(self.temp_dir.name) / "test.sqlite3"
        self.db_patch = patch.object(storage, "DB_PATH", self.db_path)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        storage.init_storage()

        app_module.app.config["JOB_RUN_INLINE"] = True
        self.addCleanup(lambda: app_module.app.config.pop("JOB_RUN_INLINE", None))

        self.client = app_module.app.test_client()

    def test_index_contains_progress_panel(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("data-progress-panel", html)
        self.assertIn("GPT-5.4 + reasoning", html)
        self.assertIn("pollJob(", html)

    def test_health_returns_ok_json(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})

    def test_parse_missing_file_returns_json_for_fetch_requests(self) -> None:
        response = self.client.post(
            "/parse",
            headers={
                "Accept": "application/json",
                "X-Requested-With": "fetch",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "Выберите PDF-файл."})

    def test_parse_fetch_returns_status_url_and_completed_metadata(self) -> None:
        work = WorkItem(
            document_code="21-21-00-801-801",
            title="System failure",
            system_name="AIR CONDITIONING",
            cas_messages=["AIR RECIRC FAULT (CAUTION)"],
            causes=["Wiring"],
        )

        def fake_write_exman(_work_items, path: Path) -> int:
            path.write_text("header\nrow\n", encoding="utf-8-sig")
            return 1

        def fake_write_op(_work_items, path: Path) -> int:
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                handle.write(";".join(OP_HEADER) + "\n")
                handle.write(";".join(["AIR RECIRC FAULT", "ACS1", "100", "RECIRC_FAIL", "AIR CONDITIONING", "21-21-00-801-801", "Step 1", "YES", "Reset controller"]) + "\n")
                handle.write(";".join(["AIR RECIRC FAULT", "ACS1", "200", "RECIRC_WARN", "AIR CONDITIONING", "21-21-00-801-802", "Step 2", "NO", "Inspect wiring"]) + "\n")
            return 2

        with (
            patch.object(app_module.Fim2010Parser, "parse_bytes", return_value=[work]),
            patch.object(app_module, "write_exman_csv", side_effect=fake_write_exman),
            patch.object(app_module, "write_op_csv", side_effect=fake_write_op),
        ):
            response = self.client.post(
                "/parse",
                data={"pdf_file": (io.BytesIO(b"%PDF-1.4 fake"), "sample.pdf")},
                content_type="multipart/form-data",
                headers={
                    "Accept": "application/json",
                    "X-Requested-With": "fetch",
                },
            )

        self.assertEqual(response.status_code, 202)
        payload = response.get_json()
        self.assertIn("status_url", payload)
        self.assertIn("redirect_url", payload)

        status_response = self.client.get(payload["status_url"])
        self.assertEqual(status_response.status_code, 200)
        status_payload = status_response.get_json()
        self.assertEqual(status_payload["status"], "completed")
        self.assertEqual(status_payload["progress"], 100)
        self.assertEqual(status_payload["progress_step"], 4)
        self.assertEqual(status_payload["works"], 1)
        self.assertEqual(status_payload["exman_rows"], 1)
        self.assertEqual(status_payload["op_rows"], 2)
        self.assertEqual(status_payload["section_code"], "21")
        self.assertIn("exman_rrj95.21.csv", status_payload["files"])
        self.assertIn("op_rrj95.21.csv", status_payload["files"])
        self.assertTrue(any(name.startswith("rrj95_21_") and name.endswith(".zip") for name in status_payload["files"]))

        stored_rules = storage.list_rules(payload["job_id"])
        self.assertEqual(len(stored_rules), 2)
        self.assertEqual(stored_rules[0]["alarm_text"], "AIR RECIRC FAULT")
        self.assertEqual(stored_rules[0]["work_name"], "Step 1")

    def test_parse_fetch_exposes_failed_status_when_no_works_found(self) -> None:
        with patch.object(app_module.Fim2010Parser, "parse_bytes", return_value=[]):
            response = self.client.post(
                "/parse",
                data={"pdf_file": (io.BytesIO(b"%PDF-1.4 fake"), "empty.pdf")},
                content_type="multipart/form-data",
                headers={
                    "Accept": "application/json",
                    "X-Requested-With": "fetch",
                },
            )

        self.assertEqual(response.status_code, 202)
        payload = response.get_json()
        status_response = self.client.get(payload["status_url"])
        self.assertEqual(status_response.status_code, 200)
        status_payload = status_response.get_json()
        self.assertEqual(status_payload["status"], "failed")
        self.assertEqual(status_payload["error_message"], app_module.NOT_FOUND_WORKS_MESSAGE)

    def test_rule_update_and_delete_rebuild_csv(self) -> None:
        work = WorkItem(
            document_code="26-10-00-810-801",
            title="Fire protection failure",
            system_name="FIRE PROTECTION",
            cas_messages=["FIRE DET AND IND FAULT (CAUTION)"],
            causes=["Controller"],
        )

        def fake_write_exman(_work_items, path: Path) -> int:
            path.write_text("header\nrow\n", encoding="utf-8-sig")
            return 1

        def fake_write_op(_work_items, path: Path) -> int:
            with path.open("w", encoding="utf-8-sig", newline="") as handle:
                handle.write(";".join(OP_HEADER) + "\n")
                handle.write(";".join(["FIRE DET AND IND FAULT", "FPS1", "100", "LOST_PWR_A", "FIRE PROTECTION", "26-10-00-810-801", "Step 1", "NO", "Inspect harness"]) + "\n")
            return 1

        with (
            patch.object(app_module.Fim2010Parser, "parse_bytes", return_value=[work]),
            patch.object(app_module, "write_exman_csv", side_effect=fake_write_exman),
            patch.object(app_module, "write_op_csv", side_effect=fake_write_op),
        ):
            response = self.client.post(
                "/parse",
                data={"pdf_file": (io.BytesIO(b"%PDF-1.4 fake"), "fire.pdf")},
                content_type="multipart/form-data",
                headers={
                    "Accept": "application/json",
                    "X-Requested-With": "fetch",
                },
            )

        payload = response.get_json()
        job_id = payload["job_id"]
        stored_rule = storage.list_rules(job_id)[0]

        update_response = self.client.post(
            f"/knowledge/{job_id}/rules/{stored_rule['id']}/update",
            data={
                "step_number": "1",
                "condition_text": "FIRE DET AND IND FAULT FPS2 200 ARINC_FAIL",
                "result_text": "YES",
                "action_text": "Replace module",
                "reference_text": "26-10-00-810-802",
            },
            follow_redirects=False,
        )
        self.assertEqual(update_response.status_code, 302)

        updated_rule = storage.list_rules(job_id)[0]
        self.assertEqual(updated_rule["condition_text"], "FIRE DET AND IND FAULT FPS2 200 ARINC_FAIL")
        self.assertEqual(updated_rule["bsto_source"], "FPS2")
        self.assertEqual(updated_rule["documentation_text"], "26-10-00-810-802")

        op_csv_path = next(self.generated_dir.joinpath(job_id).glob("op_rrj95.*.csv"))
        op_csv_text = op_csv_path.read_text(encoding="utf-8-sig")
        self.assertIn("FPS2", op_csv_text)
        self.assertIn("Replace module", op_csv_text)

        delete_response = self.client.post(
            f"/knowledge/{job_id}/rules/{updated_rule['id']}/delete",
            follow_redirects=False,
        )
        self.assertEqual(delete_response.status_code, 302)
        self.assertEqual(storage.list_rules(job_id), [])
        op_csv_text_after_delete = op_csv_path.read_text(encoding="utf-8-sig")
        self.assertEqual(len([line for line in op_csv_text_after_delete.splitlines() if line.strip()]), 1)


if __name__ == "__main__":
    unittest.main()
