"""Confirmed, versioned data operations; never replace the application database.

preview_import creates a concrete plan against a database fingerprint. apply_import
checks that fingerprint and the revision, then commits the whole plan atomically.
Rows are matched by their contents and unique business keys, not Excel position.
Original source_records remain intact; source_versions records every later change.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from import_data import (Importer, SHEETS, dumps, json_value, normalize_breed,
                         normalize_inj, parse_date, read_workbook, text)
from schema import ensure_schema, event_identity, bump_data_revision
from domain import DomainError, parse_event, validate_history, validate_inventory_period


class DataOperationError(Exception):
    def __init__(self, status, message, details=None):
        super().__init__(message)
        self.status, self.message, self.details = status, message, details


def stamp():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, default=json_value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def rows(db, query, args=()):
    cursor = db.execute(query, args)
    keys = [column[0] for column in cursor.description]
    return [dict(zip(keys, row)) for row in cursor.fetchall()]


def one(db, query, args=()):
    found = rows(db, query, args)
    return found[0] if found else None


@contextmanager
def atomic(db):
    name = "dataop_" + uuid.uuid4().hex
    db.execute("SAVEPOINT " + name)
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO " + name)
        db.execute("RELEASE " + name)
        raise
    else:
        db.execute("RELEASE " + name)


def ensure_data_ops_schema(db):
    ensure_schema(db)
    definitions = [
        """CREATE TABLE IF NOT EXISTS import_batches(
          id TEXT PRIMARY KEY,source_file TEXT NOT NULL,source_sha256 TEXT NOT NULL,
          actor TEXT NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL,report_json TEXT)""",
        """CREATE TABLE IF NOT EXISTS source_bindings(
          id TEXT PRIMARY KEY,source_sheet TEXT NOT NULL,source_row INTEGER NOT NULL,
          current_json TEXT NOT NULL,current_hash TEXT NOT NULL,result TEXT NOT NULL,
          animal_id INTEGER REFERENCES animals(id),event_id INTEGER REFERENCES events(id),
          quarantine_id INTEGER REFERENCES quarantine(id),current_state TEXT,
          version INTEGER NOT NULL DEFAULT 1,batch_id TEXT NOT NULL,
          present_in_last_batch INTEGER NOT NULL DEFAULT 1)""",
        """CREATE TABLE IF NOT EXISTS source_versions(
          id INTEGER PRIMARY KEY,source_record_id TEXT NOT NULL,batch_id TEXT NOT NULL,
          version INTEGER NOT NULL,source_sheet TEXT NOT NULL,source_row INTEGER,
          raw_json TEXT NOT NULL,result TEXT NOT NULL,animal_id INTEGER,event_id INTEGER,
          snapshot_json TEXT,action TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,
          created_at TEXT NOT NULL,UNIQUE(source_record_id,version))""",
        """CREATE TABLE IF NOT EXISTS import_plans(
          id TEXT PRIMARY KEY,expected_revision INTEGER NOT NULL,fingerprint TEXT NOT NULL,
          source_file TEXT NOT NULL,source_sha256 TEXT NOT NULL,payload_json TEXT NOT NULL,
          summary_json TEXT NOT NULL,actor TEXT NOT NULL,created_at TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',applied_report TEXT)""",
        "CREATE INDEX IF NOT EXISTS idx_source_binding_entity ON source_bindings(animal_id,event_id)",
        "CREATE INDEX IF NOT EXISTS idx_source_versions_animal ON source_versions(animal_id,created_at)",
        "CREATE INDEX IF NOT EXISTS idx_source_versions_event ON source_versions(event_id,version)",
    ]
    for definition in definitions:
        db.execute(definition)


def current_revision(db):
    row = db.execute("SELECT value FROM import_meta WHERE key='data_revision'").fetchone()
    return int(row[0]) if row else 0


def audit(db, actor, action, detail):
    db.execute("INSERT INTO audit(timestamp,actor,action,details) VALUES(?,?,?,?)", (stamp(), actor, action, dumps(detail)))


def require_reason(reason):
    if not isinstance(reason, str) or len(reason.strip()) < 5:
        raise DataOperationError(400, "Укажите содержательное основание решения (не менее 5 символов)")
    if len(reason) > 2000:
        raise DataOperationError(400, "Основание слишком длинное")
    return reason.strip()


def require_plan_id(plan_id):
    if not isinstance(plan_id, str) or not plan_id.strip() or len(plan_id) > 128:
        raise DataOperationError(400, "Укажите строковый идентификатор плана")


