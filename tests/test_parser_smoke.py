from __future__ import annotations

import unittest
from pathlib import Path

from fim_parser import Fim2010Parser


PDF_21 = Path(r"c:\Users\user1\Downloads\Пример 1.pdf")
PDF_26 = Path(r"c:\Users\user1\Downloads\Пример 1 1.pdf")


@unittest.skipUnless(PDF_21.exists(), "Example PDF 21 is not available")
class Parser21SmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.parser = Fim2010Parser()
        cls.works = cls.parser.parse_file(PDF_21)

    def test_expected_work_count(self) -> None:
        self.assertEqual(len(self.works), 21)

    def test_first_work_has_expected_cas_and_causes(self) -> None:
        first = self.works[0]
        self.assertEqual(first.document_code, "21-21-00-801-801")
        self.assertEqual(first.cas_messages, ["AIR RECIRC FAULT (CAUTION)"])
        self.assertIn("Блок управления КСКВ 1 (1-H210)", first.causes)
        self.assertIn("Электропроводка", first.causes)


@unittest.skipUnless(PDF_26.exists(), "Example PDF 26 is not available")
class Parser26SmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.parser = Fim2010Parser()
        cls.works = cls.parser.parse_file(PDF_26)

    def test_expected_work_count(self) -> None:
        self.assertEqual(len(self.works), 9)

    def test_dual_fire_message_is_joined(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-24-00-810-801")
        self.assertEqual(
            work.cas_messages,
            [
                "FIRE CARGO XTING (1) FAULT (CAUTION)",
                "FIRE CARGO XTING (2) FAULT (CAUTION)",
            ],
        )


if __name__ == "__main__":
    unittest.main()
