"""Additive, data-preserving migrations shared by import and application code."""
from __future__ import annotations
import hashlib
import json
import sqlite3
from datetime import datetime

EVENT_FIELDS = {
    'insemination': ['Бык','Семя с заданным полом','Техник','Как выявили готовность','Дата УЗИ','Результат УЗИ'],
    'calving': ['№ лактации','Ход отёла','Пол телёнка','Вес телёнка, кг','Инв. № телёнка','Примечание'],
    'milk': ['Milk (kg)','Fat (%)','Protein (%)','SCC (x1000/ml)','DIM'],
    'treatment': ['Диагноз','Препарат','Доза','Способ введения','Курс, дн.','Ожидание по молоку, дн.','Ветврач'],
    'vaccination': ['Мероприятие','Препарат / метод','Серия','Результат'],
    'movement': ['Откуда','Куда','Основание'],
    'exit': ['Вид выбытия','Причина','Живой вес, кг','Акт №'],
}
NUMERIC_FIELDS = {'№ лактации','Вес телёнка, кг','Milk (kg)','Fat (%)','Protein (%)','SCC (x1000/ml)','DIM','Курс, дн.','Ожидание по молоку, дн.','Живой вес, кг'}


def event_identity(animal_id, kind, event_date, data):
    """Compare domain fields, not import coordinates or opaque source formatting."""
    if isinstance(data, str):
        data = json.loads(data)
    values = {}
    for key in EVENT_FIELDS.get(kind, []):
        value = data.get(key)
        if value in (None, ''):
            continue
        if key in NUMERIC_FIELDS:
            try:
                value = float(str(value).replace(',', '.').replace(' ', ''))
            except (TypeError, ValueError):
                pass
        elif isinstance(value, str):
            value = value.strip()
            if key == 'Дата УЗИ':
                for fmt in ('%Y-%m-%d','%Y-%m-%dT%H:%M:%S','%Y-%m-%d %H:%M:%S','%d.%m.%Y'):
                    try:
                        value = datetime.strptime(value,fmt).date().isoformat()
                        break
                    except ValueError:
                        continue
        values[key] = value
    payload = json.dumps([int(animal_id),kind,event_date,values],ensure_ascii=False,sort_keys=True,separators=(',',':'))
    return hashlib.sha256(payload.encode()).hexdigest()


def _columns(db, table, definitions):
    existing = {row[1] for row in db.execute('PRAGMA table_info('+table+')')}
    if not existing:
        return
    for name, definition in definitions.items():
        if name not in existing:
            db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')


def ensure_schema(db):
    """No source rows are removed/replaced; old revisions remain addressable."""
    _columns(db,'animals',{
        'foreign_identifier':'TEXT','mother_animal_id':'INTEGER REFERENCES animals(id)',
        'father_bull_code':'TEXT REFERENCES bulls(code)','revision':'INTEGER NOT NULL DEFAULT 1',
        'source_batch_id':'TEXT','source_record_id':'TEXT','created_by':'TEXT','updated_at':'TEXT'})
    _columns(db,'events',{
        'revision':'INTEGER NOT NULL DEFAULT 1','is_void':'INTEGER NOT NULL DEFAULT 0',
        'updated_at':'TEXT','event_identity':'TEXT','source_batch_id':'TEXT','source_record_id':'TEXT',
        'child_animal_id':'INTEGER REFERENCES animals(id)'})
    _columns(db,'quarantine',{
        'status':"TEXT NOT NULL DEFAULT 'open'",'resolved_animal_id':'INTEGER REFERENCES animals(id)',
        'resolution_note':'TEXT','resolved_by':'TEXT','resolved_at':'TEXT','revision':'INTEGER NOT NULL DEFAULT 1'})
    _columns(db,'quality_issues',{'status':"TEXT NOT NULL DEFAULT 'open'",'revision':'INTEGER NOT NULL DEFAULT 1',
                               'resolved_by':'TEXT','resolved_at':'TEXT','resolution_note':'TEXT'})
    migration_sql='''
    CREATE TABLE IF NOT EXISTS bulls(code TEXT PRIMARY KEY,name TEXT,breed TEXT,supplier TEXT,country TEXT);
    CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,timestamp TEXT,actor TEXT,action TEXT,details TEXT);
    CREATE TABLE IF NOT EXISTS treatment_reviews(
      event_id INTEGER NOT NULL REFERENCES events(id),reviewed_revision INTEGER NOT NULL,
      reviewed_by TEXT NOT NULL,note TEXT NOT NULL,reviewed_at TEXT NOT NULL,
      PRIMARY KEY(event_id,reviewed_revision));
    CREATE TABLE IF NOT EXISTS event_versions(
      id INTEGER PRIMARY KEY,event_id INTEGER NOT NULL REFERENCES events(id),revision INTEGER NOT NULL,
      snapshot_json TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,changed_at TEXT NOT NULL,
      UNIQUE(event_id,revision));
    CREATE TABLE IF NOT EXISTS animal_versions(
      id INTEGER PRIMARY KEY,animal_id INTEGER NOT NULL REFERENCES animals(id),revision INTEGER NOT NULL,
      snapshot_json TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,changed_at TEXT NOT NULL,
      UNIQUE(animal_id,revision));
    CREATE INDEX IF NOT EXISTS idx_live_events_animal ON events(animal_id,is_void,event_date,id);
    CREATE INDEX IF NOT EXISTS idx_live_events_kind ON events(kind,is_void,event_date,animal_id);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_event_identity_active ON events(event_identity) WHERE is_void=0 AND event_identity IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_animals_mother ON animals(mother_animal_id);
    CREATE INDEX IF NOT EXISTS idx_quality_open ON quality_issues(animal_id,status,severity);
    CREATE INDEX IF NOT EXISTS idx_quarantine_status ON quarantine(status,source_sheet,id);
    CREATE INDEX IF NOT EXISTS idx_animals_status ON animals(status,id);
    '''
    for statement in migration_sql.split(';'):
        if statement.strip(): db.execute(statement)
    db.execute("INSERT OR IGNORE INTO import_meta(key,value) VALUES('data_revision','0')")
    db.execute("INSERT OR REPLACE INTO import_meta(key,value) VALUES('app_schema_version','2')")


def bump_data_revision(db):
    db.execute("INSERT OR IGNORE INTO import_meta(key,value) VALUES('data_revision','0')")
    db.execute("UPDATE import_meta SET value=CAST(COALESCE(value,'0') AS INTEGER)+1 WHERE key='data_revision'")
    return int(db.execute("SELECT value FROM import_meta WHERE key='data_revision'").fetchone()[0])
