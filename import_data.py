"""Traceable, conservative import of the supplied cattle workbook into SQLite.

Usage: python import_data.py SOURCE.xlsx --db data/passport.db
       python import_data.py SOURCE.xlsx --preview --report import-report.json

An existing import is never replaced. Reimporting the same bytes is a no-op;
preview uses a separate temporary database and cannot alter application records.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import math
import re
import sqlite3
import tempfile
from pathlib import Path

import openpyxl


SHEETS = {
    "Осеменения": ("insemination", "Дата", "Инв. №"),
    "Отёлы": ("calving", "Дата отёла", "Инв. № коровы"),
    "Контрольные дойки": ("milk", "Test date", "Animal ID"),
    "Ветжурнал": ("treatment", "Дата", "Животное"),
    "Ветмероприятия": ("vaccination", "Дата", "ИНЖ"),
    "Перемещения": ("movement", "Дата", "Инв. №"),
    "Выбытие": ("exit", "Дата", "Инв. №"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS animals(
 id INTEGER PRIMARY KEY, inventory TEXT, inj TEXT, name TEXT, sex TEXT, breed TEXT,
 birth_date TEXT, arrival_date TEXT, mother TEXT, father TEXT, origin TEXT,
 source_group TEXT, status TEXT, note TEXT, source_row INTEGER,
 foreign_identifier TEXT, mother_animal_id INTEGER REFERENCES animals(id),
 father_bull_code TEXT REFERENCES bulls(code), revision INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, animal_id INTEGER NOT NULL REFERENCES animals(id),
 kind TEXT NOT NULL, event_date TEXT NOT NULL, data_json TEXT NOT NULL,
 source_sheet TEXT, source_row INTEGER, created_by TEXT DEFAULT 'Импорт Excel',
 created_at TEXT);
CREATE TABLE IF NOT EXISTS quarantine(
 id INTEGER PRIMARY KEY, source_sheet TEXT, source_row INTEGER, reason TEXT, raw_json TEXT);
CREATE TABLE IF NOT EXISTS bulls(
 code TEXT PRIMARY KEY, name TEXT, breed TEXT, supplier TEXT, country TEXT);
CREATE TABLE IF NOT EXISTS import_meta(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS animal_identifiers(
 animal_id INTEGER NOT NULL REFERENCES animals(id), kind TEXT NOT NULL,
 value TEXT NOT NULL, source_sheet TEXT, source_row INTEGER,
 UNIQUE(animal_id,kind,value));
CREATE TABLE IF NOT EXISTS quality_issues(
 id INTEGER PRIMARY KEY, animal_id INTEGER REFERENCES animals(id),
 event_id INTEGER REFERENCES events(id), source_sheet TEXT, source_row INTEGER,
 code TEXT NOT NULL, severity TEXT NOT NULL, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS source_records(
 source_sheet TEXT NOT NULL, source_row INTEGER NOT NULL, raw_json TEXT NOT NULL,
 result TEXT NOT NULL, animal_id INTEGER REFERENCES animals(id),
 event_id INTEGER REFERENCES events(id), PRIMARY KEY(source_sheet,source_row));
CREATE INDEX IF NOT EXISTS idx_events_animal_date ON events(animal_id,event_date);
CREATE INDEX IF NOT EXISTS idx_events_kind_date ON events(kind,event_date);
CREATE INDEX IF NOT EXISTS idx_animals_inventory ON animals(inventory);
CREATE INDEX IF NOT EXISTS idx_animals_inj ON animals(inj);
CREATE INDEX IF NOT EXISTS idx_quality_animal ON quality_issues(animal_id);
CREATE INDEX IF NOT EXISTS idx_identifiers_lookup ON animal_identifiers(kind,value);
CREATE INDEX IF NOT EXISTS idx_quarantine_source ON quarantine(source_sheet,source_row);
"""


def text(value):
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    value = str(value).strip()
    return value or None


def json_value(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    return value


def dumps(value):
    return json.dumps(value, ensure_ascii=False, default=json_value)


def parse_date(value):
    """Parse only known workbook formats; invalid dates never become today's date."""
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, (dt.datetime, dt.date)):
        return value.date().isoformat() if isinstance(value, dt.datetime) else value.isoformat()
    value = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                "%d.%m.%Y", "%d/%m/%Y", "%d.%m.%y", "%d/%m/%y"):
        try:
            return dt.datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Некорректная дата: {value}")


