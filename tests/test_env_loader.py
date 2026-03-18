from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from fim_parser.env_loader import load_project_env, parse_env_line


class EnvLoaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._original_env = os.environ.copy()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._original_env)

    def test_parse_env_line_supports_comments_quotes_and_export(self) -> None:
        self.assertEqual(parse_env_line("OPENAI_API_KEY=sk-test"), ("OPENAI_API_KEY", "sk-test"))
        self.assertEqual(parse_env_line("export OPENAI_ANALYSIS_MODEL=gpt-5.4"), ("OPENAI_ANALYSIS_MODEL", "gpt-5.4"))
        self.assertEqual(parse_env_line('OPENAI_REASONING_EFFORT="high"'), ("OPENAI_REASONING_EFFORT", "high"))
        self.assertEqual(
            parse_env_line("OPENAI_ANALYSIS_TIMEOUT_SEC=600 # seconds"),
            ("OPENAI_ANALYSIS_TIMEOUT_SEC", "600"),
        )
        self.assertIsNone(parse_env_line("# comment"))
        self.assertIsNone(parse_env_line("JUST_TEXT"))

    def test_load_project_env_reads_values_without_overriding_existing_variables(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "OPENAI_API_KEY=sk-file",
                        "OPENAI_ANALYSIS_MODEL=gpt-5.4",
                        "OPENAI_ANALYSIS_TEMPERATURE=0.1",
                    ]
                ),
                encoding="utf-8",
            )

            os.environ["OPENAI_API_KEY"] = "sk-existing"
            loaded_path = load_project_env(env_path)

            self.assertEqual(loaded_path, env_path.resolve())
            self.assertEqual(os.environ["OPENAI_API_KEY"], "sk-existing")
            self.assertEqual(os.environ["OPENAI_ANALYSIS_MODEL"], "gpt-5.4")
            self.assertEqual(os.environ["OPENAI_ANALYSIS_TEMPERATURE"], "0.1")

    def test_load_project_env_can_override_existing_variables(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / ".env"
            env_path.write_text("OPENAI_API_KEY=sk-updated\n", encoding="utf-8")

            os.environ["OPENAI_API_KEY"] = "sk-old"
            load_project_env(env_path)
            load_project_env(env_path, override=True)

            self.assertEqual(os.environ["OPENAI_API_KEY"], "sk-updated")


if __name__ == "__main__":
    unittest.main()
