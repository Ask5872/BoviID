"""Public seed tests: wholly artificial, reproducible, safely replaceable."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from generate_demo import AS_OF, SOURCE_NAME, WORKBOOK_MARKER, generate_demo
from import_data import preview_workbook


class DemoDataTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.db = self.root / "demo.db"
        self.xlsx = self.root / "demo.xlsx"

    def tearDown(self):
        self.temporary.cleanup()

    def query(self, sql):
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute(sql).fetchall()

    def test_seed_covers_demo_scenarios_and_is_traceable(self):
        report = generate_demo(self.db, self.xlsx)
        self.assertEqual(report["registry_animals"], 48)
        self.assertEqual(report["incomplete_passports"], 2)
        self.assertEqual(report["animals"], 50)
        self.assertEqual(report["quarantine"], 3)
        self.assertTrue(report["all_rows_reconciled"])
        self.assertEqual(set(report["events_by_kind"]), {"insemination", "calving", "milk", "treatment", "vaccination", "movement", "exit"})
        self.assertEqual(report["source_file"], SOURCE_NAME)
        self.assertEqual(report["source_sha256"], "synthetic")
        self.assertEqual(report["as_of"], AS_OF)
        self.assertEqual(self.query("PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(self.query("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.query("SELECT COUNT(DISTINCT substr(event_date,1,7)) FROM events WHERE kind='milk'"), [(12,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM animals WHERE inj IS NOT NULL AND inj NOT LIKE 'DEMO-%'"), [(0,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM animals WHERE CAST(inventory AS INTEGER)<9001"), [(0,)])
        self.assertGreater(self.query("SELECT COUNT(*) FROM animals WHERE mother IS NOT NULL")[0][0], 0)
        treatments = self.query("SELECT event_date,data_json FROM events WHERE kind='treatment'")
        self.assertTrue(any(day == AS_OF and json.loads(payload)["Ожидание по молоку, дн."] > 0 for day, payload in treatments))

    def test_export_is_a_complete_artificial_import_sample(self):
        generate_demo(self.db, self.xlsx)
        workbook = openpyxl.load_workbook(self.xlsx, read_only=True)
        try:
            self.assertEqual(workbook.properties.keywords, WORKBOOK_MARKER)
            self.assertEqual(len(workbook.sheetnames), 10)  # nine data sheets + description
        finally:
            workbook.close()
        preview = preview_workbook(self.xlsx)
        self.assertEqual(preview["animals"], 50)
        self.assertEqual(preview["quarantine"], 3)
        self.assertTrue(preview["all_rows_reconciled"])

    def test_sample_bytes_and_records_are_reproducible(self):
        first = generate_demo(self.db, self.xlsx)
        other_db, other_xlsx = self.root / "other.db", self.root / "other.xlsx"
        second = generate_demo(other_db, other_xlsx)
        self.assertEqual(hashlib.sha256(self.xlsx.read_bytes()).hexdigest(), hashlib.sha256(other_xlsx.read_bytes()).hexdigest())
        self.assertEqual(first["workbook_sha256"], second["workbook_sha256"])
        with closing(sqlite3.connect(other_db)) as connection:
            records = connection.execute("SELECT * FROM animals ORDER BY id").fetchall()
        self.assertEqual(self.query("SELECT * FROM animals ORDER BY id"), records)

    def test_rerun_preserves_user_changes_until_explicit_force(self):
        generate_demo(self.db)
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("UPDATE animals SET note='Тестовая пользовательская правка' WHERE id=1")
            connection.commit()
        report = generate_demo(self.db)
        self.assertTrue(report["already_generated"])
        self.assertEqual(self.query("SELECT note FROM animals WHERE id=1"), [("Тестовая пользовательская правка",)])
        generate_demo(self.db, force=True)
        self.assertNotEqual(self.query("SELECT note FROM animals WHERE id=1"), [("Тестовая пользовательская правка",)])

    def test_force_cannot_replace_non_synthetic_database(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("CREATE TABLE import_meta(key TEXT PRIMARY KEY,value TEXT)")
            connection.execute("INSERT INTO import_meta VALUES('source_sha256','some-private-source')")
            connection.commit()
        original = self.db.read_bytes()
        for force in (False, True):
            with self.assertRaisesRegex(ValueError, "замена запрещена"):
                generate_demo(self.db, force=force)
            self.assertEqual(self.db.read_bytes(), original)

    def test_existing_unmarked_workbook_is_never_overwritten(self):
        workbook = openpyxl.Workbook()
        workbook.active["A1"] = "Другая рабочая книга"
        workbook.save(self.xlsx)
        original = self.xlsx.read_bytes()
        with self.assertRaisesRegex(ValueError, "перезапись запрещена"):
            generate_demo(self.db, self.xlsx, force=True)
        self.assertEqual(self.xlsx.read_bytes(), original)
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
