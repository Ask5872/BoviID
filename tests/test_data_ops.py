"""Confirmed source corrections must preserve independent edits and history."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import data_ops
from data_ops import (DataOperationError, apply_import, preview_import,
                      remap_import_plan, resolve_quarantine)
from import_data import import_workbook


REGISTRY = ["Инв. №", "ИНЖ", "Кличка", "Пол", "Порода", "Дата рождения", "Мать", "Отец", "Происхождение", "Номер страны происхождения", "Дата поступления", "Группа", "Статус", "Примечание"]
MILK = ["Animal ID", "Test date", "Milk (kg)", "Fat (%)", "Protein (%)", "SCC (x1000/ml)", "DIM"]


def cow(inv=9001, inj="DEMO-A", born="2020-01-01"):
    return [inv, inj, "Демо", "тёлка", "Голштинская", born, None, None, "Демо", "DEMO-FOREIGN", None, "Дойное", "в стаде", None]


def book(path, animals=None, milk=None):
    workbook = openpyxl.Workbook()
    registry = workbook.active; registry.title = "Реестр"
    registry.append(REGISTRY)
    for record in animals if animals is not None else [cow(), cow(9002, "DEMO-B")]:
        registry.append(record)
    sheet = workbook.create_sheet("Контрольные дойки")
    sheet.append(MILK)
    for record in milk if milk is not None else [[9001, "2026-01-15", 20, 3.7, 3.2, 100, 10], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11]]:
        sheet.append(record)
    workbook.save(path)


class DataOpsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source, self.changed, self.path = self.root / "initial.xlsx", self.root / "changed.xlsx", self.root / "app.db"
        book(self.source)
        import_workbook(self.source, self.path)
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA foreign_keys=ON")

    def tearDown(self):
        self.db.close()
        self.temporary.cleanup()

    def preview(self, path=None):
        return preview_import(self.db, path or self.changed, "reviewer")

    def apply(self, plan):
        return apply_import(self.db, plan["plan_id"], plan["expected_revision"], "reviewer", "Подтверждено сверкой журнала")

    def scalar(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()[0]

    def test_changed_and_new_rows_preserve_manual_events_and_original(self):
        self.db.execute("INSERT INTO events(animal_id,kind,event_date,data_json,source_sheet,created_by) VALUES(1,'movement','2026-02-01',?, 'Ручной ввод','operator')", (json.dumps({"Куда": "Ручная группа"}),))
        self.db.commit()
        book(self.changed, milk=[[9001, "2026-01-15", 23, 3.7, 3.2, 100, 10], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11], [9001, "2026-02-15", 24, 3.7, 3.2, 100, 41]])
        plan = self.preview()
        self.assertTrue(plan["can_apply"], plan["conflicts"])
        self.assertEqual(plan["counts"], {"update": 1, "add": 1})
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events"), 3)
        result = self.apply(plan)
        self.assertTrue(result["applied"])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events"), 4)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events WHERE source_sheet='Ручной ввод'"), 1)
        self.assertEqual(self.scalar("SELECT json_extract(data_json,'$.\"Milk (kg)\"') FROM events WHERE id=1"), 23)
        self.assertEqual(self.scalar("SELECT json_extract(raw_json,'$.\"Milk (kg)\"') FROM source_records WHERE source_sheet='Контрольные дойки' AND source_row=2"), 20)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM event_versions WHERE event_id=1"), 1)
        self.assertTrue(self.apply(plan)["already_applied"])
        again = self.preview()
        self.assertEqual(again["counts"], {})

    def test_reordered_rows_keep_entity_ids_without_merging(self):
        book(self.changed, milk=[[9002, "2026-01-15", 25, 3.8, 3.3, 90, 11], [9001, "2026-01-15", 20, 3.7, 3.2, 100, 10]])
        plan = self.preview()
        self.assertTrue(plan["can_apply"])
        self.assertEqual(plan["counts"], {"relocate": 2})
        self.apply(plan)
        self.assertEqual(self.db.execute("SELECT id,animal_id,source_row FROM events ORDER BY id").fetchall(), [(1, 1, 3), (2, 2, 2)])

    def test_changed_key_requires_explicit_mapping_and_new_confirmation(self):
        book(self.changed, milk=[[9001, "2026-01-16", 20, 3.7, 3.2, 100, 11], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11]])
        plan = self.preview()
        self.assertFalse(plan["can_apply"])
        missing = next(c for c in plan["conflicts"] if c["code"] == "missing_source_row")
        with self.assertRaises(DataOperationError):
            self.apply(plan)
        mapped = remap_import_plan(self.db, plan["plan_id"], "reviewer", "Подтверждена поправка даты", {"Контрольные дойки!2": missing["source_record_id"]})
        self.assertTrue(mapped["can_apply"], mapped["conflicts"])
        self.assertEqual(self.scalar("SELECT event_date FROM events WHERE id=1"), "2026-01-15")
        self.apply(mapped)
        self.assertEqual(self.scalar("SELECT event_date FROM events WHERE id=1"), "2026-01-16")

    def test_missing_row_can_only_be_kept_explicitly_never_deleted(self):
        book(self.changed, milk=[[9001, "2026-01-15", 20, 3.7, 3.2, 100, 10]])
        plan = self.preview()
        missing = next(c for c in plan["conflicts"] if c["code"] == "missing_source_row")
        mapped = remap_import_plan(self.db, plan["plan_id"], "reviewer", "Сохранить прежнюю историю", keep_missing=[missing["source_record_id"]])
        self.assertTrue(mapped["can_apply"])
        self.apply(mapped)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events"), 2)
        self.assertEqual(self.preview()["counts"], {})

    def test_stale_plan_rejects_even_write_without_revision_bump(self):
        book(self.changed, milk=[[9001, "2026-01-15", 21, 3.7, 3.2, 100, 10], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11]])
        plan = self.preview()
        with self.assertRaises(DataOperationError):
            apply_import(self.db, plan["plan_id"], False, "reviewer", "Проверено специалистом")
        self.db.execute("UPDATE animals SET note='Изменено другим пользователем' WHERE id=1")
        with self.assertRaisesRegex(DataOperationError, "устарел"):
            self.apply(plan)
        self.assertEqual(self.scalar("SELECT json_extract(data_json,'$.\"Milk (kg)\"') FROM events WHERE id=1"), 20)

    def test_manual_correction_of_imported_event_is_not_overwritten(self):
        self.preview(self.source)
        self.db.execute("UPDATE events SET data_json=json_set(data_json,'$.\"Milk (kg)\"',29),revision=revision+1 WHERE id=1")
        book(self.changed, milk=[[9001, "2026-01-15", 21, 3.7, 3.2, 100, 10], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11]])
        plan = self.preview()
        self.assertFalse(plan["can_apply"])
        self.assertIn("manual_change", {c["code"] for c in plan["conflicts"]})

    def test_failure_after_changes_rolls_back_entire_batch(self):
        book(self.changed, milk=[[9001, "2026-01-15", 22, 3.7, 3.2, 100, 10], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11]])
        plan = self.preview()
        version_count = self.scalar("SELECT COUNT(*) FROM source_versions")
        original = data_ops.apply_actions
        def fail_after(*args, **kwargs):
            original(*args, **kwargs)
            raise DataOperationError(409, "Проверочная ошибка после записи")
        with patch.object(data_ops, "apply_actions", fail_after):
            with self.assertRaisesRegex(DataOperationError, "Проверочная"):
                self.apply(plan)
        self.assertEqual(self.scalar("SELECT json_extract(data_json,'$.\"Milk (kg)\"') FROM events WHERE id=1"), 20)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM source_versions"), version_count)
        self.assertEqual(self.scalar("SELECT status FROM import_plans WHERE id=?", (plan["plan_id"],)), "pending")

    def test_parent_conflict_blocks_plan_without_changing_passport(self):
        animals = [cow(), cow(9002, "DEMO-B")]
        animals[1][6] = 9999
        book(self.changed, animals=animals)
        plan = self.preview()
        self.assertFalse(plan["can_apply"])
        self.assertIn("Материнская", str(plan["conflicts"]))
        self.assertIsNone(self.scalar("SELECT mother FROM animals WHERE id=2"))

    def test_historical_measurement_does_not_reactivate_exited_animal(self):
        self.db.execute("UPDATE animals SET status='выбыл' WHERE id=1")
        self.db.commit()
        book(self.changed, milk=[[9001, "2026-01-15", 20, 3.7, 3.2, 100, 10], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11], [9001, "2026-02-15", 24, 3.7, 3.2, 100, 41]])
        plan = self.preview()
        self.assertTrue(plan["can_apply"], plan["conflicts"])
        self.apply(plan)
        self.assertEqual(self.scalar("SELECT status FROM animals WHERE id=1"), "выбыл")

    def test_wal_mode_preview_apply_and_reopen(self):
        self.assertEqual(self.scalar("PRAGMA journal_mode=WAL").lower(), "wal")
        book(self.changed, milk=[[9001, "2026-01-15", 26, 3.7, 3.2, 100, 10], [9002, "2026-01-15", 25, 3.8, 3.3, 90, 11]])
        plan = self.preview()
        self.assertTrue(plan["can_apply"], plan["conflicts"])
        self.apply(plan)
        self.db.commit()
        with closing(sqlite3.connect(self.path)) as check:
            self.assertEqual(check.execute("SELECT json_extract(data_json,'$.\"Milk (kg)\"') FROM events WHERE id=1").fetchone()[0], 26)

    def test_python310_clone_fallback_keeps_uncommitted_snapshot(self):
        class LegacyConnection:
            def __getattr__(proxy, name):
                if name == "serialize":
                    raise AttributeError(name)
                return getattr(self.db, name)
        self.db.execute("UPDATE animals SET note='Незавершённая правка' WHERE id=1")
        self.assertTrue(self.db.in_transaction)
        with closing(data_ops._clone(LegacyConnection())) as stage:
            self.assertEqual(stage.execute("SELECT note FROM animals WHERE id=1").fetchone()[0], "Незавершённая правка")
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertIsNone(self.scalar("SELECT note FROM animals WHERE id=1"))

    def make_quarantine(self):
        other = self.root / "ambiguous.db"
        book(self.changed, animals=[cow(), cow(9001, "DEMO-B")], milk=[[9001, "2026-01-15", 20, 3.7, 3.2, 100, 10]])
        import_workbook(self.changed, other)
        self.db.close()
        self.db = sqlite3.connect(other)
        self.db.execute("PRAGMA foreign_keys=ON")

    def test_quarantine_resolution_is_audited_idempotent_and_preserves_raw(self):
        self.make_quarantine()
        original = self.scalar("SELECT raw_json FROM quarantine WHERE id=1")
        result = resolve_quarantine(self.db, 1, 1, "zootech", "Сверено по исходному журналу", expected_revision=1)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events"), 1)
        self.assertEqual(self.scalar("SELECT raw_json FROM quarantine WHERE id=1"), original)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM audit WHERE action='Разрешение карантина'"), 1)
        repeat = resolve_quarantine(self.db, 1, 1, "zootech", "Сверено по исходному журналу", expected_revision=1)
        self.assertTrue(repeat["already_resolved"])
        self.assertEqual(repeat["event_id"], result["event_id"])
        with self.assertRaises(DataOperationError):
            resolve_quarantine(self.db, 1, 2, "zootech", "Другой вариант сопоставления")

    def test_quarantine_rejects_stale_revision_and_invalid_date(self):
        self.make_quarantine()
        with self.assertRaises(DataOperationError):
            resolve_quarantine(self.db, 1, 1, "zootech", "Проверено специалистом", expected_revision=2)
        with self.assertRaises(DataOperationError):
            resolve_quarantine(self.db, 1, 1, "zootech", "Проверено специалистом", event_date="2010-01-01", expected_revision=1)
        self.assertEqual(self.scalar("SELECT status FROM quarantine WHERE id=1"), "open")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events"), 0)

    def test_mutation_ids_reject_malformed_types_before_database_changes(self):
        self.make_quarantine()
        for value in (None, "1", "abc", True, 0, -1, 1.0, {}, [], 2 ** 64):
            with self.subTest(animal_id=value), self.assertRaises(DataOperationError) as caught:
                resolve_quarantine(self.db, 1, value, "zootech", "Проверено специалистом")
            self.assertEqual(caught.exception.status, 400)
        for value in (None, True, {}, [], "", "x" * 129):
            for operation in (lambda: apply_import(self.db, value, 1, "manager", "Проверено специалистом"),
                              lambda: remap_import_plan(self.db, value, "manager", "Проверено специалистом")):
                with self.subTest(plan_id=value), self.assertRaises(DataOperationError) as caught:
                    operation()
                self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.scalar("SELECT status FROM quarantine WHERE id=1"), "open")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events"), 0)

    def test_repeated_quarantine_resolution_validates_payload_before_idempotent_path(self):
        self.make_quarantine()
        resolve_quarantine(self.db, 1, 1, "zootech", "Проверено специалистом")
        for kwargs in ({"data": [1]}, {"data": {"_normalized": {}}}, {"event_date": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(DataOperationError) as caught:
                resolve_quarantine(self.db, 1, 1, "zootech", "Проверено специалистом", **kwargs)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM events"), 1)


if __name__ == "__main__":
    unittest.main()