def normalize_inj(value):
    """Normalize dataset IDs, returning a mandatory flag for inferred prefixes.

    This is a dataset-specific rule, not a validation of a government identifier.
    """
    raw = text(value)
    if not raw:
        return None, None
    clean = re.sub(r"\s+", "", raw).upper()
    if re.fullmatch(r"T\d{9}", clean):
        return clean, "incomplete_inj_prefix"
    if re.fullmatch(r"KZT\d{9}", clean):
        return clean, "normalized_inj" if clean != raw else None
    return clean, "unrecognized_inj_format"


def normalize_breed(value):
    raw = text(value)
    key = (raw or "").lower().replace("ё", "е")
    if key in {"голштинская", "голштино-фризская", "голшт."}:
        return "Голштинская"
    if key in {"черно-пестрая", "чернопестрая", "черно-пёстрая"}:
        return "Чёрно-пёстрая"
    return raw


def number(value):
    if value is None or value == "":
        return None
    result = float(str(value).replace(",", ".").replace(" ", ""))
    if not math.isfinite(result):
        raise ValueError("Число не является конечным")
    return int(result) if result.is_integer() else result


def ensure_import_schema(connection):
    """Upgrade the import-owned fields without replacing any existing rows."""
    fields = {row[1] for row in connection.execute("PRAGMA table_info(animals)")}
    for name, definition in {
        "foreign_identifier": "TEXT", "mother_animal_id": "INTEGER REFERENCES animals(id)",
        "father_bull_code": "TEXT REFERENCES bulls(code)", "revision": "INTEGER NOT NULL DEFAULT 1",
    }.items():
        if name not in fields:
            connection.execute(f"ALTER TABLE animals ADD COLUMN {name} {definition}")
    try:
        from schema import ensure_schema
    except ModuleNotFoundError as error:
        if error.name != "schema":
            raise
    else:
        ensure_schema(connection)


