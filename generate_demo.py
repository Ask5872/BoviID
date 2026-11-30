"""Build a fully artificial, reproducible BoviID demonstration dataset.

No original workbook, private record, production identifier or contact is read.
All records below are authored in code and marked DEMO. The generated workbook
passes through the same importer used by the application.

    python generate_demo.py --db data/demo.db --xlsx data/demo.xlsx

An existing demo database is left untouched unless --force is explicit.
Even --force refuses to replace a database without our synthetic marker.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import openpyxl
from openpyxl.styles import Font, PatternFill

from import_data import import_workbook


AS_OF = "2026-11-28"
FIXED_TIMESTAMP = "2026-11-28T00:00:00+00:00"
SOURCE_NAME = "Искусственный демонстрационный набор"
WORKBOOK_MARKER = "BOVIID_SYNTHETIC_DEMO_V1"
SEED_VERSION = "1"

HEADERS = {
    "Описание": ["Лист", "Что содержит", "Кто ведёт"],
    "Реестр": ["Инв. №", "ИНЖ", "Кличка", "Пол", "Порода", "Дата рождения", "Мать", "Отец", "Происхождение", "Номер страны происхождения", "Дата поступления", "Группа", "Статус", "Примечание"],
    "Осеменения": ["Дата", "Инв. №", "Бык", "Семя с заданным полом", "Техник", "Как выявили готовность", "Дата УЗИ", "Результат УЗИ"],
    "Отёлы": ["Дата отёла", "Инв. № коровы", "№ лактации", "Ход отёла", "Пол телёнка", "Вес телёнка, кг", "Инв. № телёнка", "Примечание"],
    "Контрольные дойки": ["Animal ID", "Test date", "Milk (kg)", "Fat (%)", "Protein (%)", "SCC (x1000/ml)", "DIM"],
    "Ветжурнал": ["Дата", "Животное", "Диагноз", "Препарат", "Доза", "Способ введения", "Курс, дн.", "Ожидание по молоку, дн.", "Ветврач"],
    "Ветмероприятия": ["Дата", "ИНЖ", "Мероприятие", "Препарат / метод", "Серия", "Результат"],
    "Перемещения": ["Дата", "Инв. №", "Откуда", "Куда", "Основание"],
    "Выбытие": ["Дата", "ИНЖ", "Инв. №", "Вид выбытия", "Причина", "Живой вес, кг", "Акт №"],
    "Быки": ["Код", "Кличка", "Порода", "Поставщик", "Страна"],
}


def demo_records():
    """Return authored synthetic rows; deliberately independent of input files."""
    sheets = {name: [] for name in HEADERS}
    for name in HEADERS:
        if name != "Описание":
            sheets["Описание"].append([name, "Искусственные учебные данные. Не сведения реального хозяйства.", "Генератор демо"])
    sheets["Быки"] = [
        ["DEMO-BULL-A", "Демо бык A", "Голштинская", "Вымышленный поставщик A", "Демо"],
        ["DEMO-BULL-B", "Демо бык B", "Чёрно-пёстрая", "Вымышленный поставщик B", "Демо"],
    ]
    for i in range(1, 49):
        inventory = 9000 + i if i != 48 else 9047
        name = f"Демо {i:02d}" if i not in (45, 46) else "Демо одинаковая кличка"
        if i <= 36:
            birth = f"{2020 + i % 3}-03-{1 + i % 26:02d}"
            group = "Дойное 1" if i <= 12 else "Дойное 2" if i <= 24 else "Сухостой"
        elif i <= 44:
            birth, group = f"2025-05-{i - 20:02d}", "Тёлки"
        else:
            birth, group = f"2026-11-{i - 44:02d}", "Телята"
        mother = 9000 + i - 44 if i >= 45 else None
        father = "DEMO-BULL-A" if i >= 37 else None
        status = "выбыл" if 33 <= i <= 36 else "в стаде"
        sheets["Реестр"].append([
            inventory, f"DEMO-{i:04d}", name, "тёлка",
            "Голштинская" if i % 3 else "Чёрно-пёстрая", birth,
            mother, father, "Искусственная запись", None, None,
            group if status == "в стаде" else None, status,
            "Полностью вымышленные сведения для демонстрации.",
        ])
        movement_date = birth if i >= 45 else "2025-12-01"
        # 47/48 share a collar intentionally; their separate registry records
        # are preserved and one collision event is placed in quarantine below.
        if i <= 46:
            sheets["Перемещения"].append([movement_date, inventory, None, group, "Учебная постановка на учёт"])
        if i <= 40:
            sheets["Ветмероприятия"].append(["2026-09-10", f"DEMO-{i:04d}", "Учебное исследование", "Демонстрационный метод", "DEMO-SERIES-01", "отрицательно"])
    # Every lactating demo animal has a known prior calving before the chart.
    for i in range(1, 25):
        sheets["Отёлы"].append(["2025-10-01", 9000 + i, 1, "лёгкий", "т", 34 + i % 5, None, "Учебная история; сведения о телёнке не заданы"])
        sheets["Осеменения"].append(["2026-02-01", 9000 + i, "DEMO-BULL-A" if i % 2 else "DEMO-BULL-B", "да" if i % 3 == 0 else None, "Демо техник", "учебная запись", "2026-03-05", "стельная" if i <= 4 else "яловая"])
    for i in range(1, 5):
        sheets["Отёлы"].append([f"2026-11-{i:02d}", 9000 + i, 2, "лёгкий", "т", 36 + i, 9044 + i if i < 4 else 9047, "Вымышленное событие"])
    for month_index in range(12):
        year, month = (2025, 12) if month_index == 0 else (2026, month_index)
        test_date = date(year, month, 15)
        for i in range(1, 25):
            last_calving = date(2026, 11, i) if month == 11 and i <= 4 else date(2025, 10, 1)
            milk = round(22 + (i % 7) * 1.4 + (month_index % 4) * 0.6 - month_index * 0.12, 1)
            fat, protein = round(3.6 + i % 5 * 0.06, 2), round(3.12 + i % 4 * 0.04, 2)
            scc = 75 + i * 4 + month_index * 3
            if i == 2 and month_index == 11:
                scc = 480
            # A deliberate missing lab measurement illustrates missing != zero.
            if i == 4 and month_index == 6:
                fat = protein = scc = None
            sheets["Контрольные дойки"].append([9000 + i, test_date.isoformat(), milk, fat, protein, scc, (test_date - last_calving).days])
    for inv, start, course, wait in [(9001, "2026-11-26", 3, 5), (9002, "2026-11-10", 3, 2), (9003, AS_OF, 2, 3)]:
        sheets["Ветжурнал"].append([start, inv, "Учебная запись осмотра", "Демо препарат — не лекарственное назначение", "Демонстрационное поле", "Не применяется", course, wait, "Демо ветеринар"])
    for i in range(33, 37):
        sheets["Выбытие"].append([f"2026-11-{i - 13:02d}", f"DEMO-{i:04d}", 9000 + i, "продажа", "Вымышленный пример выбытия", 500 + i, f"DEMO-ACT-{i}"])
    # Incomplete histories intentionally lack a corresponding registry row.
    sheets["Перемещения"].append(["2026-11-27", 9099, None, "Карантин", "Учебный пример отсутствия реестра"])
    sheets["Ветмероприятия"].append([AS_OF, "DEMO-UNLISTED", "Учебное исследование", "Демонстрационный метод", "DEMO-SERIES-02", "отрицательно"])
    # Exactly three independent identity conflicts, all entirely artificial.
    sheets["Перемещения"].append([AS_OF, 9047, "Телята", "Карантин", "Учебная коллизия инвентарного номера"])
    sheets["Ветжурнал"].append([AS_OF, "Демо одинаковая кличка", "Учебная запись осмотра", "Демо препарат", "Демонстрационное поле", "Не применяется", 1, 0, "Демо ветеринар"])
    sheets["Выбытие"].append([AS_OF, "DEMO-0002", 9001, "продажа", "Учебное противоречие двух идентификаторов", 500, "DEMO-CONFLICT"])
    return sheets


def _write_workbook(path):
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    workbook.properties.creator = "BoviID Demo Generator"
    workbook.properties.title = SOURCE_NAME
    workbook.properties.description = "Полностью искусственные записи, созданные программно. Реальные данные не использованы."
    workbook.properties.keywords = WORKBOOK_MARKER
    workbook.properties.created = workbook.properties.modified = datetime(2026, 11, 28)
    records = demo_records()
    for name, headers in HEADERS.items():
        sheet = workbook.create_sheet(name)
        sheet.append(headers)
        for row in records[name]:
            sheet.append(row)
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="164E3C")
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = min(44, max(15, len(str(column[0].value)) + 3))
    workbook.save(path)
    workbook.close()
    # XLSX is a ZIP container. Stable entry timestamps make the sample bytes
    # reproducible, allowing meaningful hashing and unchanged-file previews.
    with ZipFile(path, "r") as archive:
        entries = [(name, archive.read(name)) for name in sorted(archive.namelist())]
    with ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, content in entries:
            if name == "docProps/core.xml":
                content = re.sub(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]+", rb"\g<1>2026-11-28T00:00:00Z", content)
            info = ZipInfo(name, (2026, 11, 28, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            archive.writestr(info, content)


def _existing_demo_report(path):
    """Read-only guard: even --force cannot touch an arbitrary database."""
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            marker = connection.execute("SELECT value FROM import_meta WHERE key='source_sha256'").fetchone()
            label = connection.execute("SELECT value FROM import_meta WHERE key='synthetic_demo'").fetchone()
            if not marker or marker[0] != "synthetic" or not label or label[0] != "true":
                raise ValueError("Файл не является сгенерированной демонстрационной базой; замена запрещена.")
            row = connection.execute("SELECT value FROM import_meta WHERE key='report'").fetchone()
            return json.loads(row[0]) if row else {}
    except (sqlite3.Error, json.JSONDecodeError) as error:
        raise ValueError("Невозможно подтвердить демонстрационное происхождение существующей базы; замена запрещена.") from error


def _export_sample(path):
    path = Path(path)
    if path.exists():
        try:
            workbook = openpyxl.load_workbook(path, read_only=True)
            marker = workbook.properties.keywords
            workbook.close()
        except Exception as error:
            raise ValueError("Существующий XLSX не распознан как искусственный демо-набор; перезапись запрещена.") from error
        if marker != WORKBOOK_MARKER:
            raise ValueError("Существующий XLSX не является искусственным демо-набором; перезапись запрещена.")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_workbook(path)


def generate_demo(db_path, xlsx_path=None, force=False):
    """Create demo DB; preserve an existing demo and all user edits by default."""
    db_path = Path(db_path)
    if db_path.exists():
        report = _existing_demo_report(db_path)
        if not force:
            if xlsx_path:
                _export_sample(xlsx_path)
            return {**report, "already_generated": True}
    # Validate sample destination before preparing a database replacement.
    if xlsx_path:
        _export_sample(xlsx_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="boviid-synthetic-", dir=db_path.parent) as temporary:
        temporary = Path(temporary)
        workbook_path, stage_db = temporary / "demo.xlsx", temporary / "demo.db"
        _write_workbook(workbook_path)
        workbook_hash = hashlib.sha256(workbook_path.read_bytes()).hexdigest()
        report = import_workbook(workbook_path, stage_db)
        report.update(source_file=SOURCE_NAME, source_sha256="synthetic", synthetic_demo=True,
                      seed_version=SEED_VERSION, as_of=AS_OF, imported_at=FIXED_TIMESTAMP,
                      workbook_sha256=workbook_hash, already_generated=False)
        report["normalization_policy"] = "Данные полностью вымышлены. DEMO-* — учебные ID, не государственные номера. Три искусственных противоречия оставлены для ручной проверки."
        with closing(sqlite3.connect(stage_db)) as connection:
            with connection:
                # DEMO identifiers are intentionally fake; explain this without
                # presenting their expected format as a production data defect.
                connection.execute("UPDATE quality_issues SET code='demo_identifier',severity='info',message='Искусственный идентификатор DEMO. Не является государственным номером.' WHERE code='unrecognized_inj_format'")
                connection.execute("UPDATE events SET created_at=?", (FIXED_TIMESTAMP,))
                report["quality_by_code"] = dict(connection.execute("SELECT code,COUNT(*) FROM quality_issues GROUP BY code"))
                for key, value in {
                    "source_file": SOURCE_NAME, "source_sha256": "synthetic", "synthetic_demo": "true",
                    "seed_version": SEED_VERSION, "as_of": AS_OF, "latest_event_date": AS_OF,
                    "imported_at": FIXED_TIMESTAMP, "workbook_sha256": workbook_hash,
                    "report": json.dumps(report, ensure_ascii=False),
                }.items():
                    connection.execute("INSERT OR REPLACE INTO import_meta(key,value) VALUES(?,?)", (key, value))
        # Replacement is permitted only after the target's synthetic marker was
        # checked above. New data is complete before this atomic rename.
        os.replace(stage_db, db_path)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(__file__).parent / "data" / "demo.db")
    parser.add_argument("--xlsx", type=Path, help="Сохранить искусственный набор для проверки импорта")
    parser.add_argument("--force", action="store_true", help="Пересоздать только ранее сгенерированную демонстрационную базу")
    args = parser.parse_args()
    try:
        report = generate_demo(args.db, args.xlsx, force=args.force)
    except (ValueError, OSError) as error:
        parser.exit(1, str(error) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
