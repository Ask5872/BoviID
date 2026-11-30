"""Digital cattle passport. Local, dependency-free HTTP API and SQLite storage.

Run: python app.py. XLSX import is the only component requiring openpyxl.
This is a hackathon prototype: bind to loopback, replace demo identity for a pilot.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import math
import mimetypes
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import domain
from schema import ensure_schema

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / 'data' / 'passport.db'
DB_OVERRIDE = ContextVar('boviid_database_override', default=None)
ROLES = {'zootechnician': 'Зоотехник', 'vet': 'Ветврач',
         'operator': 'Оператор', 'manager': 'Руководитель'}
ALL_KINDS = ['insemination', 'calving', 'milk', 'treatment', 'vaccination', 'movement', 'exit']
LABELS = dict(zip(ALL_KINDS, ['Осеменение', 'Отёл', 'Контрольная дойка', 'Лечение',
                            'Ветмероприятие', 'Перемещение', 'Выбытие']))
READ = {'manager': ALL_KINDS, 'zootechnician': ['insemination', 'calving', 'milk', 'movement', 'exit'],
        'vet': ALL_KINDS, 'operator': ['milk', 'movement']}
WRITE = {'manager': [], 'zootechnician': ['insemination', 'calving', 'movement', 'exit'],
         'vet': ['treatment', 'vaccination'], 'operator': ['milk']}
SOURCE_KINDS = {'Осеменения': 'insemination', 'Отёлы': 'calving', 'Контрольные дойки': 'milk',
                'Ветжурнал': 'treatment', 'Ветмероприятия': 'vaccination', 'Перемещения': 'movement', 'Выбытие': 'exit'}
USERS = {'zootech': ('Зоотехник', 'zootechnician'), 'vet': ('Ветврач', 'vet'),
         'operator': ('Оператор доения', 'operator'), 'manager': ('Руководитель', 'manager')}
GROUP_ALIASES = {'дойная гр. 1': 'Дойное 1', 'дойн.1': 'Дойное 1', 'дойная гр. 2': 'Дойное 2',
                 'сухостойные': 'Сухостой', 'тёлки 6-12 мес.': 'Тёлки 6-12 мес',
                 'телки 6-12 мес': 'Тёлки 6-12 мес'}
MAX_BODY = 12 * 1024 * 1024
LOGIN_ATTEMPTS = {}
LOGIN_LOCK = threading.Lock()


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


@contextmanager
def connect():
    db = sqlite3.connect(DB_OVERRIDE.get() or DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        with db:
            yield db
    finally:
        db.close()


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'), sort_keys=True, allow_nan=False)


def unpack(value, fallback=None):
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return fallback if fallback is not None else value


def number(value):
    if value in (None, ''):
        return None
    try:
        x = float(str(value).replace(',', '.').replace(' ', ''))
        return x if math.isfinite(x) else None
    except (ValueError, TypeError):
        return None


def init_app(password=None, create_demo_users=True):
    """Prepare local identities; deployment credentials never live in source code.

    The public guest server supplies an unadvertised random password and disables
    password login entirely. Local authenticated runs require an explicit secret.
    """
    password = password or os.environ.get('BOVIID_LOCAL_PASSWORD')
    if create_demo_users and not password:
        raise SystemExit('Для локального входа задайте BOVIID_LOCAL_PASSWORD; публичная демоверсия запускается через public_server.py.')
    if not (DB_OVERRIDE.get() or DB_PATH).exists():
        raise SystemExit('Нет базы данных. Выполните: python import_data.py "путь/к/данным.xlsx" --db data/passport.db')
    with connect() as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
        CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY,name TEXT,role TEXT,salt TEXT,password_hash TEXT);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,username TEXT,expires REAL);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,timestamp TEXT,actor TEXT,action TEXT,details TEXT);
        CREATE INDEX IF NOT EXISTS ix_events_animal_date ON events(animal_id,event_date,id);
        CREATE INDEX IF NOT EXISTS ix_events_kind_date ON events(kind,event_date);
        CREATE INDEX IF NOT EXISTS ix_animal_inventory ON animals(inventory);
        CREATE INDEX IF NOT EXISTS ix_animal_inj ON animals(inj);
        ''')
        ensure_schema(db)
        try:
            from data_ops import ensure_data_ops_schema
            ensure_data_ops_schema(db)
        except ImportError:
            pass
        for username, (name, role) in (USERS.items() if create_demo_users else []):
            salt = secrets.token_hex(16)
            digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 200_000).hex()
            db.execute('INSERT OR IGNORE INTO users(username,name,role,salt,password_hash) VALUES(?,?,?,?,?)', (username, name, role, salt, digest))


def audit(db, user, action, details):
    db.execute('INSERT INTO audit(timestamp,actor,action,details) VALUES(?,?,?,?)',
               (now(), user, action, encode(details)))


def meta(db):
    return domain.meta(db)


def group_name(value):
    value = str(value or '').strip()
    return GROUP_ALIASES.get(value.lower(), value) or 'Не указана'


def animal_dict(db,row,detailed=False):
    return domain.animal_dict(db,row,detailed)


def event_dict(r):
    x = dict(r)
    x['data'] = unpack(x.pop('data_json'), {})
    return x


ApiError = domain.DomainError


def validate_event(payload,animal):
    return domain.parse_event(payload,animal)


def build_tasks(db,role,status='pending',reference_date=None):
    return domain.build_tasks(db,role,status,reference_date)


def query_animals(db,query):
    return domain.query_animals(db,query)


class Handler(BaseHTTPRequestHandler):
    server_version = 'CattlePassport/1.0'

    def log_message(self, fmt, *args):
        logging.info('%s %s', self.address_string(), fmt % args)

    def reply(self, value, status=200, content_type='application/json; charset=utf-8', headers=None):
        if content_type.startswith('application/json'):
            value = encode(value)
        data = value.encode('utf-8') if isinstance(value, str) else value
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise ApiError(400, 'Некорректный размер запроса')
        if length < 0 or length > MAX_BODY:
            raise ApiError(413, 'Максимальный размер файла — 12 МБ')
        return self.rfile.read(length)

    def json_body(self):
        if not self.headers.get('Content-Type', '').startswith('application/json'):
            raise ApiError(415, 'Требуется application/json')
        try:
            obj = json.loads(self.body())
            if not isinstance(obj, dict):
                raise ValueError()
            return obj
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, 'Некорректный JSON')

    def user(self, db):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie', ''))
            token = cookie['passport_session'].value
        except (KeyError, ValueError):
            raise ApiError(401, 'Войдите в систему')
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        r = db.execute('SELECT u.username,u.name,u.role FROM sessions s JOIN users u ON u.username=s.username WHERE s.token_hash=? AND s.expires>?', (token_hash, time.time())).fetchone()
        if not r:
            raise ApiError(401, 'Сессия истекла. Войдите снова')
        return dict(r)

    def require(self, user, roles):
        if user['role'] not in roles:
            raise ApiError(403, 'Для вашей роли это действие недоступно')

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def check_origin(self):
        origin = self.headers.get('Origin')
        if origin and origin != 'http://' + self.headers.get('Host', ''):
            self.body()
            raise ApiError(403, 'Запрос с другого сайта запрещён')

    def dispatch(self, method):
        try:
            url = urlparse(self.path)
            self.path_only = url.path
            self.query = parse_qs(url.query)
            if method == 'POST':
                self.check_origin()
            if method == 'GET' and not url.path.startswith('/api/'):
                return self.static(url.path)
            if method == 'GET' and url.path == '/api/config':
                return self.reply({'public_demo':False,'storage':'server','storage_mode':'local',
                                   'personal_accounts':False,'session_hours':8,'roles':ROLES,
                                   'import_available':True})
            with connect() as db:
                if method == 'POST' and url.path == '/api/login':
                    return self.login(db)
                user = self.user(db)
                if method == 'POST':
                    return self.post(db, user, url.path)
                return self.get(db, user, url.path)
        except ApiError as e:
            self.reply({'error': e.message, 'details': getattr(e, 'details', None)}, e.status)
        except sqlite3.IntegrityError:
            self.reply({'error': 'Конфликт записи. Обновите данные и проверьте дубликаты или связи.'}, 409)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            logging.exception('Request failed')
            self.reply({'error': 'Не удалось обработать запрос. Подробности в журнале сервера.'}, 500)

    def static(self, path):
        if path == '/':
            file = ROOT / 'static' / 'index.html'
        elif path in ['/static/app.js', '/static/workflows.js', '/static/styles.css', '/favicon.ico']:
            file = ROOT / path.lstrip('/')
        else:
            raise ApiError(404, 'Страница не найдена')
        if not file.exists():
            raise ApiError(404, 'Файл не найден')
        return self.reply(file.read_bytes(), content_type=mimetypes.guess_type(file)[0] or 'application/octet-stream')

    def login(self, db):
        p = self.json_body()
        username = str(p.get('username', ''))[:100]
        key = (self.client_address[0], username)
        with LOGIN_LOCK:
            attempts = [t for t in LOGIN_ATTEMPTS.get(key, []) if t > time.time()-60]
            LOGIN_ATTEMPTS[key] = attempts
            if len(attempts) >= 10:
                raise ApiError(429, 'Слишком много попыток. Повторите через минуту')
        r = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        salt = bytes.fromhex(r['salt']) if r else b'unknown-demo-user'
        digest = hashlib.pbkdf2_hmac('sha256', str(p.get('password', '')).encode(), salt, 200_000).hex()
        if not r or not hmac.compare_digest(digest, r['password_hash']):
            with LOGIN_LOCK:
                LOGIN_ATTEMPTS[key].append(time.time())
            raise ApiError(401, 'Неверный логин или пароль')
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM sessions WHERE expires<?', (time.time(),))
        db.execute('INSERT INTO sessions VALUES(?,?,?)', (hashlib.sha256(token.encode()).hexdigest(), username, time.time()+8*3600))
        audit(db, username, 'Вход', {'role': r['role']})
        db.commit()
        self.reply({'user': {k:r[k] for k in ('username','name','role')}, 'roles': ROLES}, headers={'Set-Cookie': f'passport_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800'})

    def paginated(self, total, page_size=50):
        try:
            page = max(1, int(self.query.get('page', ['1'])[0]))
        except ValueError:
            raise ApiError(400, 'Некорректная страница')
        pages = max(1, math.ceil(total/page_size))
        page = min(page, pages)
        return page, pages, (page-1)*page_size

    def get(self,db,user,path):
        role=user['role']
        if path=='/api/session': return self.reply({'user':user,'roles':ROLES})
        if path=='/api/overview': return self.reply(self.overview(db,role))
        if path=='/api/animals': return self.reply(query_animals(db,self.query))
        if path=='/api/bulls': return self.reply({'items':[dict(r) for r in db.execute('SELECT * FROM bulls ORDER BY code')]})
        if path.startswith('/api/animals/'):
            parts=path.strip('/').split('/')
            if len(parts) not in (3,4) or not parts[2].isdigit(): raise ApiError(404,'Животное не найдено')
            aid=int(parts[2]); row=db.execute('SELECT * FROM animals WHERE id=?',(aid,)).fetchone()
            if not row: raise ApiError(404,'Животное не найдено')
            if len(parts)==4 and parts[3]=='provenance':
                items=[]
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_versions'").fetchone():
                    for item in db.execute('SELECT * FROM source_versions WHERE animal_id=? ORDER BY created_at DESC',(aid,)):
                        value=dict(item)
                        if SOURCE_KINDS.get(value.get('source_sheet')) in (None,*READ[role]): items.append(value)
                return self.reply({'items':items})
            animal=animal_dict(db,row,True)
            animal['quality']=[q for q in animal.get('quality',[]) if SOURCE_KINDS.get(q['source_sheet']) in (None,*READ[role])]
            all_events=[event_dict(r) for r in db.execute('SELECT * FROM events WHERE animal_id=? ORDER BY event_date DESC,id DESC',(aid,))]
            events=[e for e in all_events if e['kind'] in READ[role]]
            versions={}
            for item in db.execute('SELECT v.* FROM event_versions v JOIN events e ON e.id=v.event_id WHERE e.animal_id=? ORDER BY v.revision DESC',(aid,)):
                value=dict(item); value['snapshot']=unpack(value.pop('snapshot_json'),{})
                versions.setdefault(value['event_id'],[]).append(value)
            reviews={}
            for item in db.execute('SELECT r.* FROM treatment_reviews r JOIN events e ON e.id=r.event_id WHERE e.animal_id=? ORDER BY r.reviewed_revision DESC',(aid,)):
                value=dict(item); reviews.setdefault(value['event_id'],[]).append(value)
            for event in events:
                event['history']=versions.get(event['id'],[])
                if event['kind']=='treatment': event['reviews']=reviews.get(event['id'],[])
            lactations=self.lactations(all_events)
            if len(parts)==4 and parts[3]=='export': return self.reply(self.passport_html(animal,events,lactations,user),content_type='text/html; charset=utf-8')
            if len(parts)==4: raise ApiError(404,'Маршрут не найден')
            return self.reply({'animal':animal,'events':events,'lactations':lactations,'permissions':WRITE[role]})
        if path=='/api/tasks': return self.reply(build_tasks(db,role,self.query.get('status',['pending'])[0]))
        if path=='/api/quality':
            self.require(user,['manager','zootechnician','vet'])
            is_issue=self.query.get('kind',['quarantine'])[0]=='issues'
            table='quality_issues' if is_issue else 'quarantine'
            status=self.query.get('status',['open'])[0]; severity=self.query.get('severity',[''])[0]
            known=list(SOURCE_KINDS); allowed=[s for s,k in SOURCE_KINDS.items() if k in READ[role]]
            clauses=['(source_sheet IS NULL OR source_sheet NOT IN ('+','.join('?' for _ in known)+') OR source_sheet IN ('+','.join('?' for _ in allowed)+'))']; values=known+allowed
            if status!='all':
                if status not in ('open','resolved'): raise ApiError(400,'Неизвестный статус проверки')
                clauses.append('status=?'); values.append(status)
            if severity:
                if severity not in ('info','warning','error'): raise ApiError(400,'Неизвестная важность замечания')
                clauses.append('severity=?' if is_issue else "'error'=?"); values.append(severity)
            where=' WHERE '+' AND '.join(clauses)
            total=db.execute('SELECT COUNT(*) FROM '+table+where,values).fetchone()[0]
            page,pages,offset=self.paginated(total); items=[]
            for row in db.execute('SELECT * FROM '+table+where+' ORDER BY id LIMIT 50 OFFSET ?',values+[offset]):
                item=dict(row); item['record_type']='issue' if is_issue else 'quarantine'
                if is_issue: item['reason']=item['message']; item['raw']={}
                else: item['raw']=unpack(item.pop('raw_json'),{}); item['severity']='error'
                items.append(item)
            label='message' if is_issue else 'reason'
            summary=[dict(r) for r in db.execute('SELECT '+label+' AS reason,COUNT(*) AS count FROM '+table+where+' GROUP BY '+label+' ORDER BY count DESC',values)]
            return self.reply({'items':items,'total':total,'page':page,'pages':pages,'summary':summary,'kind':'issues' if is_issue else 'quarantine'})
        if path=='/api/audit':
            self.require(user,['manager'])
            total=db.execute('SELECT COUNT(*) FROM audit').fetchone()[0]; page,pages,offset=self.paginated(total,100)
            items=[]
            for r in db.execute('SELECT * FROM audit ORDER BY id DESC LIMIT 100 OFFSET ?',(offset,)):
                item=dict(r); item['details']=unpack(item['details']); items.append(item)
            return self.reply({'items':items,'total':total,'page':page,'pages':pages})
        if path=='/api/export.csv':
            self.require(user,['manager','zootechnician']); domain.prepare_queries(db)
            stream=io.StringIO(); writer=csv.writer(stream,delimiter=';')
            writer.writerow(['ID','Инв. №','ИНЖ','Иностранный номер','Кличка','Порода','Дата рождения','Мать ID','Отец код','Группа','Статус','Версия'])
            for row in db.execute('SELECT a.*,'+domain.GROUP_SQL+' AS current_group FROM animals a ORDER BY a.id'):
                values=[row[k] if row[k] is not None else '' for k in ['id','inventory','inj','foreign_identifier','name','breed','birth_date','mother_animal_id','father_bull_code','current_group','status','revision']]
                writer.writerow([("'"+v if isinstance(v,str) and v.startswith(('=','+','-','@','\t','\r','\n')) else v) for v in values])
            return self.reply('\ufeff'+stream.getvalue(),content_type='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename="herd.csv"'})
        raise ApiError(404,'Маршрут не найден')


    def overview(self,db,role):
        return domain.overview(db,READ[role])


    def lactations(self,events):
        return domain.lactations(events)

    def passport_html(self,animal,events,lactations,user):
        esc=lambda value:html.escape(str(value if value is not None else '—'))
        fields=[('inventory','Инв. №'),('inj','ИНЖ'),('foreign_identifier','Иностранный номер'),('name','Кличка'),('sex','Пол'),('birth_date','Дата рождения'),('arrival_date','Дата поступления'),('breed','Порода'),('mother','Мать (источник)'),('mother_animal_id','Мать (ID паспорта)'),('father','Отец (источник)'),('father_bull_code','Отец (код справочника)'),('origin','Происхождение'),('group','Группа'),('status','Статус'),('revision','Версия паспорта'),('note','Примечание')]
        header=''.join('<dt>'+esc(label)+'</dt><dd>'+esc(animal.get(key))+'</dd>' for key,label in fields)
        if animal.get('mother_animal'):
            header+='<dt>Связанный паспорт матери</dt><dd>'+esc(str(animal['mother_animal'].get('inventory'))+' · '+str(animal['mother_animal'].get('name') or ''))+'</dd>'
        if animal.get('father_bull'):
            header+='<dt>Бык из справочника</dt><dd>'+esc(str(animal['father_bull'].get('code'))+' · '+str(animal['father_bull'].get('name') or ''))+'</dd>'
        cycles=''.join('<tr><td>'+esc(c['number'])+'</td><td>'+esc(c.get('calving_event_id'))+'</td><td>'+esc(c.get('start_date'))+'</td><td>'+esc(c['tests'])+'</td><td>'+esc(c['avg_kg'])+'</td><td>'+esc(c['max_kg'])+'</td></tr>' for c in lactations)
        rows=[]
        for event in events:
            details='; '.join(str(k)+': '+str(v) for k,v in event['data'].items() if not k.startswith('_') and v not in ('',None))
            source=f"{event.get('source_sheet') or '—'}, строка {event.get('source_row') or '—'}; автор {event.get('created_by') or '—'}"
            state=('Отменено' if event.get('is_void') else 'Действует')+'; версия '+str(event.get('revision',1))
            rows.append('<tr><td>'+esc(event['event_date'])+'</td><td>'+esc(LABELS[event['kind']])+'<br>'+esc(state)+'</td><td>'+esc(details)+'</td><td>'+esc(source)+'</td></tr>')
            for version in event.get('history',[]):
                snapshot=version.get('snapshot',{}); old_data=unpack(snapshot.get('data_json'),{})
                old='; '.join(str(k)+': '+str(v) for k,v in old_data.items() if not k.startswith('_')) if isinstance(old_data,dict) else str(old_data)
                rows.append('<tr class="history"><td>'+esc(version.get('changed_at'))+'</td><td>Предыдущая версия '+esc(version['revision'])+'</td><td>'+esc(old)+'</td><td>'+esc(version['actor']+'; '+version['reason'])+'</td></tr>')
            for review in event.get('reviews',[]):
                rows.append('<tr class="history"><td>'+esc(review['reviewed_at'])+'</td><td>Проверка врача; версия '+esc(review['reviewed_revision'])+'</td><td>'+esc(review['note'])+'</td><td>'+esc(review['reviewed_by'])+'</td></tr>')
        quality=''.join('<li>'+esc(q.get('severity'))+' · '+esc(q.get('status'))+' · '+esc(q.get('message'))+'</li>' for q in animal.get('quality',[]))
        history=[]
        for version in animal.get('history',[]):
            snapshot=unpack(version.get('snapshot_json'),{})
            values='; '.join(label+': '+str(snapshot.get(key) or '—') for key,label in fields)
            history.append('<li>Версия '+esc(version['revision'])+' · '+esc(version['changed_at'])+' · '+esc(version['actor'])+' · '+esc(version['reason'])+'<br>'+esc(values)+'</li>')
        quality+='<li>История реквизитов паспорта<ul>'+''.join(history)+'</ul></li>' if history else ''
        return '<!doctype html><html lang="ru"><meta charset="utf-8"><title>Паспорт '+esc(animal['inventory'])+'</title><style>body{font:14px Arial;max-width:1100px;margin:32px auto;color:#17332f}h1{font-size:28px}dl{display:grid;grid-template-columns:190px 1fr;gap:8px}dt{font-weight:bold}dd{margin:0}table{width:100%;border-collapse:collapse;font-size:11px}td,th{padding:8px;text-align:left;border-bottom:1px solid #bbb;vertical-align:top}.history{color:#555;background:#f5f5f5}@media print{body{margin:0}tr{break-inside:avoid}thead{display:table-header-group}.hint{display:none}}</style><h1>Цифровой паспорт КРС</h1><p>Сформировано '+esc(now())+' · роль '+esc(ROLES[user['role']])+'</p><p class="hint">Печать / сохранение PDF: Ctrl+P.</p><p>Внутренняя учётная выписка. Не является официальным ветеринарным документом. Состав ограничен ролью.</p><dl>'+header+'</dl><h2>Контрольные дойки по отдельным циклам</h2><p>Среднее контрольных измерений не равно общему молоку за лактацию. Цикл определяется событием отёла, даже если его номер повторён или неизвестен.</p><table><thead><tr><th>№ лактации</th><th>ID отёла</th><th>Начало</th><th>Измерений</th><th>Среднее, кг</th><th>Максимум, кг</th></tr></thead><tbody>'+cycles+'</tbody></table><h2>История и исправления</h2><table><thead><tr><th>Дата</th><th>Событие / статус</th><th>Сведения</th><th>Источник / автор / причина</th></tr></thead><tbody>'+''.join(rows)+'</tbody></table><h2>Качество данных</h2><p>'+esc('; '.join(animal['issues']) or 'Базовые проверки пройдены')+'</p><ul>'+quality+'</ul></html>'


    def post(self,db,user,path):
        if path=='/api/logout':
            cookie=SimpleCookie(self.headers.get('Cookie',''))
            if 'passport_session' in cookie: db.execute('DELETE FROM sessions WHERE token_hash=?',(hashlib.sha256(cookie['passport_session'].value.encode()).hexdigest(),))
            db.commit(); return self.reply({'ok':True},headers={'Set-Cookie':'passport_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'})
        if path=='/api/import':
            self.require(user,['manager']); return self.import_preview(db,user)
        payload=self.json_body(); parts=path.strip('/').split('/')
        result=None; status=200
        if path=='/api/animals':
            result={'animal':domain.create_animal(db,user,payload.get('fields'))}; status=201
        elif len(parts)==4 and parts[:2]==['api','animals'] and parts[2].isdigit():
            if parts[3]=='events': result=domain.add_event(db,user,int(parts[2]),payload); status=201
            elif parts[3]=='update': result={'animal':domain.update_animal(db,user,int(parts[2]),payload)}
        elif len(parts)==4 and parts[:2]==['api','events'] and parts[2].isdigit() and parts[3] in ('correct','void'):
            result=domain.change_event(db,user,int(parts[2]),payload,void=parts[3]=='void')
        elif len(parts)==4 and parts[:2]==['api','tasks'] and parts[2].isdigit() and parts[3]=='review':
            result=domain.review_treatment(db,user,int(parts[2]),payload)
        elif len(parts)==5 and parts[:3]==['api','quality','issues'] and parts[3].isdigit() and parts[4]=='resolve':
            result=domain.resolve_quality_issue(db,user,int(parts[3]),payload)
        elif path in ('/api/import/apply','/api/import/remap'):
            self.require(user,['manager'])
            from data_ops import apply_import,remap_import_plan,DataOperationError
            try:
                if path.endswith('/remap'):
                    result=remap_import_plan(db,payload.get('plan_id'),user['username'],payload.get('reason'),payload.get('row_mappings'),payload.get('keep_missing'))
                else:
                    result=apply_import(db,payload.get('plan_id'),payload.get('expected_revision'),user['username'],payload.get('reason'),payload.get('row_mappings'),payload.get('keep_missing'))
            except DataOperationError as error:
                failure=ApiError(error.status,error.message); failure.details=getattr(error,'details',None); raise failure
        elif len(parts)==4 and parts[:2]==['api','quarantine'] and parts[2].isdigit() and parts[3]=='resolve':
            row=db.execute('SELECT * FROM quarantine WHERE id=?',(int(parts[2]),)).fetchone()
            if not row: raise ApiError(404,'Строка карантина не найдена')
            self.require(user,['vet'] if row['source_sheet'] in ('Ветжурнал','Ветмероприятия') else ['zootechnician'])
            from data_ops import resolve_quarantine,DataOperationError
            try:
                result=resolve_quarantine(db,int(parts[2]),payload.get('animal_id'),user['username'],payload.get('reason'),payload.get('event_date'),payload.get('data'),payload.get('expected_revision'))
            except DataOperationError as error: raise ApiError(error.status,error.message)
        if result is None: raise ApiError(404,'Маршрут не найден')
        db.commit(); return self.reply(result,status)


    def import_preview(self, db, user):
        ct=self.headers.get('Content-Type','')
        if not ct.startswith('multipart/form-data'):
            raise ApiError(415,'Загрузите файл Excel через форму')
        raw=self.body()
        msg=BytesParser(policy=default).parsebytes(('Content-Type: '+ct+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+raw)
        parts=[p for p in msg.iter_parts() if p.get_filename()] if msg.is_multipart() else []
        if len(parts)!=1 or not parts[0].get_filename().lower().endswith('.xlsx'):
            raise ApiError(400,'Выберите один файл .xlsx')
        content=parts[0].get_payload(decode=True)
        if not content or len(content)>MAX_BODY:
            raise ApiError(400,'Файл пустой или слишком большой')
        # Persist a reviewable plan; business records change only after explicit apply.
        from data_ops import preview_import, DataOperationError
        with tempfile.TemporaryDirectory(prefix='passport-preview-') as tmp:
            source=Path(tmp)/'preview.xlsx'
            source.write_bytes(content)
            import zipfile
            try:
                with zipfile.ZipFile(source) as z:
                    if sum(i.file_size for i in z.infolist())>150*1024*1024:
                        raise ApiError(400,'Распакованный файл слишком большой')
                report=preview_import(db,source,user['username'])
            except DataOperationError as e:
                failure=ApiError(e.status,e.message); failure.details=e.details; raise failure
            except (ValueError,KeyError,zipfile.BadZipFile) as e:
                raise ApiError(400,'Неверный формат набора данных: '+str(e)[:300])
        db.commit()
        return self.reply({**report,'plan':report,'summary':report.get('counts',{}),'message':'План сохранён. Паспорта и события не изменены; проверьте изменения и подтвердите применение.'})


def main():
    global DB_PATH
    parser=argparse.ArgumentParser(description='Цифровой паспорт КРС')
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--db',type=Path,default=DB_PATH)
    parser.add_argument('--open-browser',action='store_true')
    args=parser.parse_args(); DB_PATH=args.db.resolve()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    init_app()
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    print(f'Цифровой паспорт КРС: http://127.0.0.1:{args.port}',flush=True)
    print('Локальный вход: используйте заданный BOVIID_LOCAL_PASSWORD. Остановить: Ctrl+C.',flush=True)
    if args.open_browser:
        import webbrowser
        threading.Timer(0.8, lambda: webbrowser.open(f'http://127.0.0.1:{args.port}')).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__=='__main__':
    main()