class Importer:
    def __init__(self, connection, rows):
        self.db = connection
        self.rows = rows
        self.animals = {}
        self.by_inventory = collections.defaultdict(set)
        self.by_inj = collections.defaultdict(set)
        self.by_name = collections.defaultdict(set)
        self.exit_dates = {}
        self.now = dt.datetime.now(dt.timezone.utc).isoformat()
        self.bulls = {}
        self.event_dates = []
        self.inferred_aliases = set()

    def issue(self, sheet, row, code, message, animal=None, event=None, severity="warning"):
        self.db.execute("INSERT INTO quality_issues(animal_id,event_id,source_sheet,source_row,code,severity,message) VALUES(?,?,?,?,?,?,?)",
                        (animal, event, sheet, row, code, severity, message))

    def lineage(self, sheet, row, raw, result, animal=None, event=None):
        self.db.execute("INSERT INTO source_records VALUES(?,?,?,?,?,?)",
                        (sheet, row, dumps(raw), result, animal, event))

    def reject(self, sheet, row, raw, reason):
        self.db.execute("INSERT INTO quarantine(source_sheet,source_row,reason,raw_json) VALUES(?,?,?,?)",
                        (sheet, row, reason, dumps(raw)))
        self.lineage(sheet, row, raw, "quarantine")

    def add_alias(self, aid, kind, value, sheet, row):
        if not value:
            return
        target = self.by_inventory if kind == "inventory" else self.by_inj
        target[value].add(aid)
        self.db.execute("INSERT OR IGNORE INTO animal_identifiers VALUES(?,?,?,?,?)", (aid, kind, value, sheet, row))

    def add_animal(self, values, sheet, row):
        cols = list(values)
        cursor = self.db.execute(f"INSERT INTO animals({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", tuple(values.values()))
        aid = cursor.lastrowid
        self.animals[aid] = values
        self.add_alias(aid, "inventory", values.get("inventory"), sheet, row)
        self.add_alias(aid, "inj", values.get("inj"), sheet, row)
        if values.get("name"):
            self.by_name[values["name"].casefold()].add(aid)
        return aid

    def skeleton(self, inventory=None, inj=None, sheet=None, row=None):
        values = dict(inventory=inventory, inj=inj, name=None, sex=None, breed=None,
                      birth_date=None, arrival_date=None, mother=None, father=None,
                      origin=None, source_group=None, status="неизвестно",
                      note="Нет записи в реестре. Паспорт восстановлен только по событиям; личность требует проверки.", source_row=None)
        aid = self.add_animal(values, sheet, row)
        self.issue(sheet, row, "missing_registry", values["note"], aid)
        return aid

    def date(self, value, sheet, row, field, animal=None):
        try:
            return parse_date(value)
        except ValueError:
            self.issue(sheet, row, "invalid_date", f"Поле «{field}»: дата {value!r} не распознана.", animal)
            return None

    def inj(self, value, sheet, row, animal=None):
        normalized, flag = normalize_inj(value)
        if flag:
            messages = {
                "incomplete_inj_prefix": f"Неполный префикс ИНЖ {value} сохранён. Предполагаемый вариант KZ{normalized} требует подтверждения.",
                "normalized_inj": f"Пробелы/регистр ИНЖ нормализованы: {value} → {normalized}.",
                "unrecognized_inj_format": f"Формат ИНЖ не совпадает с шаблоном набора: {value}.",
            }
            self.issue(sheet, row, flag, messages[flag], animal,
                       severity="info" if flag == "normalized_inj" else "warning")
        return normalized

    def import_registry(self):
        for row, raw in self.rows.get("Реестр", []):
            if not text(raw.get("Инв. №")) and not text(raw.get("ИНЖ")):
                self.reject("Реестр", row, raw, "В реестре отсутствуют оба идентификатора")
                continue
            inj, _ = normalize_inj(raw.get("ИНЖ"))
            values = dict(
                inventory=text(raw.get("Инв. №")), inj=inj, name=text(raw.get("Кличка")),
                sex=text(raw.get("Пол")), breed=normalize_breed(raw.get("Порода")),
                birth_date=self.date(raw.get("Дата рождения"), "Реестр", row, "Дата рождения"),
                arrival_date=self.date(raw.get("Дата поступления"), "Реестр", row, "Дата поступления"),
                mother=text(raw.get("Мать")), father=text(raw.get("Отец")),
                foreign_identifier=text(raw.get("Номер страны происхождения")),
                origin=text(raw.get("Происхождение")), source_group=text(raw.get("Группа")),
                status=text(raw.get("Статус")) or "неизвестно", note=text(raw.get("Примечание")), source_row=row)
            existing = None
            for candidate in self.by_inj.get(inj, set()) if inj else []:
                previous = self.animals[candidate]
                same = all(previous.get(k) == values.get(k) for k in values if k not in {"note", "source_row", "inventory"})
                explicit_retag = "перебиркована" in (values.get("note") or "").casefold()
                if same and (previous.get("inventory") == values["inventory"] or explicit_retag):
                    existing = candidate
                    break
            if existing:
                self.add_alias(existing, "inventory", values["inventory"], "Реестр", row)
                self.lineage("Реестр", row, raw, "merged_duplicate", existing)
                self.issue("Реестр", row, "registry_duplicate", "Совпадающие сведения объединены; исходная строка и идентификаторы сохранены.", existing, severity="info")
                self.inj(raw.get("ИНЖ"), "Реестр", row, existing)
                continue
            aid = self.add_animal(values, "Реестр", row)
            self.lineage("Реестр", row, raw, "animal", aid)
            self.inj(raw.get("ИНЖ"), "Реестр", row, aid)
            if not inj:
                self.issue("Реестр", row, "missing_inj", "В реестре отсутствует ИНЖ; поиск возможен по внутреннему ID и инвентарному номеру.", aid)
        for inj, ids in self.by_inj.items():
            if len(ids) > 1:
                for aid in ids:
                    self.issue("Реестр", self.animals[aid]["source_row"], "duplicate_inj", f"ИНЖ {inj} встречается у нескольких записей. Автоматическое объединение запрещено.", aid, severity="error")
        for inv, ids in self.by_inventory.items():
            if len(ids) > 1:
                for aid in ids:
                    self.issue("Реестр", self.animals[aid]["source_row"], "reused_inventory", f"Инвентарный номер {inv} используется несколькими животными; события сопоставляются по датам жизни.", aid, severity="info")
        # An inferred alias never changes the stored registry ID. Require exactly
        # one registry identity across the two spelling variants.
        suffixes = collections.defaultdict(set)
        for aid, animal in self.animals.items():
            identifier = animal.get("inj") or ""
            if re.fullmatch(r"(?:KZ)?T\d{9}", identifier):
                suffixes[identifier[-10:]].add(aid)
        for suffix, ids in suffixes.items():
            if len(ids) != 1:
                continue
            aid = next(iter(ids))
            current = self.animals[aid]["inj"]
            alias = "KZ" + suffix if current == suffix else suffix
            if alias not in self.by_inj:
                self.add_alias(aid, "inj", alias, "Реестр", self.animals[aid]["source_row"])
                self.inferred_aliases.add((aid, alias))

    def link_parentage(self, animal_ids=None):
        """Resolve exact parent references only; retain raw text and ambiguity."""
        selected = set(animal_ids) if animal_ids is not None else set(self.animals)
        for aid in selected:
            animal = self.animals[aid]
            raw_mother = text(animal.get("mother"))
            mother_id = None
            if raw_mother:
                if raw_mother.isdigit():
                    candidates = set(self.by_inventory.get(raw_mother, set()))
                else:
                    mother_inj, _ = normalize_inj(raw_mother)
                    candidates = set(self.by_inj.get(mother_inj, set()))
                born = animal.get("birth_date")
                candidates = self.eligible(candidates, born) if born else candidates
                candidates = {candidate for candidate in candidates if candidate != aid
                              and self.animals[candidate].get("sex") not in {"бычок", "бык"}
                              and (not born or not self.animals[candidate].get("birth_date")
                                   or self.animals[candidate]["birth_date"] < born)}
                if len(candidates) == 1 and born:
                    mother_id = next(iter(candidates))
                else:
                    code = "ambiguous_mother" if len(candidates) > 1 or not born else "unresolved_mother"
                    self.issue("Реестр", animal.get("source_row"), code,
                               f"Материнская ссылка не подтверждена: подходящих записей {len(candidates)}. Требуется сверка идентификатора и дат.", aid)
            father_code = None
            raw_father = text(animal.get("father"))
            if raw_father:
                value = raw_father.casefold()
                matches = [code for code, bull in self.bulls.items()
                           if re.search(r"(?<![\w])" + re.escape(code.casefold()) + r"(?![\w])", value)
                           or (bull.get("name") or "").casefold() == value]
                if len(matches) == 1:
                    father_code = matches[0]
                else:
                    self.issue("Реестр", animal.get("source_row"), "unresolved_father",
                               "Отец не сопоставлен однозначно по коду или точной кличке справочника.", aid)
            self.db.execute("UPDATE animals SET mother_animal_id=?,father_bull_code=? WHERE id=?",
                            (mother_id, father_code, aid))
            animal["mother_animal_id"] = mother_id
            animal["father_bull_code"] = father_code

    def inj_compatible(self, aid, identifier):
        return not identifier or not self.animals[aid].get("inj") or aid in self.by_inj.get(identifier, set())

    def eligible(self, ids, date, respect_exit=True):
        if not date:
            return set(ids)
        return {aid for aid in ids
                if (not self.animals[aid].get("birth_date") or self.animals[aid]["birth_date"] <= date)
                and (not self.animals[aid].get("arrival_date") or self.animals[aid]["arrival_date"] <= date)
                and (not respect_exit or not self.exit_dates.get(aid) or date <= self.exit_dates[aid])}

    def prepare_exit_bounds(self):
        """Use both keys first, then unambiguous lifetime matches; never latest-row wins."""
        pending = []
        for row, raw in self.rows.get("Выбытие", []):
            try:
                date = parse_date(raw.get("Дата"))
            except ValueError:
                continue
            if not date:
                continue
            inv = text(raw.get("Инв. №")); inj, _ = normalize_inj(raw.get("ИНЖ"))
            ids = self.by_inj.get(inj, set()) if inj else set()
            inv_ids = self.by_inventory.get(inv, set())
            if ids and inv_ids:
                ids = ids & inv_ids
            elif not ids:
                ids = inv_ids
            ids = self.eligible(ids, date, respect_exit=False)
            if len(ids) == 1:
                aid = next(iter(ids))
                known = self.animals[aid].get("inj")
                if not self.inj_compatible(aid, inj):
                    pending.append((row, raw, date)); continue
                self.exit_dates[aid] = min(date, self.exit_dates.get(aid, date))
                if inv and not inv_ids:
                    self.add_alias(aid, "inventory", inv, "Выбытие", row)
                if inj and not self.by_inj.get(inj):
                    self.add_alias(aid, "inj", inj, "Выбытие", row)
                    if not known:
                        self.animals[aid]["inj"] = inj
                        self.db.execute("UPDATE animals SET inj=? WHERE id=?", (inj, aid))
            elif not ids and not inv_ids and not self.by_inj.get(inj):
                aid = self.skeleton(inv, inj, "Выбытие", row)
                self.exit_dates[aid] = date
            else:
                pending.append((row, raw, date))
        # A previously established exit can disambiguate reused collars.
        for row, raw, date in pending:
            inv = text(raw.get("Инв. №")); inj, _ = normalize_inj(raw.get("ИНЖ"))
            candidates = self.eligible(self.by_inventory.get(inv, set()), date)
            if inj and self.by_inj.get(inj):
                candidates &= self.by_inj[inj]
            if len(candidates) == 1:
                aid = next(iter(candidates))
                if not self.inj_compatible(aid, inj):
                    continue
                self.exit_dates[aid] = min(date, self.exit_dates.get(aid, date))

    def resolve(self, value, date, sheet, row, inj_value=None):
        inv = text(value)
        name_hint = None
        inj = normalize_inj(inj_value)[0] if inj_value else None
        if sheet == "Ветмероприятия":
            inj = normalize_inj(value)[0]
            if not inj:
                return None, "Отсутствует ИНЖ"
            candidates = self.by_inj.get(inj, set())
            if not candidates:
                return self.skeleton(inj=inj, sheet=sheet, row=row), None
        else:
            if sheet == "Ветжурнал" and inv and not inv.isdigit():
                match = re.match(r"^(\d+)\s+(.+)$", inv)
                if match:
                    inv = match.group(1)
                    name_hint = match.group(2).strip()
                else:
                    candidates = self.eligible(self.by_name.get(inv.casefold(), set()), date)
                    if len(candidates) == 1:
                        aid = next(iter(candidates))
                        self.issue(sheet, row, "name_only_match", "Событие связано по единственной подходящей кличке; требуется проверка личности.", aid)
                        return aid, None
                    return None, f"Неоднозначная/неизвестная кличка «{inv}»; кандидатов: {len(candidates)}"
            if not inv:
                return None, "Отсутствует идентификатор животного"
            candidates = self.by_inventory.get(inv, set())
            if inj:
                inj_ids = self.by_inj.get(inj, set())
                if candidates and inj_ids:
                    if not candidates & inj_ids:
                        return None, "Конфликт ИНЖ и инвентарного номера"
                    candidates &= inj_ids
                elif inj_ids:
                    candidates = inj_ids
                elif candidates:
                    viable = self.eligible(candidates, date)
                    if any(not self.inj_compatible(a, inj) for a in viable):
                        return None, "ИНЖ события не совпадает с ИНЖ реестра"
            if not candidates:
                return self.skeleton(inv, inj, sheet, row), None
        eligible = self.eligible(candidates, date)
        if len(eligible) == 1:
            aid = next(iter(eligible))
            known_name = self.animals[aid].get("name")
            if name_hint and known_name and name_hint.casefold() != known_name.casefold():
                self.issue(sheet, row, "name_number_conflict", f"В журнале кличка «{name_hint}», по номеру — «{known_name}». Связь по номеру требует проверки.", aid)
            return aid, None
        if not eligible:
            return None, "Дата события вне известных дат жизни/выбытия животного"
        return None, f"Неоднозначный идентификатор; подходящих животных: {len(eligible)}"

    def normalized_event(self, kind, raw, sheet, row, aid):
        normalized = {}
        if kind == "milk":
            for field in ("Milk (kg)", "Fat (%)", "Protein (%)", "SCC (x1000/ml)", "DIM"):
                try:
                    normalized[field] = number(raw.get(field))
                    if normalized[field] is not None and normalized[field] < 0:
                        self.issue(sheet, row, "negative_measurement", f"Отрицательное значение {field} сохранено для проверки.", aid)
                except (ValueError, TypeError):
                    normalized[field] = None
                    self.issue(sheet, row, "invalid_number", f"Число в поле {field} не распознано: {raw.get(field)!r}.", aid)
            if any(normalized[k] is None for k in ("Fat (%)", "Protein (%)", "SCC (x1000/ml)")):
                self.issue(sheet, row, "missing_milk_lab", "Нет полного набора жира, белка и SCC; пропуски не заменены нулями.", aid)
        if kind == "insemination":
            normalized["ultrasound_date"] = self.date(raw.get("Дата УЗИ"), sheet, row, "Дата УЗИ", aid)
            normalized["sexed_semen"] = True if str(raw.get("Семя с заданным полом") or "").lower() == "да" else None
            bull = str(raw.get("Бык") or "").casefold()
            matches = [code for code, b in self.bulls.items() if code.casefold() in bull or b["name"].casefold() == bull]
            normalized["bull_code"] = matches[0] if len(matches) == 1 else None
        if kind == "calving":
            sex = str(raw.get("Пол телёнка") or "").casefold()
            normalized["calf_sex"] = "бычок" if sex in {"б", "бычок"} else "тёлка" if sex in {"т", "тёлочка", "телочка"} else None
            normalized["calf_inventory"] = text(raw.get("Инв. № телёнка"))
            if number(raw.get("№ лактации")) == 0:
                self.issue(sheet, row, "zero_lactation", "У отёла указан номер лактации 0; значение сохранено без исправления.", aid)
        if kind == "vaccination":
            value = str(raw.get("Результат") or "").strip().lower()
            normalized["result"] = "отрицательно" if value in {"отр.", "отр", "отрицательно"} else "положительно" if value == "пол." else None
            if value == "-":
                self.issue(sheet, row, "ambiguous_test_result", "Знак «-» в результате требует подтверждения; не считается отрицательным автоматически.", aid)
        if kind == "treatment":
            normalized["course_days"] = number(raw.get("Курс, дн."))
            normalized["milk_withdrawal_days"] = number(raw.get("Ожидание по молоку, дн."))
        return normalized

    def import_events(self):
        for sheet, (kind, date_field, key) in SHEETS.items():
            for row, raw in self.rows.get(sheet, []):
                date = self.date(raw.get(date_field), sheet, row, date_field)
                if not date:
                    self.reject(sheet, row, raw, "Отсутствует или некорректна дата события")
                    continue
                self.event_dates.append(date)
                aid, reason = self.resolve(raw.get(key), date, sheet, row, raw.get("ИНЖ") if kind == "exit" else None)
                if reason:
                    self.reject(sheet, row, raw, reason)
                    continue
                payload = dict(raw)
                payload["_normalized"] = self.normalized_event(kind, raw, sheet, row, aid)
                cursor = self.db.execute("INSERT INTO events(animal_id,kind,event_date,data_json,source_sheet,source_row,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)",
                                         (aid, kind, date, dumps(payload), sheet, row, "Импорт Excel", self.now))
                eid = cursor.lastrowid
                self.lineage(sheet, row, raw, "event", aid, eid)
                if kind in {"exit", "vaccination"}:
                    identifier = self.inj(raw.get("ИНЖ"), sheet, row, aid)
                    if (aid, identifier) in self.inferred_aliases:
                        self.issue(sheet, row, "inferred_identifier_match", f"Связь установлена по единственному совпадению суффикса ИНЖ {identifier}; префикс отличается от реестра. Подтвердите идентификатор.", aid, eid)
                if kind == "exit":
                    if self.animals[aid].get("status") == "в стаде":
                        self.issue(sheet, row, "status_conflict", "В реестре «в стаде», но есть событие выбытия. В паспорте принят статус по выбытию; требуется проверка.", aid, eid, "error")
                    self.db.execute("UPDATE animals SET status='выбыл' WHERE id=?", (aid,))
                elif kind == "movement" and raw.get("Куда"):
                    # Group reflects the latest chronologically recorded movement,
                    # handled after import rather than source row order.
                    pass
        for aid, in self.db.execute("SELECT DISTINCT animal_id FROM events WHERE kind='movement'").fetchall():
            last = self.db.execute("SELECT data_json FROM events WHERE animal_id=? AND kind='movement' ORDER BY event_date DESC,id DESC LIMIT 1", (aid,)).fetchone()
            target = json.loads(last[0]).get("Куда")
            if target and self.animals[aid].get("source_group") and target != self.animals[aid]["source_group"]:
                self.issue(None, None, "group_conflict", f"Группа реестра «{self.animals[aid]['source_group']}» отличается от последнего перемещения «{target}». Исходная группа сохранена.", aid)

    def run(self):
        for row, raw in self.rows.get("Описание", []):
            self.lineage("Описание", row, raw, "description")
        for row, raw in self.rows.get("Быки", []):
            code = text(raw.get("Код"))
            if not code or code in self.bulls:
                self.reject("Быки", row, raw, "Отсутствующий или повторный код быка")
                continue
            values = dict(name=text(raw.get("Кличка")), breed=normalize_breed(raw.get("Порода")), supplier=text(raw.get("Поставщик")), country=text(raw.get("Страна")))
            self.bulls[code] = values
            self.db.execute("INSERT INTO bulls VALUES(?,?,?,?,?)", (code, *values.values()))
            self.lineage("Быки", row, raw, "bull")
        self.import_registry()
        self.prepare_exit_bounds()
        self.import_events()
        self.link_parentage()
        # The index prevents later duplicate entry while preserving every source
        # event, including duplicates that need a person's review.
        from schema import event_identity
        identities = {}
        for eid, aid, kind, day, payload, sheet, source_row in self.db.execute(
                "SELECT id,animal_id,kind,event_date,data_json,source_sheet,source_row FROM events ORDER BY id").fetchall():
            identity = event_identity(aid, kind, day, payload)
            if identity in identities:
                self.issue(sheet, source_row, "duplicate_event", "Совпадающее событие уже есть; обе исходные записи сохранены для проверки.", aid, eid)
            else:
                identities[identity] = eid
                self.db.execute("UPDATE events SET event_identity=? WHERE id=?", (identity, eid))
        for sheet, records in self.rows.items():
            if sheet not in {*SHEETS, "Описание", "Реестр", "Быки"}:
                for row, raw in records:
                    self.reject(sheet, row, raw, "Неизвестный лист: сохранён без интерпретации")
        return self.summary()

    def summary(self):
        count = lambda table: self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        per_sheet = {}
        for sheet, records in self.rows.items():
            results = dict(self.db.execute("SELECT result,COUNT(*) FROM source_records WHERE source_sheet=? GROUP BY result", (sheet,)))
            per_sheet[sheet] = {"source_rows": len(records), "results": results, "reconciled": sum(results.values()) == len(records)}
        return {
            "animals": count("animals"), "registry_animals": self.db.execute("SELECT COUNT(*) FROM animals WHERE source_row IS NOT NULL").fetchone()[0],
            "incomplete_passports": self.db.execute("SELECT COUNT(*) FROM animals WHERE source_row IS NULL").fetchone()[0],
            "events": count("events"), "quarantine": count("quarantine"), "bulls": count("bulls"),
            "source_rows": count("source_records"), "quality_issues": count("quality_issues"),
            "quality_by_code": dict(self.db.execute("SELECT code,COUNT(*) FROM quality_issues GROUP BY code")),
            "parent_links": {"mothers": self.db.execute("SELECT COUNT(*) FROM animals WHERE mother_animal_id IS NOT NULL").fetchone()[0],
                             "fathers": self.db.execute("SELECT COUNT(*) FROM animals WHERE father_bull_code IS NOT NULL").fetchone()[0]},
            "events_by_kind": dict(self.db.execute("SELECT kind,COUNT(*) FROM events GROUP BY kind")),
            "quarantine_by_reason": dict(self.db.execute("SELECT reason,COUNT(*) FROM quarantine GROUP BY reason")),
            "latest_event_date": max(self.event_dates) if self.event_dates else None,
            "earliest_event_date": min(self.event_dates) if self.event_dates else None,
            "sheets": per_sheet, "all_rows_reconciled": all(s["reconciled"] for s in per_sheet.values()),
            "normalization_policy": "Пробелы/регистр ИНЖ очищены; T+9 цифр сохранён. Предполагаемые алиасы T/KZT допускаются только для единственного совпадения среди реестра, с предупреждением на связанное событие. Неоднозначные связи помещены в карантин. Пропуски не равны нулю.",
        }


