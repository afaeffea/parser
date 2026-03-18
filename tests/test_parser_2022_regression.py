from __future__ import annotations

import unittest
from pathlib import Path

import pdfplumber

from fim_parser import Fim2010Parser
from fim_parser.csv_export import expand_exman_causes
from fim_parser.parser import build_logical_lines, build_transitions, clean_page_lines, parse_nested_steps


PDF_2022 = Path(r"c:\Users\user1\Downloads\FIM_2022_026_000_RU_02_07 (1).pdf")


class Parser2022UnitTest(unittest.TestCase):
    def test_dash_bullets_remain_siblings_before_numbered_conditions(self) -> None:
        nodes = parse_nested_steps(
            [
                "Б. Произведите проверку электропроводки между:",
                "- блоком противопожарной защиты (20‑W260) и оборудованием, подключенным через разъем J81 блока противопожарной защиты,",
                "- блоком противопожарной защиты (20‑W260) и оборудованием, подключенным через разъем J82 блока противопожарной защиты.",
                "(1) Если обнаружена неисправность в электропроводке:",
                "- Произведите ремонт электропроводки.",
                "(2) Если не обнаружена неисправность в электропроводке:",
                "- Произведите замену блока противопожарной защиты (20‑W260).",
            ]
        )

        self.assertEqual(len(nodes), 1)
        root = nodes[0]
        self.assertEqual(root.text, "Произведите проверку электропроводки между")
        self.assertEqual([child.kind for child in root.children], ["action", "action", "condition", "condition"])
        self.assertEqual(root.children[0].level, root.children[1].level)
        self.assertEqual(root.children[0].children, [])
        self.assertEqual(root.children[1].children, [])

    def test_table_rows_do_not_leak_into_step_text(self) -> None:
        logical_lines = build_logical_lines(
            [
                "А. Убедитесь, что следующие АЗС включены (см. работу 24-00-00-860-801):",
                "Обозначение АЗС",
                "РУ",
                "на РУ на электросхеме",
                "DB 28V N1 FC‑310 F1‑52",
                "DB 28V N2 FC‑310 F2‑58",
            ]
        )

        self.assertEqual(
            logical_lines,
            ["А. Убедитесь, что следующие АЗС включены (см. работу 24-00-00-860-801):"],
        )