def require_positive_id(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 9223372036854775807:
        raise DataOperationError(400, f"{label}: требуется положительный целочисленный идентификатор")


ANIMAL_FIELDS = ("inventory", "inj", "name", "sex", "breed", "birth_date", "arrival_date",
                 "mother", "father", "origin", "source_group", "status", "note", "foreign_identifier",
                 "mother_animal_id", "father_bull_code")


def entity_state(db, binding):
    if binding.get("event_id"):
        event = one(db, "SELECT * FROM events WHERE id=?", (binding["event_id"],))
        if not event:
            return None
        data = json.loads(event["data_json"])
        return {"animal_id": event["animal_id"], "kind": event["kind"], "event_date": event["event_date"],
                "data": {k: v for k, v in data.items() if not k.startswith("_")},
                "is_void": event.get("is_void", 0), "revision": event.get("revision", 1)}
    if binding.get("animal_id") and binding.get("source_sheet") == "Реестр":
        animal = one(db, "SELECT * FROM animals WHERE id=?", (binding["animal_id"],))
        return {key: animal.get(key) for key in (*ANIMAL_FIELDS, "revision")} if animal else None
    if binding.get("quarantine_id"):
        return one(db, "SELECT status,revision,resolved_animal_id FROM quarantine WHERE id=?", (binding["quarantine_id"],))
    return None


def record_version(db, binding, action, actor, reason, batch_id):
    state = entity_state(db, binding)
    db.execute("""INSERT INTO source_versions(source_record_id,batch_id,version,source_sheet,source_row,
      raw_json,result,animal_id,event_id,snapshot_json,action,actor,reason,created_at)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        binding["id"], batch_id, binding["version"], binding["source_sheet"], binding["source_row"],
        binding["current_json"], binding["result"], binding.get("animal_id"), binding.get("event_id"),
        canonical(state), action, actor, reason, stamp()))
    binding["current_state"] = canonical(state)
    db.execute("UPDATE source_bindings SET current_state=? WHERE id=?", (binding["current_state"], binding["id"]))


def bootstrap_sources(db):
    """Snapshot initial lineage once; no original record or user event is removed."""
    if db.execute("SELECT COUNT(*) FROM source_bindings").fetchone()[0]:
        return
    metadata = dict(db.execute("SELECT key,value FROM import_meta"))
    batch_id = "baseline-" + digest(metadata.get("source_sha256", "unknown"))[:24]
    db.execute("INSERT OR IGNORE INTO import_batches VALUES(?,?,?,?,?,?,?)",
               (batch_id, metadata.get("source_file", "Первичный импорт"), metadata.get("source_sha256", "unknown"),
                "Первичный импорт", "Исходная версия до подтверждённых исправлений", stamp(), None))
    for source in rows(db, "SELECT * FROM source_records ORDER BY source_sheet,source_row"):
        raw = json.loads(source["raw_json"])
        source_id = digest([source["source_sheet"], source["source_row"], raw])
        quarantine = one(db, "SELECT id FROM quarantine WHERE source_sheet=? AND source_row=? ORDER BY id LIMIT 1", (source["source_sheet"], source["source_row"])) if source["result"] == "quarantine" else None
        binding = dict(id=source_id, source_sheet=source["source_sheet"], source_row=source["source_row"],
                       current_json=canonical(raw), current_hash=digest(raw), result=source["result"],
                       animal_id=source["animal_id"], event_id=source["event_id"], quarantine_id=quarantine["id"] if quarantine else None,
                       current_state=None, version=1, batch_id=batch_id, present_in_last_batch=1)
        db.execute("INSERT INTO source_bindings VALUES(:id,:source_sheet,:source_row,:current_json,:current_hash,:result,:animal_id,:event_id,:quarantine_id,:current_state,:version,:batch_id,:present_in_last_batch)", binding)
        if binding["event_id"]:
            db.execute("UPDATE events SET source_record_id=?,source_batch_id=? WHERE id=?", (source_id, batch_id, binding["event_id"]))
        elif binding["animal_id"] and binding["source_sheet"] == "Реестр":
            db.execute("UPDATE animals SET source_record_id=COALESCE(source_record_id,?),source_batch_id=COALESCE(source_batch_id,?) WHERE id=?", (source_id, batch_id, binding["animal_id"]))
        record_version(db, binding, "baseline", "Первичный импорт", "Сохранена исходная версия", batch_id)


def fingerprint(db):
    checksum = hashlib.sha256()
    for table in ("animals", "events", "quarantine", "bulls", "animal_identifiers", "source_bindings"):
        cursor = db.execute("SELECT * FROM " + table + " ORDER BY " + ("code" if table == "bulls" else "rowid"))
        checksum.update(table.encode())
        for row in cursor:
            checksum.update(canonical(list(row)).encode("utf-8"))
    return checksum.hexdigest()


def business_key(sheet, raw):
    if sheet == "Реестр":
        identifier = normalize_inj(raw.get("ИНЖ"))[0]
        return ("inj", identifier) if identifier else ("inventory", text(raw.get("Инв. №")))
    if sheet == "Быки":
        return (text(raw.get("Код")),)
    if sheet == "Описание":
        return (text(raw.get("Лист")),)
    if sheet in SHEETS:
        _, date_field, key = SHEETS[sheet]
        try:
            day = parse_date(raw.get(date_field))
        except ValueError:
            day = text(raw.get(date_field))
        identifier = normalize_inj(raw.get(key))[0] if key == "ИНЖ" else text(raw.get(key))
        result = (identifier, day)
        if sheet == "Отёлы":
            result += (text(raw.get("Инв. № телёнка")),)
        return result
    return None


def validate_decisions(row_mappings, keep_missing):
    if row_mappings is not None and (not isinstance(row_mappings, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in row_mappings.items())):
        raise DataOperationError(400, "Сопоставления должны быть объектом строковых идентификаторов")
    if keep_missing is not None and (not isinstance(keep_missing, (list, tuple)) or any(not isinstance(v, str) for v in keep_missing)):
        raise DataOperationError(400, "Список сохранения истории должен содержать идентификаторы строк")


def match_rows(db, incoming, row_mappings=None, keep_missing=None):
    validate_decisions(row_mappings, keep_missing)
    existing = {record["id"]: record for record in rows(db, "SELECT * FROM source_bindings")}
    new_rows = {f"{sheet}!{row}": dict(source_sheet=sheet, source_row=row, raw=json.loads(canonical(raw)))
                for sheet, sheet_rows in incoming.items() for row, raw in sheet_rows}
    matched, used_old, used_new = {}, set(), set()
    conflicts = []
    for new_key, source_id in (row_mappings or {}).items():
        if new_key not in new_rows or source_id not in existing or source_id in used_old:
            raise DataOperationError(400, "Недействительное или повторное явное сопоставление строки")
        if new_rows[new_key]["source_sheet"] != existing[source_id]["source_sheet"]:
            raise DataOperationError(400, "Нельзя сопоставить строки разных листов")
        matched[new_key] = (source_id, "explicit")
        used_new.add(new_key); used_old.add(source_id)
    for mode in ("contents", "business_key"):
        old_index, new_index = defaultdict(list), defaultdict(list)
        for source_id, old in existing.items():
            if source_id not in used_old:
                key = old["current_hash"] if mode == "contents" else business_key(old["source_sheet"], json.loads(old["current_json"]))
                old_index[(old["source_sheet"], canonical(key))].append(source_id)
        for new_key, new in new_rows.items():
            if new_key not in used_new:
                key = digest(new["raw"]) if mode == "contents" else business_key(new["source_sheet"], new["raw"])
                new_index[(new["source_sheet"], canonical(key))].append(new_key)
        for key in old_index.keys() & new_index.keys():
            old_ids, new_ids = old_index[key], new_index[key]
            if mode == "business_key" and (len(old_ids) != 1 or len(new_ids) != 1):
                continue
            if mode == "contents" and len(old_ids) != len(new_ids) and (len(old_ids) > 1 or len(new_ids) > 1):
                conflicts.append({"code": "duplicate_count_changed", "message": "Изменилось количество одинаковых строк; нужно явное сопоставление", "source_sheet": key[0], "old_sources": old_ids, "new_rows": new_ids})
                continue
            # Pairing indistinguishable copies preserves their count; no merge.
            for source_id, new_key in zip(sorted(old_ids, key=lambda i: existing[i]["source_row"]), sorted(new_ids, key=lambda i: new_rows[i]["source_row"])):
                matched[new_key] = (source_id, mode)
                used_old.add(source_id); used_new.add(new_key)
    actions = []
    for new_key, new in new_rows.items():
        if new_key in matched:
            source_id, method = matched[new_key]
            old = existing[source_id]
            changed = old["current_hash"] != digest(new["raw"])
            relocated = old["source_row"] != new["source_row"] or not old["present_in_last_batch"]
            if not changed and not relocated:
                continue
            action = {**new, "source_record_id": source_id, "action": "update" if changed else "relocate", "match_reason": method, "before": json.loads(old["current_json"]), "expected_state": old["current_state"]}
            if changed and old["current_state"] != canonical(entity_state(db, old)):
                conflicts.append({"code": "manual_change", "message": "Запись уже изменена в приложении; импорт не перезапишет ручное исправление", "source_record_id": source_id, "source_sheet": new["source_sheet"], "source_row": new["source_row"]})
        else:
            action = {**new, "source_record_id": uuid.uuid4().hex, "action": "add", "match_reason": "new_row", "before": None}
        actions.append(action)
    acknowledged = set(keep_missing or [])
    if acknowledged - existing.keys():
        raise DataOperationError(400, "Неизвестные записи в списке сохранения отсутствующей истории")
    for source_id, old in existing.items():
        if source_id in used_old or not old["present_in_last_batch"]:
            continue
        action = {"source_record_id": source_id, "source_sheet": old["source_sheet"], "source_row": old["source_row"], "action": "keep_missing", "before": json.loads(old["current_json"]), "raw": None, "match_reason": "explicit_keep" if source_id in acknowledged else "missing"}
        actions.append(action)
        if source_id not in acknowledged:
            conflicts.append({"code": "missing_source_row", "message": "Строка исчезла или её ключ изменён. Сопоставьте её явно либо подтвердите сохранение прежней истории", "source_record_id": source_id, "source_sheet": old["source_sheet"], "source_row": old["source_row"]})
    return actions, conflicts


def make_context(db):
    context = Importer(db, {})
    context.animals = {row["id"]: row for row in rows(db, "SELECT * FROM animals")}
    for aid, animal in context.animals.items():
        if animal.get("inventory"):
            context.by_inventory[animal["inventory"]].add(aid)
        if animal.get("inj"):
            context.by_inj[animal["inj"]].add(aid)
        if animal.get("name"):
            context.by_name[animal["name"].casefold()].add(aid)
    for alias in rows(db, "SELECT * FROM animal_identifiers"):
        (context.by_inventory if alias["kind"] == "inventory" else context.by_inj)[alias["value"]].add(alias["animal_id"])
    for item in rows(db, "SELECT animal_id,MIN(event_date) AS day FROM events WHERE kind='exit' AND is_void=0 GROUP BY animal_id"):
        context.exit_dates[item["animal_id"]] = item["day"]
    context.bulls = {row["code"]: row for row in rows(db, "SELECT * FROM bulls")}
    return context


def save_entity_revision(db, table, row, actor, reason):
    version_table, entity_key = ("animal_versions", "animal_id") if table == "animals" else ("event_versions", "event_id")
    db.execute(f"INSERT OR IGNORE INTO {version_table}({entity_key},revision,snapshot_json,actor,reason,changed_at) VALUES(?,?,?,?,?,?)",
               (row["id"], row.get("revision", 1), canonical(row), actor, reason, stamp()))


def registry_values(raw):
    return dict(inventory=text(raw.get("Инв. №")), inj=normalize_inj(raw.get("ИНЖ"))[0], name=text(raw.get("Кличка")),
                sex=text(raw.get("Пол")), breed=normalize_breed(raw.get("Порода")), birth_date=parse_date(raw.get("Дата рождения")),
                arrival_date=parse_date(raw.get("Дата поступления")), mother=text(raw.get("Мать")), father=text(raw.get("Отец")),
                origin=text(raw.get("Происхождение")), foreign_identifier=text(raw.get("Номер страны происхождения")),
                source_group=text(raw.get("Группа")), status=text(raw.get("Статус")) or "неизвестно", note=text(raw.get("Примечание")))


def validate_event_change(db, aid, kind, day, payload, exclude_event=None):
    animal = one(db, "SELECT * FROM animals WHERE id=?", (aid,))
    if not animal:
        raise DataOperationError(404, "Животное не найдено")
    if not day:
        raise DataOperationError(400, "Нужна корректная дата события")
    validated_payload = dict(payload)
    if validated_payload.get("Дата УЗИ"):
        validated_payload["Дата УЗИ"] = parse_date(validated_payload["Дата УЗИ"])
    try:
        parse_event({"kind": kind, "event_date": day, "data": validated_payload}, animal)
    except DomainError as error:
        raise DataOperationError(error.status, error.message) from error
    for field in ("birth_date", "arrival_date"):
        if animal.get(field) and day < animal[field]:
            raise DataOperationError(409, "Событие раньше рождения или поступления животного")
    remaining = rows(db, "SELECT id,kind,event_date FROM events WHERE animal_id=? AND is_void=0 AND id!=?", (aid, exclude_event or -1))
    exits = [e for e in remaining if e["kind"] == "exit"]
    if any(day > e["event_date"] for e in exits) or (kind == "exit" and exits):
        raise DataOperationError(409, "Дата противоречит зарегистрированному выбытию")
    if kind == "exit" and any(e["event_date"] > day for e in remaining):
        raise DataOperationError(409, "После предлагаемого выбытия есть события; исправление требует сверки всей истории")
    identity = event_identity(aid, kind, day, payload)
    for event in rows(db, "SELECT id,data_json,event_date,kind FROM events WHERE animal_id=? AND kind=? AND event_date=? AND is_void=0 AND id!=?", (aid, kind, day, exclude_event or -1)):
        if event_identity(aid, kind, day, event["data_json"]) == identity:
            raise DataOperationError(409, "Семантически такое событие уже существует; автоматическое объединение запрещено", {"event_id": event["id"]})
    return identity


def process_record(db, action, actor, reason, batch_id):
    sheet, raw, source_row = action["source_sheet"], action["raw"], action["source_row"]
    old = one(db, "SELECT * FROM source_bindings WHERE id=?", (action["source_record_id"],))
    binding = dict(old) if old else dict(id=action["source_record_id"], source_sheet=sheet, source_row=source_row,
        result="description", animal_id=None, event_id=None, quarantine_id=None, version=0, current_state=None)
    context = make_context(db)
    if sheet == "Описание":
        binding["result"] = "description"
    elif sheet == "Быки":
        code = text(raw.get("Код"))
        if not code:
            raise DataOperationError(400, "Код быка отсутствует")
        existing = one(db, "SELECT * FROM bulls WHERE code=?", (code,))
        if existing and not old:
            raise DataOperationError(409, "Новый источник повторяет существующий код быка")
        if old and text(json.loads(old["current_json"]).get("Код")) != code:
            raise DataOperationError(409, "Смена кода быка требует отдельного исправления ссылок")
        db.execute("INSERT INTO bulls(code,name,breed,supplier,country) VALUES(?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET name=excluded.name,breed=excluded.breed,supplier=excluded.supplier,country=excluded.country",
                   (code, text(raw.get("Кличка")), normalize_breed(raw.get("Порода")), text(raw.get("Поставщик")), text(raw.get("Страна"))))
        binding["result"] = "bull"
    elif sheet == "Реестр":
        values = registry_values(raw)
        if not values["inj"] and not values["inventory"]:
            raise DataOperationError(400, "У животного отсутствуют оба идентификатора")
        aid = binding.get("animal_id")
        duplicate = {a for a in context.by_inj.get(values["inj"], set()) if a != aid} if values["inj"] else set()
        if duplicate:
            raise DataOperationError(409, "ИНЖ уже принадлежит другому паспорту; объединение требует отдельного решения")
        if aid:
            if db.execute("SELECT COUNT(*) FROM source_bindings WHERE source_sheet='Реестр' AND animal_id=?", (aid,)).fetchone()[0] > 1:
                raise DataOperationError(409, "У паспорта несколько исходных строк. Исправьте его явно в приложении и сверяйте источники отдельно")
            animal = one(db, "SELECT * FROM animals WHERE id=?", (aid,))
            save_entity_revision(db, "animals", animal, actor, reason)
            sets = ",".join(key + "=?" for key in values)
            db.execute(f"UPDATE animals SET {sets},revision=revision+1,updated_at=? WHERE id=?", (*values.values(), stamp(), aid))
        else:
            values["source_row"] = source_row
            aid = context.add_animal(values, sheet, source_row)
        context.add_alias(aid, "inventory", values.get("inventory"), sheet, source_row)
        context.add_alias(aid, "inj", values.get("inj"), sheet, source_row)
        binding.update(result="animal", animal_id=aid)
        db.execute("UPDATE animals SET source_record_id=?,source_batch_id=? WHERE id=?", (binding["id"], batch_id, aid))
    elif sheet in SHEETS:
        kind, date_field, key = SHEETS[sheet]
        day = parse_date(raw.get(date_field))
        if not day:
            raise DataOperationError(400, "Отсутствует дата события")
        aid, resolution_error = context.resolve(raw.get(key), day, sheet, source_row, raw.get("ИНЖ") if kind == "exit" else None)
        if resolution_error:
            if old and old.get("event_id"):
                raise DataOperationError(409, "Исправление делает существующее событие неоднозначным: " + resolution_error)
            if old and old.get("quarantine_id"):
                db.execute("UPDATE quarantine SET status='superseded',resolution_note=?,resolved_by=?,resolved_at=?,revision=revision+1 WHERE id=?", (reason, actor, stamp(), old["quarantine_id"]))
            cursor = db.execute("INSERT INTO quarantine(source_sheet,source_row,reason,raw_json) VALUES(?,?,?,?)", (sheet, source_row, resolution_error, canonical(raw)))
            binding.update(result="quarantine", quarantine_id=cursor.lastrowid, animal_id=None, event_id=None)
        else:
            payload = dict(raw)
            payload["_normalized"] = context.normalized_event(kind, raw, sheet, source_row, aid)
            eid = binding.get("event_id")
            identity = validate_event_change(db, aid, kind, day, payload, eid)
            if eid:
                event = one(db, "SELECT * FROM events WHERE id=?", (eid,))
                save_entity_revision(db, "events", event, actor, reason)
                db.execute("UPDATE events SET animal_id=?,kind=?,event_date=?,data_json=?,source_sheet=?,source_row=?,event_identity=?,source_batch_id=?,source_record_id=?,revision=revision+1,updated_at=? WHERE id=?",
                           (aid, kind, day, canonical(payload), sheet, source_row, identity, batch_id, binding["id"], stamp(), eid))
            else:
                cursor = db.execute("INSERT INTO events(animal_id,kind,event_date,data_json,source_sheet,source_row,created_by,created_at,event_identity,source_batch_id,source_record_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                    (aid, kind, day, canonical(payload), sheet, source_row, actor, stamp(), identity, batch_id, binding["id"]))
                eid = cursor.lastrowid
            if old and old.get("quarantine_id"):
                db.execute("UPDATE quarantine SET status='resolved',resolved_animal_id=?,resolution_note=?,resolved_by=?,resolved_at=?,revision=revision+1 WHERE id=?", (aid, reason, actor, stamp(), old["quarantine_id"]))
            binding.update(result="event", animal_id=aid, event_id=eid, quarantine_id=None)
    else:
        raise DataOperationError(400, "Неизвестный лист требует отдельного сопоставления: " + sheet)
    binding.update(source_row=source_row, current_json=canonical(raw), current_hash=digest(raw),
                   version=binding["version"] + 1, batch_id=batch_id, present_in_last_batch=1)
    db.execute("""INSERT INTO source_bindings(id,source_sheet,source_row,current_json,current_hash,result,animal_id,event_id,quarantine_id,current_state,version,batch_id,present_in_last_batch)
      VALUES(:id,:source_sheet,:source_row,:current_json,:current_hash,:result,:animal_id,:event_id,:quarantine_id,:current_state,:version,:batch_id,:present_in_last_batch)
      ON CONFLICT(id) DO UPDATE SET source_row=excluded.source_row,current_json=excluded.current_json,current_hash=excluded.current_hash,
      result=excluded.result,animal_id=excluded.animal_id,event_id=excluded.event_id,quarantine_id=excluded.quarantine_id,
      version=excluded.version,batch_id=excluded.batch_id,present_in_last_batch=1""", binding)
    return binding


def apply_actions(db, actions, actor, reason, batch_id):
    affected, changed_registry, exit_reassigned, versions, outcomes = set(), set(), set(), [], []
    order = {"Быки": 0, "Реестр": 1, "Описание": 2}
    for action in sorted(actions, key=lambda a: (order.get(a["source_sheet"], 3), a["source_sheet"], a["source_row"])):
        if action["action"] in {"relocate", "keep_missing"}:
            binding = one(db, "SELECT * FROM source_bindings WHERE id=?", (action["source_record_id"],))
            binding["version"] += 1; binding["batch_id"] = batch_id
            binding["present_in_last_batch"] = int(action["action"] != "keep_missing")
            if action["action"] == "relocate":
                binding["source_row"] = action["source_row"]
            db.execute("UPDATE source_bindings SET source_row=?,version=?,batch_id=?,present_in_last_batch=? WHERE id=?", (binding["source_row"], binding["version"], batch_id, binding["present_in_last_batch"], binding["id"]))
            if binding.get("event_id") and action["action"] == "relocate":
                db.execute("UPDATE events SET source_row=?,source_batch_id=? WHERE id=?", (binding["source_row"], batch_id, binding["event_id"]))
        else:
            previous = one(db, "SELECT s.animal_id,e.kind FROM source_bindings s LEFT JOIN events e ON e.id=s.event_id WHERE s.id=?", (action["source_record_id"],))
            if previous and previous["animal_id"]:
                affected.add(previous["animal_id"])
            binding = process_record(db, action, actor, reason, batch_id)
            if previous and previous["kind"] == "exit" and previous["animal_id"] != binding.get("animal_id"):
                exit_reassigned.add(previous["animal_id"])
            if binding.get("animal_id"):
                affected.add(binding["animal_id"])
                if action["source_sheet"] == "Реестр":
                    changed_registry.add(binding["animal_id"])
        versions.append((binding, action["action"]))
        outcomes.append({"source_record_id": binding["id"], "result": binding["result"], "animal_id": binding.get("animal_id"), "event_id": binding.get("event_id"), "quarantine_id": binding.get("quarantine_id")})
    context = make_context(db)
    if changed_registry:
        context.link_parentage(changed_registry)
    for aid in affected:
        animal = one(db, "SELECT * FROM animals WHERE id=?", (aid,))
        if aid in changed_registry:
            if animal.get("mother") and not animal.get("mother_animal_id"):
                raise DataOperationError(409, "Материнская ссылка не подтверждается однозначно; уточните происхождение")
            if animal.get("father") and not animal.get("father_bull_code"):
                raise DataOperationError(409, "Отец отсутствует в справочнике или неоднозначен")
        active_events = rows(db, "SELECT kind,event_date FROM events WHERE animal_id=? AND is_void=0", (aid,))
        for event in active_events:
            if any(animal.get(field) and event["event_date"] < animal[field] for field in ("birth_date", "arrival_date")):
                raise DataOperationError(409, "Исправление даты рождения/поступления противоречит существующим событиям")
        exits = [e["event_date"] for e in active_events if e["kind"] == "exit"]
        if exits and any(e["event_date"] > min(exits) for e in active_events):
            raise DataOperationError(409, "История содержит событие после выбытия")
        if exits:
            db.execute("UPDATE animals SET status='выбыл' WHERE id=?", (aid,))
        elif aid in exit_reassigned and animal.get("status") == "выбыл":
            original = one(db, "SELECT current_json FROM source_bindings WHERE source_sheet='Реестр' AND animal_id=? ORDER BY source_row LIMIT 1", (aid,))
            status = text(json.loads(original["current_json"]).get("Статус")) if original else "неизвестно"
            db.execute("UPDATE animals SET status=? WHERE id=?", (status or "неизвестно", aid))
        previous_factory = db.row_factory
        try:
            db.row_factory = sqlite3.Row
            validate_history(db, aid)
            validate_inventory_period(db, aid)
        except DomainError as error:
            raise DataOperationError(error.status, error.message) from error
        finally:
            db.row_factory = previous_factory
    for binding, action in versions:
        record_version(db, binding, action, actor, reason, batch_id)
    return outcomes


def _clone(db):
    stage = sqlite3.connect(":memory:")
    mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    if hasattr(db, "serialize") and mode.lower() != "wal":
        stage.deserialize(db.serialize())
    else:
        # Python 3.10 has no serialize(). A WAL image also contains a WAL-mode
        # header unsuitable for deserialize() into a memory database. SQL dump
        # reads this connection's exact snapshot, including pending provenance,
        # without committing it or waiting on its own writer transaction.
        try:
            for statement in db.iterdump():
                stage.execute(statement)
        except BaseException:
            stage.close()
            raise
    stage.execute("PRAGMA foreign_keys=ON")
    return stage


def _prepare_plan(db, incoming, source_file, source_hash, actor, row_mappings=None, keep_missing=None):
    actions, conflicts = match_rows(db, incoming, row_mappings, keep_missing)
    plan_id = uuid.uuid4().hex
    outcomes = []
    if not conflicts and actions:
        with closing(_clone(db)) as stage:
            try:
                with atomic(stage):
                    outcomes = apply_actions(stage, actions, actor, "Предварительная проверка", "preview-" + plan_id)
                    violations = stage.execute("PRAGMA foreign_key_check").fetchall()
                    if violations:
                        raise DataOperationError(409, "Предлагаемые изменения нарушают связи")
            except (DataOperationError, ValueError, sqlite3.Error) as error:
                conflicts.append({"code": "validation_failed", "message": str(error), "details": getattr(error, "details", None)})
    result = dict(plan_id=plan_id, expected_revision=current_revision(db), source_file=source_file,
                  source_sha256=source_hash, counts=dict(Counter(a["action"] for a in actions)),
                  changes=[{k: v for k, v in action.items() if k != "expected_state"} for action in actions],
                  outcomes=outcomes, conflicts=conflicts, can_apply=not conflicts,
                  unchanged_rows=sum(len(v) for v in incoming.values()) - sum(a["action"] != "keep_missing" for a in actions))
    # Full rows are needed only to remap an unresolved plan. Approved ordinary
    # changes already carry their exact before/after values in actions.
    payload = dict(incoming=incoming if conflicts else {}, actions=actions, row_mappings=row_mappings or {}, keep_missing=keep_missing or [])
    db.execute("INSERT INTO import_plans(id,expected_revision,fingerprint,source_file,source_sha256,payload_json,summary_json,actor,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
               (plan_id, result["expected_revision"], fingerprint(db), source_file, source_hash, canonical(payload), canonical(result), actor, stamp()))
    audit(db, actor, "Предварительный просмотр импорта", {"plan_id": plan_id, "counts": result["counts"], "conflicts": len(conflicts)})
    return result


def preview_import(db, workbook_path, actor, row_mappings=None, keep_missing=None):
    ensure_data_ops_schema(db)
    with atomic(db):
        bootstrap_sources(db)
    path = Path(workbook_path)
    incoming = read_workbook(path)
    with atomic(db):
        return _prepare_plan(db, incoming, path.name, hashlib.sha256(path.read_bytes()).hexdigest(), actor, row_mappings, keep_missing)


def remap_import_plan(db, plan_id, actor, reason, row_mappings=None, keep_missing=None):
    require_reason(reason)
    require_plan_id(plan_id)
    validate_decisions(row_mappings, keep_missing)
    ensure_data_ops_schema(db)
    with atomic(db):
        plan = one(db, "SELECT * FROM import_plans WHERE id=? AND status='pending'", (plan_id,))
        if not plan:
            raise DataOperationError(404, "План не найден или уже применён")
        if fingerprint(db) != plan["fingerprint"] or current_revision(db) != plan["expected_revision"]:
            raise DataOperationError(409, "Данные изменились; создайте новый предварительный просмотр")
        payload = json.loads(plan["payload_json"])
        if not payload.get("incoming"):
            raise DataOperationError(409, "План уже однозначен; для другого сопоставления загрузите источник снова")
        mappings = {**payload.get("row_mappings", {}), **(row_mappings or {})}
        kept = sorted(set(payload.get("keep_missing", [])) | set(keep_missing or []))
        result = _prepare_plan(db, payload["incoming"], plan["source_file"], plan["source_sha256"], actor, mappings, kept)
        db.execute("UPDATE import_plans SET status='superseded' WHERE id=?", (plan_id,))
        audit(db, actor, "Уточнение плана импорта", {"old_plan": plan_id, "new_plan": result["plan_id"], "reason": reason, "mappings": mappings, "keep_missing": kept})
        return result


def apply_import(db, plan_id, expected_revision, actor, reason, row_mappings=None, keep_missing=None):
    reason = require_reason(reason)
    require_plan_id(plan_id)
    ensure_data_ops_schema(db)
    if row_mappings or keep_missing:
        result = remap_import_plan(db, plan_id, actor, reason, row_mappings, keep_missing)
        return {**result, "requires_confirmation": True, "applied": False}
    with atomic(db):
        plan = one(db, "SELECT * FROM import_plans WHERE id=?", (plan_id,))
        if not plan:
            raise DataOperationError(404, "План импорта не найден")
        if plan["status"] == "applied":
            return {**json.loads(plan["applied_report"]), "already_applied": True}
        if plan["status"] != "pending":
            raise DataOperationError(409, "Этот план заменён более новым")
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision != plan["expected_revision"] or current_revision(db) != plan["expected_revision"] or fingerprint(db) != plan["fingerprint"]:
            raise DataOperationError(409, "План устарел: рабочие данные изменились. Повторите предварительную проверку")
        summary = json.loads(plan["summary_json"])
        if not summary["can_apply"]:
            raise DataOperationError(409, "План содержит неразрешённые противоречия", summary["conflicts"])
        payload = json.loads(plan["payload_json"])
        batch_id = "import-" + plan_id
        db.execute("INSERT INTO import_batches VALUES(?,?,?,?,?,?,?)", (batch_id, plan["source_file"], plan["source_sha256"], actor, reason, stamp(), None))
        outcomes = apply_actions(db, payload["actions"], actor, reason, batch_id)
        revision = bump_data_revision(db) if payload["actions"] else current_revision(db)
        result = dict(applied=True, plan_id=plan_id, batch_id=batch_id, revision=revision, counts=summary["counts"], outcomes=outcomes, already_applied=False)
        db.execute("UPDATE import_batches SET report_json=? WHERE id=?", (canonical(result), batch_id))
        db.execute("UPDATE import_plans SET status='applied',applied_report=? WHERE id=?", (canonical(result), plan_id))
        db.execute("INSERT OR REPLACE INTO import_meta VALUES('last_import_sha256',?)", (plan["source_sha256"],))
        audit(db, actor, "Применение плана импорта", {"plan_id": plan_id, "batch_id": batch_id, "counts": summary["counts"], "reason": reason, "revision": revision})
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise DataOperationError(409, "Нарушение связей: изменения отменены")
        return result


def resolve_quarantine(db, quarantine_id, animal_id, actor, reason, event_date=None, data=None, expected_revision=None):
    reason = require_reason(reason)
    require_positive_id(quarantine_id, "Строка карантина")
    require_positive_id(animal_id, "Паспорт")
    if event_date is not None and not isinstance(event_date, str):
        raise DataOperationError(400, "Дата события должна быть строкой")
    if data is not None and (not isinstance(data, dict) or any(not isinstance(k, str) or k.startswith("_") for k in data)):
        raise DataOperationError(400, "Исправления события должны быть объектом полей без служебных ключей")
    ensure_data_ops_schema(db)
    with atomic(db):
        bootstrap_sources(db)
        item = one(db, "SELECT * FROM quarantine WHERE id=?", (int(quarantine_id),))
        if not item:
            raise DataOperationError(404, "Строка карантина не найдена")
        binding = one(db, "SELECT * FROM source_bindings WHERE quarantine_id=?", (item["id"],))
        if item["status"] == "resolved":
            version = one(db, "SELECT event_id FROM source_versions WHERE action='resolve_quarantine' AND source_sheet=? AND source_row=? ORDER BY id DESC LIMIT 1", (item["source_sheet"], item["source_row"]))
            if item["resolved_animal_id"] != int(animal_id):
                raise DataOperationError(409, "Строка уже связана с другим животным")
            resolved_eid = binding.get("event_id") if binding else version["event_id"] if version else None
            if data or event_date:
                existing = one(db, "SELECT * FROM events WHERE id=?", (resolved_eid,))
                if existing:
                    requested = json.loads(item["raw_json"]); requested.update(data or {})
                    date_key = SHEETS[item["source_sheet"]][1]
                    requested_day = parse_date(event_date or requested.get(date_key))
                    if event_identity(int(animal_id), existing["kind"], requested_day, requested) != event_identity(int(animal_id), existing["kind"], existing["event_date"], existing["data_json"]):
                        raise DataOperationError(409, "Сопоставление уже завершено; изменяйте созданное событие с проверкой его версии")
            return dict(quarantine_id=item["id"], animal_id=int(animal_id), event_id=resolved_eid, status="resolved", revision=current_revision(db), already_resolved=True)
        if item["status"] != "open":
            raise DataOperationError(409, "Эта исходная строка уже заменена последующей версией")
        if expected_revision is not None and (isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision != item["revision"]):
            raise DataOperationError(409, "Строка карантина была изменена; обновите её")
        if item["source_sheet"] not in SHEETS:
            raise DataOperationError(400, "Для этой строки требуется исправление источника через план импорта")
        raw = json.loads(item["raw_json"])
        if data is not None:
            raw.update(data)
        kind, date_field, _ = SHEETS[item["source_sheet"]]
        day = parse_date(event_date or raw.get(date_field))
        raw[date_field] = day
        aid = int(animal_id)
        context = make_context(db)
        if aid not in context.animals:
            raise DataOperationError(404, "Выбранный паспорт не найден")
        payload = {**raw, "_normalized": context.normalized_event(kind, raw, item["source_sheet"], item["source_row"], aid)}
        identity = validate_event_change(db, aid, kind, day, payload)
        source_id = binding["id"] if binding else uuid.uuid4().hex
        batch_id = "resolution-" + uuid.uuid4().hex
        db.execute("INSERT INTO import_batches VALUES(?,?,?,?,?,?,?)", (batch_id, "Ручное сопоставление карантина", "manual", actor, reason, stamp(), None))
        cursor = db.execute("INSERT INTO events(animal_id,kind,event_date,data_json,source_sheet,source_row,created_by,created_at,event_identity,source_batch_id,source_record_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (aid, kind, day, canonical(payload), item["source_sheet"], item["source_row"], actor, stamp(), identity, batch_id, source_id))
        eid = cursor.lastrowid
        db.execute("UPDATE quarantine SET status='resolved',resolved_animal_id=?,resolution_note=?,resolved_by=?,resolved_at=?,revision=revision+1 WHERE id=?", (aid, reason, actor, stamp(), item["id"]))
        if not binding:
            binding = dict(id=source_id, source_sheet=item["source_sheet"], source_row=item["source_row"], current_json=canonical(raw), current_hash=digest(raw), result="quarantine", animal_id=None, event_id=None, quarantine_id=item["id"], current_state=None, version=0, batch_id=batch_id, present_in_last_batch=1)
            db.execute("INSERT INTO source_bindings VALUES(:id,:source_sheet,:source_row,:current_json,:current_hash,:result,:animal_id,:event_id,:quarantine_id,:current_state,:version,:batch_id,:present_in_last_batch)", binding)
        binding.update(result="event", animal_id=aid, event_id=eid, version=binding["version"]+1, batch_id=batch_id)
        # Keep current_json equal to the source, so an unchanged reimport does not
        # undo the reviewed linkage. The accepted event is recorded in snapshot.
        db.execute("UPDATE source_bindings SET result='event',animal_id=?,event_id=?,version=?,batch_id=? WHERE id=?", (aid, eid, binding["version"], batch_id, source_id))
        record_version(db, binding, "resolve_quarantine", actor, reason, batch_id)
        if kind == "exit":
            db.execute("UPDATE animals SET status='выбыл' WHERE id=?", (aid,))
        revision = bump_data_revision(db)
        result = dict(quarantine_id=item["id"], animal_id=aid, event_id=eid, status="resolved", revision=revision, already_resolved=False)
        audit(db, actor, "Разрешение карантина", {**result, "reason": reason, "original_preserved": True})
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--actor", default="CLI оператор")
    sub = parser.add_subparsers(dest="operation", required=True)
    preview = sub.add_parser("preview")
    preview.add_argument("workbook", type=Path)
    preview.add_argument("--mapping-file", type=Path, help="JSON с row_mappings и keep_missing; только явные решения")
    apply = sub.add_parser("apply")
    apply.add_argument("plan_id"); apply.add_argument("--revision", type=int, required=True)
    apply.add_argument("--reason", required=True); apply.add_argument("--confirm", action="store_true", required=True)
    resolve = sub.add_parser("resolve")
    resolve.add_argument("quarantine_id", type=int); resolve.add_argument("animal_id", type=int)
    resolve.add_argument("--reason", required=True); resolve.add_argument("--revision", type=int)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if args.operation == "preview":
                choices = json.loads(args.mapping_file.read_text(encoding="utf-8")) if args.mapping_file else {}
                result = preview_import(db, args.workbook, args.actor, **choices)
            elif args.operation == "apply":
                result = apply_import(db, args.plan_id, args.revision, args.actor, args.reason)
            else:
                result = resolve_quarantine(db, args.quarantine_id, args.animal_id, args.actor, args.reason, expected_revision=args.revision)
            db.commit()
        except (DataOperationError, ValueError, sqlite3.Error) as error:
            db.rollback()
            parser.exit(1, str(error) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