def read_workbook(path):
    result = {}
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook:
            iterator = sheet.iter_rows(values_only=True)
            headers = next(iterator, ())
            if sheet.title == "Реестр":
                required = {"Инв. №", "ИНЖ", "Дата рождения"}
            elif sheet.title in SHEETS:
                required = set(SHEETS[sheet.title][1:])
            elif sheet.title == "Быки":
                required = {"Код", "Кличка"}
            else:
                required = set()
            missing = required - set(headers)
            if missing:
                raise ValueError(f"Лист «{sheet.title}»: отсутствуют обязательные столбцы {', '.join(sorted(missing))}")
            records = []
            for rownum, values in enumerate(iterator, 2):
                if any(value is not None for value in values):
                    records.append((rownum, {str(k): values[i] if i < len(values) else None for i, k in enumerate(headers) if k is not None}))
            result[sheet.title] = records
    finally:
        workbook.close()
    if "Реестр" not in result:
        raise ValueError("В книге отсутствует обязательный лист «Реестр»")
    return result


def import_workbook(path, db_path):
    """Import atomically into an empty DB; same-file repeat preserves user edits."""
    path, db_path = Path(path), Path(db_path)
    source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        connection.executescript(SCHEMA)
        ensure_import_schema(connection)
        old = connection.execute("SELECT value FROM import_meta WHERE key='source_sha256'").fetchone()
        if old:
            if old[0] == source_hash:
                report = json.loads(connection.execute("SELECT value FROM import_meta WHERE key='report'").fetchone()[0])
                return {**report, "already_imported": True}
            raise ValueError("В базе уже есть другой импорт. Выполните --preview для проверки нового файла; существующие данные и пользовательские события не изменены.")
        if connection.execute("SELECT COUNT(*) FROM animals").fetchone()[0] or connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]:
            raise ValueError("База содержит данные без метки импорта. Автоматическая замена запрещена; используйте --preview.")
        rows = read_workbook(path)
        with connection:
            importer = Importer(connection, rows)
            report = importer.run()
            report.update(source_file=path.name, source_sha256=source_hash, imported_at=importer.now, already_imported=False)
            if not report["all_rows_reconciled"]:
                raise RuntimeError("Нарушена сверка количества исходных строк")
            for key, value in {"source_sha256": source_hash, "source_file": path.name, "report": dumps(report),
                               "latest_event_date": report["latest_event_date"], "as_of": report["latest_event_date"], "imported_at": importer.now, "schema_version": "1"}.items():
                connection.execute("INSERT INTO import_meta VALUES(?,?)", (key, value))
            # A local import avoids a module-import cycle and gives the first
            # batch the same provenance contract as all subsequent corrections.
            from data_ops import ensure_data_ops_schema, bootstrap_sources
            ensure_data_ops_schema(connection)
            bootstrap_sources(connection)
            errors = connection.execute("PRAGMA foreign_key_check").fetchall()
            if errors:
                raise RuntimeError(f"Нарушения внешних ключей: {errors[:3]}")
        return report
    finally:
        connection.close()


def preview_workbook(path):
    with tempfile.TemporaryDirectory(prefix="cattle-import-preview-") as temporary:
        return import_workbook(path, Path(temporary) / "preview.db")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--db", type=Path, default=Path(__file__).parent / "data" / "passport.db")
    parser.add_argument("--preview", action="store_true", help="Проверить в отдельной временной базе, не меняя рабочую")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    try:
        report = preview_workbook(args.source) if args.preview else import_workbook(args.source, args.db)
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, str(error) + "\n")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(dumps(report), encoding="utf-8")
    print(dumps(report))


if __name__ == "__main__":
    main()
