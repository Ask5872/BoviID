"""Regression tests for identity safety, date parsing and non-destructive import."""
import json
from contextlib import closing
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from import_data import import_workbook, parse_date, normalize_inj


REGISTRY = ["Инв. №", "ИНЖ", "Кличка", "Пол", "Порода", "Дата рождения",
            "Мать", "Отец", "Происхождение", "Номер страны происхождения",
            "Дата поступления", "Группа", "Статус", "Примечание"]


def animal(inv, inj, birth, name="Марта", arrival=None, status="в стаде"):
    return [inv, inj, name, "тёлка", "Голштинская", birth, None, None,
            "собственное воспроизводство", None, arrival, "Дойное 1", status, None]


def write_book(path, animals, sheets=None):
    book = openpyxl.Workbook()
    registry = book.active
    registry.title = "Реестр"
    registry.append(REGISTRY)
    for row in animals:
        registry.append(row)
    for name, rows in (sheets or {}).items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    book.save(path)


class DateTests(unittest.TestCase):
    def test_known_formats(self):
        for raw in ["31.10.2026", "31.10.26", "31/10/2026", "2026-10-31"]:
            self.assertEqual(parse_date(raw), "2026-10-31")
        self.assertIsNone(parse_date(None))

    def test_invalid_dates_do_not_get_guessed(self):
        for raw in ["31.02.2026", "tomorrow", "2026-13-10"]:
            with self.assertRaises(ValueError):
                parse_date(raw)

    def test_incomplete_inj_is_not_overwritten(self):
        self.assertEqual(normalize_inj(" T123456789 "), ("T123456789", "incomplete_inj_prefix"))
        self.assertEqual(normalize_inj("kz t1 23456789")[0], "KZT123456789")


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source, self.database = self.root / "source.xlsx", self.root / "db.sqlite"

    def tearDown(self):
        self.temp.cleanup()

    def query(self, sql):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(sql).fetchall()

    def test_ambiguous_collar_goes_to_quarantine(self):
        write_book(self.source, [animal(1001, "KZT123456789", "2020-01-01"),
                                 animal(1001, "KZT987654321", "2021-01-01")],
                   {"Осеменения": [["Дата", "Инв. №"], ["01.05.2026", 1001]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(report["quarantine"], 1)
        self.assertEqual(report["events"], 0)
        self.assertTrue(report["all_rows_reconciled"])

    def test_exit_intervals_disambiguate_reused_collar(self):
        write_book(self.source, [animal(1001, "KZT123456789", "2020-01-01"),
                                 animal(1001, "KZT987654321", "2025-01-01")],
                   {"Выбытие": [["Дата", "Инв. №", "ИНЖ"], ["01.06.2024", 1001, "KZT123456789"]],
                    "Осеменения": [["Дата", "Инв. №"], ["01.05.2023", 1001], ["01.05.2026", 1001]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(report["quarantine"], 0)
        matches = self.query("SELECT a.inj,e.event_date FROM events e JOIN animals a ON a.id=e.animal_id WHERE e.kind='insemination' ORDER BY e.event_date")
        self.assertEqual(matches, [("KZT123456789", "2023-05-01"), ("KZT987654321", "2026-05-01")])

    def test_prearrival_event_is_not_assigned(self):
        write_book(self.source, [animal(1001, "KZT123456789", "2020-01-01", arrival="01.03.2025")],
                   {"Осеменения": [["Дата", "Инв. №"], ["01.05.2024", 1001]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(report["quarantine"], 1)

    def test_unique_inferred_alias_is_flagged_and_raw_inj_preserved(self):
        write_book(self.source, [animal(1001, "T123456789", "2020-01-01")],
                   {"Ветмероприятия": [["Дата", "ИНЖ"], ["01.05.2026", "KZT123456789"]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(report["events"], 1)
        self.assertEqual(self.query("SELECT inj FROM animals"), [("T123456789",)])
        self.assertEqual(report["quality_by_code"]["inferred_identifier_match"], 1)

    def test_conflicting_identifier_pair_is_not_linked(self):
        write_book(self.source, [animal(1001, "KZT123456789", "2020-01-01"), animal(1002, "KZT987654321", "2021-01-01")],
                   {"Выбытие": [["Дата", "Инв. №", "ИНЖ"], ["01.05.2026", 1001, "KZT987654321"]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(report["quarantine"], 1)
        self.assertEqual(report["events"], 0)

    def test_missing_registry_creates_incomplete_passport(self):
        write_book(self.source, [animal(1001, "KZT123456789", "2020-01-01")],
                   {"Перемещения": [["Дата", "Инв. №", "Куда"], ["01.05.2026", 9999, "Карантин"]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(report["incomplete_passports"], 1)
        self.assertEqual(report["events"], 1)

    def test_same_hash_preserves_user_events_and_changed_import_refuses(self):
        write_book(self.source, [animal(1001, "KZT123456789", "2020-01-01")])
        import_workbook(self.source, self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO events(animal_id,kind,event_date,data_json,created_by) VALUES(1,'movement','2026-11-01','{}','Пользователь')")
            connection.commit()
        report = import_workbook(self.source, self.database)
        self.assertTrue(report["already_imported"])
        self.assertEqual(self.query("SELECT COUNT(*) FROM events"), [(1,)])
        write_book(self.source, [animal(1002, "KZT987654321", "2021-01-01")])
        with self.assertRaisesRegex(ValueError, "другой импорт"):
            import_workbook(self.source, self.database)
        self.assertEqual(self.query("SELECT inventory FROM animals"), [("1001",)])

    def test_invalid_event_date_quarantines_and_reconciles(self):
        write_book(self.source, [animal(1001, "KZT123456789", "2020-01-01")],
                   {"Осеменения": [["Дата", "Инв. №"], ["31.02.2026", 1001]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(report["quarantine"], 1)
        self.assertTrue(report["all_rows_reconciled"])

    def test_missing_registry_headers_are_rejected(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = "Реестр"
        workbook.active.append(["Другой заголовок"])
        workbook.save(self.source)
        with self.assertRaisesRegex(ValueError, "обязательные столбцы"):
            import_workbook(self.source, self.database)

    def test_foreign_identifier_and_exact_parent_links_are_preserved(self):
        mother = animal(9001, "DEMO-MOTHER", "2020-01-01")
        mother[9] = "DEMO-FOREIGN-001"
        child = animal(9002, "DEMO-CHILD", "2025-01-01")
        child[6], child[7] = 9001, "DEMO-BULL"
        write_book(self.source, [mother, child], {"Быки": [["Код", "Кличка", "Порода", "Поставщик", "Страна"], ["DEMO-BULL", "Демо бык", "Голштинская", "Демо", "Демо"]]})
        report = import_workbook(self.source, self.database)
        self.assertEqual(self.query("SELECT foreign_identifier FROM animals WHERE id=1"), [("DEMO-FOREIGN-001",)])
        self.assertEqual(self.query("SELECT mother_animal_id,father_bull_code FROM animals WHERE id=2"), [(1, "DEMO-BULL")])
        self.assertEqual(report["parent_links"], {"mothers": 1, "fathers": 1})

    def test_ambiguous_parent_is_flagged_without_guessing(self):
        child = animal(9002, "DEMO-CHILD", "2025-01-01")
        child[6] = 9001
        write_book(self.source, [animal(9001, "DEMO-M1", "2020-01-01"), animal(9001, "DEMO-M2", "2021-01-01"), child])
        report = import_workbook(self.source, self.database)
        self.assertEqual(self.query("SELECT mother_animal_id FROM animals WHERE id=3"), [(None,)])
        self.assertEqual(report["quality_by_code"]["ambiguous_mother"], 1)


if __name__ == "__main__":
    unittest.main()
