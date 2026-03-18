from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fim_parser.csv_export import EXMAN_HEADER, OP_HEADER, expand_exman_causes, split_fim22_symptom, write_exman_csv, write_op_csv
from fim_parser.models import StepNode, Transition, WorkItem


class StructuredSymptomTest(unittest.TestCase):
    def test_source_first_symptom_is_split_into_bsto_fields(self) -> None:
        symptom = split_fim22_symptom("FPS1, FPS2 100 LOST_PWR_A")
        self.assertEqual(symptom.alarm, "")
        self.assertEqual(symptom.source, "FPS1, FPS2")
        self.assertEqual(symptom.index, "100")
        self.assertEqual(symptom.short, "LOST_PWR_A")

    def test_alarm_first_symptom_keeps_alarm_and_bsto_fields(self) -> None:
        symptom = split_fim22_symptom("FIRE CRGO XTING FAULT (CAUTION) FPS1, FPS2 21100 CARGO_BTL1_SQ")
        self.assertEqual(symptom.alarm, "FIRE CRGO XTING FAULT (CAUTION)")
        self.assertEqual(symptom.source, "FPS1, FPS2")
        self.assertEqual(symptom.index, "21100")
        self.assertEqual(symptom.short, "CARGO_BTL1_SQ")

    def test_local_only_symptom_falls_back_to_short_description(self) -> None:
        symptom = split_fim22_symptom("Система пожаротушения - отсутствует локальная сигнализация")
        self.assertEqual(symptom.alarm, "")
        self.assertEqual(symptom.source, "")
        self.assertEqual(symptom.index, "")
        self.assertEqual(symptom.short, "Система пожаротушения - отсутствует локальная сигнализация")

    def test_combined_symptom_preserves_multiple_signatures(self) -> None:
        symptom = split_fim22_symptom(
            "* ENG FIRE BTL 1 DISCH (Memo) FPS1, FPS2 13000 ENG_BTL1_DISCH и/или и "
            "** FIRE ENG XTING FAULT (CAUTION) FPS1, FPS2 23050 ENG_BTL1_LSQ"
        )
        self.assertEqual(symptom.alarm, "* ENG FIRE BTL 1 DISCH (Memo) | ** FIRE ENG XTING FAULT (CAUTION)")
        self.assertEqual(symptom.source, "FPS1, FPS2 | FPS1, FPS2")
        self.assertEqual(symptom.index, "13000 | 23050")
        self.assertEqual(symptom.short, "ENG_BTL1_DISCH | ENG_BTL1_LSQ")


class CsvExportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.output_dir = Path(self.temp_dir.name)

    def test_write_exman_csv_uses_fim22_headers_and_split_columns(self) -> None:
        work = WorkItem(
            document_code="26-24-00-810-807",
            title="Неисправность пиропатрона",
            system_name="СИСТЕМА ПОЖАРОТУШЕНИЯ БАГАЖНО-ГРУЗОВЫХ ОТСЕКОВ",
            cas_messages=["FIRE CRGO XTING FAULT (CAUTION) FPS1, FPS2 21100 CARGO_BTL1_SQ"],
            causes=["Электропроводка"],
        )

        path = self.output_dir / "exman.csv"
        rows = write_exman_csv([work], path)

        self.assertEqual(rows, 1)
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=";")
            header = next(reader)
            row = next(reader)

        self.assertEqual(header, EXMAN_HEADER)
        self.assertEqual(
            row,
            [
                "FIRE_CRGO_XTING_FAULT_(CAUTION)",
                "FPS1,_FPS2",
                "21100",
                "CARGO_BTL1_SQ",
                "",
                "",
                "",
                "СИСТЕМА_ПОЖАРОТУШЕНИЯ_БАГАЖНО-ГРУЗОВЫХ_ОТСЕКОВ",
                "Электропроводка",
                "26-24-00-810-807",
            ],
        )

    def test_expand_exman_causes_replaces_generic_wiring_with_specific_routes(self) -> None:
        work = WorkItem(
            document_code="26-10-00-810-803",
            title="Отказ канала",
            system_name="СРЕДСТВА ПОЖАРНОЙ СИГНАЛИЗАЦИИ",
            causes=["Блок противопожарной защиты (20‑W260)", "Электропроводка"],
            search_steps=[
                StepNode(
                    kind="action",
                    text="Произведите проверку электропроводки между",
                    level=0,
                    children=[
                        StepNode(
                            kind="action",
                            text="блоком противопожарной защиты (20‑W260) и оборудованием, подключенным через разъем J81 блока противопожарной защиты,",
                            level=1,
                        ),
                        StepNode(
                            kind="action",
                            text="блоком противопожарной защиты (20‑W260) и оборудованием, подключенным через разъем J82 блока противопожарной защиты",
                            level=1,
                        ),
                    ],
                )
            ],
        )

        self.assertEqual(
            expand_exman_causes(work),
            [
                "Блок противопожарной защиты (20‑W260)",
                "Электропроводка между блоком противопожарной защиты (20‑W260) и оборудованием, подключенным через разъем J81 блока противопожарной защиты",
                "Электропроводка между блоком противопожарной защиты (20‑W260) и оборудованием, подключенным через разъем J82 блока противопожарной защиты",
            ],
        )

    def test_write_op_csv_uses_fim22_headers_without_step_type_column(self) -> None:
        work = WorkItem(
            document_code="26-10-00-810-801",
            title="Потеря питания",
            system_name="СРЕДСТВА ПОЖАРНОЙ СИГНАЛИЗАЦИИ — ОБЩЕЕ ОБСЛУЖИВАНИЕ",
            cas_messages=["FPS1, FPS2 100 LOST_PWR_A"],
        )

        path = self.output_dir / "op.csv"
        with patch(
            "fim_parser.csv_export.build_transitions",
            return_value=[Transition("Начальная", "Выполнено", "Следующий шаг", "Подготовительные работы")],
        ):
            rows = write_op_csv([work], path)

        self.assertEqual(rows, 1)
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=";")
            header = next(reader)
            row = next(reader)

        self.assertEqual(header, OP_HEADER)
        self.assertEqual(
            row,
            [
                "",
                "FPS1, FPS2",
                "100",
                "LOST_PWR_A",
                "СРЕДСТВА ПОЖАРНОЙ СИГНАЛИЗАЦИИ — ОБЩЕЕ ОБСЛУЖИВАНИЕ",
                "26-10-00-810-801",
                "Начальная",
                "Выполнено",
                "Следующий шаг",
            ],
        )


if __name__ == "__main__":
    unittest.main()