@unittest.skipUnless(PDF_2022.exists(), "2022 FIM example PDF is not available")
class Parser2022RegressionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.parser = Fim2010Parser()
        cls.works = cls.parser.parse_file(PDF_2022)

    def test_blank_service_page_is_removed(self) -> None:
        with pdfplumber.open(PDF_2022) as pdf:
            self.assertEqual(clean_page_lines(pdf.pages[35].extract_text() or ""), [])

    def test_symptom_table_without_alarm_text_is_normalized(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-10-00-810-801")
        self.assertEqual(work.cas_messages, ["FPS1, FPS2 100 LOST_PWR_A"])

    def test_symptom_table_with_alarm_text_is_normalized(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-10-00-810-804")
        self.assertEqual(
            work.cas_messages,
            ["FIRE DET AND IND FAULT (CAUTION) FPS1, FPS2 400 ARINC429_FAIL_CH1"],
        )

    def test_footer_does_not_leak_into_preparatory_steps(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-10-00-810-805")
        self.assertEqual(
            work.preparatory_steps[2],
            "Убедитесь, что следующие АЗС включены (см. работу 24-00-00-860-801)",
        )

    def test_multiline_system_name_is_preserved(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-11-00-810-801")
        self.assertEqual(
            work.system_name,
            "СИСТЕМА СИГНАЛИЗАЦИИ ПОЖАРА И ПЕРЕГРЕВА В ГОНДОЛАХ ДВИГАТЕЛЕЙ — ОБЩЕЕ ОБСЛУЖИВАНИЕ",
        )

    def test_second_search_root_keeps_dash_lines_as_siblings(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-10-00-810-803")
        root = work.search_steps[1]
        self.assertEqual(root.text, "Произведите проверку электропроводки между")
        self.assertEqual([child.kind for child in root.children], ["action", "action", "condition", "condition"])
        self.assertTrue(root.children[0].text.startswith("блоком противопожарной защиты"))
        self.assertTrue(root.children[1].text.startswith("блоком противопожарной защиты"))

    def test_resolution_reference_is_expanded_to_real_step(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-11-00-810-801")
        self.assertEqual(
            work.resolution_confirmation_steps,
            [
                "Выполните контроль работоспособности системы сигнализации пожара и перегрева в гондолах двигателей (см. работу 26-11-00-710-801) (см. работу 26-12-00-710-801)"
            ],
        )

    def test_measurement_branch_does_not_fall_through_to_next_resistance_value(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-11-00-810-801")
        transitions = [t for t in build_transitions(work) if t.step_type == "Поиск и устранение неисправности"]
        bad_transition = next(
            (
                t
                for t in transitions
                if "44‑W260" in t.current_step
                and t.result == "Неисправность не устранена"
                and t.next_step == "Выполните проверку электропроводки"
            ),
            None,
        )
        self.assertIsNone(bad_transition)

    def test_truncated_26_14_voltage_step_is_repaired(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-14-00-810-801")
        self.assertEqual(
            work.search_steps[2].text,
            "Проверьте наличие напряжения питания на разъеме блока противопожарной защиты (20‑W260) (см. АЭ 26-00-00)",
        )

    def test_private_use_ocr_glyphs_are_removed_from_search_steps(self) -> None:
        for work in self.works:
            stack = list(work.search_steps)
            while stack:
                node = stack.pop()
                self.assertNotIn("\uf02d", node.text, f"{work.document_code}: {node.text}")
                stack.extend(node.children)

    def test_demount_setup_step_flows_linearly_to_next_check(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-14-00-810-801")
        transitions = [t for t in build_transitions(work) if t.step_type == "Поиск и устранение неисправности"]
        matching = [
            t
            for t in transitions
            if t.current_step == "Демонтируйте блок противопожарной защиты (20‑W260) (см. работу 26-10-01-900-801)"
        ]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0].result, "Выполнено")
        self.assertEqual(
            matching[0].next_step,
            "Проверьте наличие напряжения питания на разъеме блока противопожарной защиты (20‑W260) (см. АЭ 26-00-00)",
        )

    def test_26_24_squib_rows_keep_short_fault_codes(self) -> None:
        first = next(item for item in self.works if item.document_code == "26-24-00-810-807")
        second = next(item for item in self.works if item.document_code == "26-24-00-810-808")
        self.assertEqual(first.cas_messages, ["FIRE CRGO XTING FAULT (CAUTION) FPS1, FPS2 21100 CARGO_BTL1_SQ"])
        self.assertEqual(second.cas_messages, ["FIRE CRGO XTING FAULT (CAUTION) FPS1, FPS2 21200 CARGO_BTL2_SQ"])

    def test_local_only_symptom_row_keeps_description_without_table_headers(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-11-00-810-809")
        self.assertEqual(
            work.cas_messages,
            [
                "Cиcтeмa cигнaлизaции пoжapa и пepeгpeвa в гoндoлax двигaтeлeй ‑ Oтcyтcтвиe cигнaлизaции пoжapa и пepeгpeвa лeвoгo двигaтeля пpи нaжaтии кнoпки \"TEST\" нa пyльтe пpoтивoпoжapнoй зaщиты лeвoгo двигaтeля"
            ],
        )

    def test_symptom_table_headers_do_not_leak_into_any_cas_message(self) -> None:
        for work in self.works:
            for cas in work.cas_messages:
                self.assertNotIn("Сигнализация СЭИ", cas, work.document_code)
                self.assertNotIn("Локальная сигнализация", cas, work.document_code)
                self.assertNotIn("Наблюдаемая неисправность", cas, work.document_code)


    def test_wiring_check_transition_keeps_specific_j81_and_j82_context(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-10-00-810-803")
        transitions = [t for t in build_transitions(work) if "J81" in t.current_step or "J82" in t.current_step]
        self.assertTrue(transitions)
        self.assertTrue(any("J81" in t.current_step and "J82" in t.current_step for t in transitions))

    def test_exman_wiring_cause_is_expanded_to_specific_j81_and_j82_routes(self) -> None:
        work = next(item for item in self.works if item.document_code == "26-10-00-810-803")
        causes = expand_exman_causes(work)
        self.assertNotIn("Электропроводка", causes)
        self.assertTrue(any("J81" in cause for cause in causes))
        self.assertTrue(any("J82" in cause for cause in causes))


if __name__ == "__main__":
    unittest.main()
