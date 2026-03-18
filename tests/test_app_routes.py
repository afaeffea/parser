from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module
from fim_parser.models import WorkItem


class AppRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.generated_dir = Path(self.temp_dir.name)
        self.generated_patch = patch.object(app_module, "GENERATED_DIR", self.generated_dir)
        self.generated_patch.start()
        self.addCleanup(self.generated_patch.stop)
        self.generated_dir.mkdir(exist_ok=True)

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
            title="Отказ системы",
            system_name="СИСТЕМА КОНДИЦИОНИРОВАНИЯ",
            cas_messages=["AIR RECIRC FAULT (CAUTION)"],
            causes=["Электропроводка"],
        )

        def fake_write_exman(_work_items, path: Path) -> int:
            path.write_text("header\nrow\n", encoding="utf-8-sig")
            return 1

        def fake_write_op(_work_items, path: Path) -> int:
            path.write_text("header\nrow1\nrow2\n", encoding="utf-8-sig")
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


if __name__ == "__main__":
    unittest.main()
