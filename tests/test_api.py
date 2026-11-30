"""HTTP-level regression tests against an isolated SQLite fixture.

No production/demo database is modified. Run with unittest discovery.
"""
import csv
import http.client
from html.parser import HTMLParser
import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from import_data import SCHEMA as IMPORT_SCHEMA

TEST_PASSWORD = 'fixture-only'


SCHEMA = '''
CREATE TABLE animals(id INTEGER PRIMARY KEY, inventory TEXT, inj TEXT, name TEXT,
 sex TEXT, breed TEXT, birth_date TEXT, arrival_date TEXT, mother TEXT, father TEXT,
 origin TEXT, source_group TEXT, status TEXT, note TEXT, source_row INTEGER);
CREATE TABLE events(id INTEGER PRIMARY KEY, animal_id INTEGER REFERENCES animals(id),
 kind TEXT, event_date TEXT, data_json TEXT, source_sheet TEXT, source_row INTEGER,
 created_by TEXT, created_at TEXT);
CREATE TABLE quarantine(id INTEGER PRIMARY KEY, source_sheet TEXT, source_row INTEGER,
 reason TEXT, raw_json TEXT);
CREATE TABLE quality_issues(id INTEGER PRIMARY KEY, animal_id INTEGER, event_id INTEGER,
 source_sheet TEXT, source_row INTEGER, code TEXT, severity TEXT, message TEXT);
CREATE TABLE import_meta(key TEXT PRIMARY KEY, value TEXT);
'''


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='cattle-api-test-')
        cls.old_db_path = app.DB_PATH
        app.DB_PATH = Path(cls.temporary.name) / 'test.db'
        with sqlite3.connect(app.DB_PATH) as db:
            db.executescript(IMPORT_SCHEMA)
        db.close()
        app.init_app(password=TEST_PASSWORD)
        cls.server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        app.DB_PATH = cls.old_db_path
        cls.temporary.cleanup()

    def setUp(self):
        self.cookie = ''
        app.LOGIN_ATTEMPTS.clear()
        with app.connect() as db:
            for table in ('treatment_reviews', 'event_versions', 'animal_versions', 'source_versions',
                          'source_bindings', 'source_records', 'animal_identifiers', 'import_plans', 'import_batches',
                          'quality_issues', 'events', 'quarantine', 'animals',
                          'sessions', 'audit', 'import_meta'):
                db.execute('DELETE FROM ' + table)
            animals = [
                (1, '1001', 'KZT000000001', '<script>alert(1)</script>',
                 'корова', 'Голштинская', '2020-01-01', '2021-01-01', None,
                 'BULL01', 'Рождена в хозяйстве', 'Дойное 1', 'в стаде', None, 2),
                (2, '1002', 'KZT000000002', 'Выбывшая', 'корова', 'Голштинская',
                 '2018-01-01', '2021-01-01', None, None, None, 'Дойное 1', 'выбыл', None, 3),
                (3, '1003', None, '=HYPERLINK("https://example.invalid")', 'корова',
                 'Голштинская', None, None, None, None, None, None, 'в стаде', None, 4),
            ]
            db.executemany('INSERT INTO animals(id,inventory,inj,name,sex,breed,birth_date,arrival_date,mother,father,origin,source_group,status,note,source_row) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', animals)
            events = [
                (1, 1, 'calving', '2026-01-15', {'№ лактации': 2}, 'Отёлы'),
                (2, 1, 'milk', '2026-10-20', {'Milk (kg)': 30, 'DIM': 278}, 'Контрольные дойки'),
                (3, 1, 'treatment', '2026-10-28', {'Диагноз': 'Тестовый диагноз',
                 'Препарат': '<img src=x onerror=alert(1)>', 'Курс, дн.': 3,
                 'Ожидание по молоку, дн.': 7}, 'Ветжурнал'),
                (4, 1, 'movement', '2026-10-31', {'Куда': 'Дойное 2'}, 'Перемещения'),
                (5, 2, 'exit', '2026-09-01', {'Вид выбытия': 'Продажа'}, 'Выбытие'),
            ]
            for eid, aid, kind, day, data, sheet in events:
                db.execute('INSERT INTO events(id,animal_id,kind,event_date,data_json,source_sheet,source_row,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                           (eid, aid, kind, day, app.encode(data), sheet, eid+1,
                            'Импорт Excel', '2026-11-28T00:00:00+00:00'))
            db.executemany('INSERT INTO quarantine(id,source_sheet,source_row,reason,raw_json) VALUES(?,?,?,?,?)', [
                (1, 'Ветжурнал', 10, 'Неоднозначный номер', app.encode({'Диагноз': 'Закрытый диагноз'})),
                (2, 'Перемещения', 20, 'Неизвестный номер', app.encode({'Инв. №': '9999'})),
            ])
            db.executemany('INSERT INTO import_meta VALUES(?,?)', [
                ('as_of', '2026-10-31'), ('source_file', 'fixture.xlsx'),
                ('imported_at', '2026-11-28T00:00:00+00:00'),
                ('data_revision', '0'), ('app_schema_version', '2'),
            ])

    def request(self, method, path, body=None, headers=None, raw=False):
        request_headers = dict(headers or {})
        if self.cookie:
            request_headers['Cookie'] = self.cookie
        if body is not None and not raw:
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
            request_headers.setdefault('Content-Type', 'application/json')
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            status, response_headers = response.status, dict(response.getheaders())
            data = response.read().decode('utf-8')
            if response_headers.get('Content-Type', '').startswith('application/json'):
                data = json.loads(data)
            if 'Set-Cookie' in response_headers:
                self.cookie = response_headers['Set-Cookie'].split(';', 1)[0]
            return status, data, response_headers
        finally:
            connection.close()

    def login(self, username):
        result = self.request('POST', '/api/login', {'username': username, 'password': TEST_PASSWORD})
        self.assertEqual(result[0], 200, result[1])
        return result

    def event(self, kind='milk', day='2026-10-30', data=None, aid=1):
        if data is None:
            data = {'Milk (kg)': 31.2}
        return self.request('POST', f'/api/animals/{aid}/events',
                            {'kind': kind, 'event_date': day, 'data': data})

    def treatment(self, **overrides):
        data = {'Диагноз': 'Демонстрационный диагноз', 'Препарат': 'Демонстрационный препарат',
                'Курс, дн.': 3, 'Ожидание по молоку, дн.': 7}
        data.update(overrides)
        return data

    def scalar(self, query):
        with app.connect() as db:
            return db.execute(query).fetchone()[0]

    def test_unauthenticated_data_and_export_are_denied(self):
        for path in ['/api/animals', '/api/overview', '/api/animals/1/export', '/api/export.csv']:
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path)[0], 401)

    def test_bad_password_does_not_create_session(self):
        status, _, _ = self.request('POST', '/api/login', {'username': 'manager', 'password': 'wrong'})
        self.assertEqual(status, 401)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM sessions'), 0)

    def test_login_cookie_session_and_logout(self):
        _, _, headers = self.login('vet')
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        self.assertIn('SameSite=Strict', headers['Set-Cookie'])
        status, body, _ = self.request('GET', '/api/session')
        self.assertEqual(status, 200)
        self.assertEqual(body['user']['role'], 'vet')
        old_cookie = self.cookie
        self.assertEqual(self.request('POST', '/api/logout', {})[0], 200)
        self.cookie = old_cookie
        self.assertEqual(self.request('GET', '/api/session')[0], 401)

    def test_expired_session_is_denied(self):
        self.login('manager')
        with app.connect() as db:
            db.execute('UPDATE sessions SET expires=0')
        self.assertEqual(self.request('GET', '/api/overview')[0], 401)

    def test_operator_cannot_write_treatment(self):
        self.login('operator')
        status, _, _ = self.event('treatment', data=self.treatment())
        self.assertEqual(status, 403)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 5)

    def test_manager_is_read_only_for_events(self):
        self.login('manager')
        self.assertEqual(self.event()[0], 403)

    def test_vet_treatment_is_persisted_with_audit_actor(self):
        self.login('vet')
        status, body, _ = self.event('treatment', data=self.treatment())
        self.assertEqual(status, 201, body)
        with app.connect() as db:
            saved = db.execute('SELECT * FROM events WHERE id=?', (body['id'],)).fetchone()
            record = db.execute("SELECT * FROM audit WHERE action='Добавление события'").fetchone()
        self.assertEqual(saved['created_by'], 'vet')
        self.assertEqual(saved['source_sheet'], 'Ручной ввод')
        self.assertEqual(json.loads(saved['data_json'])['Курс, дн.'], 3)
        self.assertEqual(record['actor'], 'vet')
        self.assertEqual(json.loads(record['details'])['event_id'], body['id'])

    def test_operator_timeline_is_filtered_but_lactation_summary_retained(self):
        self.login('operator')
        status, body, _ = self.request('GET', '/api/animals/1')
        self.assertEqual(status, 200)
        self.assertEqual({e['kind'] for e in body['events']}, {'milk', 'movement'})
        self.assertEqual(body['permissions'], ['milk'])
        self.assertEqual(body['lactations'][0]['number'], '2')
        self.assertEqual(body['lactations'][0]['avg_kg'], 30)

    def test_quality_does_not_leak_medical_rows_to_zootechnician(self):
        self.login('zootech')
        status, body, _ = self.request('GET', '/api/quality')
        self.assertEqual(status, 200)
        self.assertEqual(body['total'], 1)
        self.assertEqual([i['source_sheet'] for i in body['items']], ['Перемещения'])
        self.assertEqual(sum(i['count'] for i in body['summary']), 1)
        self.assertNotIn('Закрытый диагноз', json.dumps(body, ensure_ascii=False))

    def test_operator_cannot_read_quality_or_audit(self):
        self.login('operator')
        for path in ('/api/quality', '/api/audit', '/api/export.csv'):
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path)[0], 403)

    def test_cross_origin_post_is_denied(self):
        self.login('operator')
        status, _, _ = self.request('POST', '/api/animals/1/events',
            {'kind': 'milk', 'event_date': '2026-10-30', 'data': {'Milk (kg)': 20}},
            {'Origin': 'https://untrusted.example'})
        self.assertEqual(status, 403)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 5)

    def test_invalid_future_and_prebirth_dates_are_rejected(self):
        self.login('operator')
        for day in ('2026-02-30', '01.11.2026', '2019-12-31',
                    (date.today() + timedelta(days=1)).isoformat()):
            with self.subTest(day=day):
                self.assertEqual(self.event(day=day)[0], 400)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 5)

    def test_prearrival_farm_event_is_rejected(self):
        self.login('operator')
        self.assertEqual(self.event(day='2020-06-01')[0], 400)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 5)

    def test_invalid_measurements_are_rejected_without_mutation(self):
        self.login('operator')
        for value in (-1, 151, 'abc', 'NaN', float('inf'), float('nan')):
            with self.subTest(value=value):
                self.assertEqual(self.event(data={'Milk (kg)': value})[0], 400)
        self.assertEqual(self.event(data={'Milk (kg)': 30, 'DIM': 2.5})[0], 400)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 5)

    def test_nonfinite_extra_field_is_rejected(self):
        self.login('vet')
        self.assertEqual(self.event('treatment', data=self.treatment(Примечание=float('nan')))[0], 400)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 5)

    def test_decimal_comma_is_saved_as_number(self):
        self.login('operator')
        status, body, _ = self.event(data={'Milk (kg)': '31,5'})
        self.assertEqual(status, 201)
        self.assertEqual(body['data']['Milk (kg)'], 31.5)

    def test_missing_required_fields_and_nonobject_json(self):
        self.login('operator')
        self.assertEqual(self.event(data={})[0], 400)
        status, _, _ = self.request('POST', '/api/animals/1/events', b'[]',
                                    {'Content-Type': 'application/json'}, raw=True)
        self.assertEqual(status, 400)

    def test_duplicate_manual_event_is_rejected(self):
        self.login('operator')
        self.assertEqual(self.event()[0], 201)
        self.assertEqual(self.event()[0], 409)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 6)

    def test_duplicate_event_key_order_does_not_change_identity(self):
        self.login('operator')
        self.assertEqual(self.event(data={'Milk (kg)': 31.5, 'DIM': 278})[0], 201)
        self.assertEqual(self.event(data={'DIM': 278, 'Milk (kg)': 31.5})[0], 409)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'), 6)

    def test_event_after_exit_is_rejected(self):
        self.login('operator')
        self.assertEqual(self.event(day='2026-09-02', aid=2)[0], 400)

    def test_second_exit_is_rejected(self):
        self.login('zootech')
        self.assertEqual(self.event('exit', day='2026-09-01', aid=2,
                        data={'Вид выбытия': 'Продажа', 'Причина': 'Тест'})[0], 409)

    def test_movement_updates_current_group(self):
        self.login('zootech')
        status, body, _ = self.event('movement', day='2026-11-01', data={'Куда': 'Сухостой'})
        self.assertEqual(status, 201, body)
        self.assertEqual(self.request('GET', '/api/animals/1')[1]['animal']['group'], 'Сухостой')

    def test_printed_passport_escapes_source_html(self):
        self.login('manager')
        status, body, headers = self.request('GET', '/api/animals/1/export')
        self.assertEqual(status, 200)
        self.assertIn('text/html', headers['Content-Type'])
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', body)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', body)
        self.assertNotIn('<script>alert(1)</script>', body)
        self.assertNotIn('<img src=x onerror=alert(1)>', body)

    def test_csv_neutralizes_formula_prefix(self):
        self.login('manager')
        status, body, _ = self.request('GET', '/api/export.csv')
        self.assertEqual(status, 200)
        rows = list(csv.reader(io.StringIO(body.lstrip('\ufeff')), delimiter=';'))
        self.assertTrue(rows[3][rows[0].index('Кличка')].startswith("'=HYPERLINK"))

    def test_new_treatment_advances_task_snapshot(self):
        self.login('vet')
        day = date.today()
        self.assertEqual(self.event('treatment', day=day.isoformat(), data=self.treatment())[0], 201)
        status, body, _ = self.request('GET', '/api/tasks')
        self.assertEqual(status, 200)
        self.assertEqual(body['as_of'], day.isoformat())
        self.assertTrue(any(t['due_date'] == (day + timedelta(days=10)).isoformat()
                            and t['animal_id'] == 1 for t in body['items']))

    def test_import_preview_does_not_replace_existing_records(self):
        import openpyxl
        self.login('manager')
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = 'Реестр'
        sheet.append(['Инв. №', 'ИНЖ', 'Дата рождения', 'Кличка', 'Статус'])
        sheet.append([7777, 'KZT777777777', '2020-01-01', 'Пробная', 'в стаде'])
        buffer = io.BytesIO()
        workbook.save(buffer)
        boundary = 'test-cattle-boundary'
        raw = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="preview.xlsx"\r\n'
               'Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n').encode()
        raw += buffer.getvalue() + f'\r\n--{boundary}--\r\n'.encode()
        with app.connect() as db:
            before = {t: [tuple(r) for r in db.execute('SELECT * FROM '+t)]
                      for t in ('animals', 'events', 'quarantine', 'import_meta')}
        status, body, _ = self.request('POST', '/api/import', raw,
                {'Content-Type': 'multipart/form-data; boundary='+boundary}, raw=True)
        self.assertEqual(status, 200, body)
        self.assertIn('plan_id', body)
        self.assertTrue(body['can_apply'], body)
        with app.connect() as db:
            after = {t: [tuple(r) for r in db.execute('SELECT * FROM '+t)] for t in before}
            plan_count = db.execute('SELECT COUNT(*) FROM import_plans').fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(plan_count, 1)

    def test_all_import_stages_require_manager_at_http_boundary(self):
        """Workbook operations must not bypass medical WRITE restrictions."""
        before_events=self.scalar('SELECT COUNT(*) FROM events')
        before_plans=self.scalar('SELECT COUNT(*) FROM import_plans')
        for username in ('zootech','vet','operator'):
            self.login(username)
            for route in ('/api/import','/api/import/apply','/api/import/remap'):
                with self.subTest(username=username,route=route):
                    status,body,_=self.request('POST',route,{'plan_id':'unauthorized','expected_revision':0,'reason':'Попытка обхода роли'})
                    self.assertEqual(status,403,body)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'),before_events)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM import_plans'),before_plans)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM audit WHERE action IN ('Применение плана импорта','Проверка импорта')"),0)

    def test_local_startup_config_is_available_before_login(self):
        status,config,_=self.request('GET','/api/config')
        self.assertEqual(status,200)
        self.assertFalse(config['public_demo']); self.assertFalse(config['personal_accounts'])
        self.assertEqual(config['storage_mode'],'local')
        self.assertEqual(self.request('GET','/api/animals')[0],401)

    def test_index_referenced_scripts_and_styles_are_served_without_login(self):
        class AssetParser(HTMLParser):
            def __init__(self):
                super().__init__(); self.paths=[]
            def handle_starttag(self,tag,attrs):
                attrs=dict(attrs)
                if tag=='script' and attrs.get('src'): self.paths.append(attrs['src'])
                if tag=='link' and attrs.get('href'): self.paths.append(attrs['href'])
        status,index,_=self.request('GET','/')
        self.assertEqual(status,200)
        parser=AssetParser(); parser.feed(index)
        self.assertIn('/static/workflows.js',parser.paths)
        for path in parser.paths:
            with self.subTest(path=path):
                status,body,headers=self.request('GET',path)
                self.assertEqual(status,200,body)
                self.assertTrue(body.strip())
                if path.endswith('.js'):
                    self.assertTrue(any(x in headers.get('Content-Type','') for x in ('javascript','ecmascript')))
                elif path.endswith('.css'):
                    self.assertIn('text/css',headers.get('Content-Type',''))

    def test_data_operation_identifiers_reject_malformed_http_values(self):
        self.login('vet')
        for animal_id in (None,True,'abc','1',0,-1,1.5,9223372036854775808):
            with self.subTest(animal_id=animal_id):
                status,body,_=self.request('POST','/api/quarantine/1/resolve',{'animal_id':animal_id,
                    'expected_revision':1,'reason':'Проверка некорректного ввода'})
                self.assertEqual(status,400,body)
        self.login('manager')
        for plan_id in (None,True,[],{},'', 'x'*129):
            for route in ('/api/import/apply','/api/import/remap'):
                with self.subTest(plan_id=plan_id,route=route):
                    status,body,_=self.request('POST',route,{'plan_id':plan_id,'expected_revision':0,
                        'reason':'Проверка некорректного ввода'})
                    self.assertEqual(status,400,body)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'),5)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM import_plans'),0)

    def test_new_animal_routes_enforce_role_and_revision(self):
        self.login('manager')
        payload={'fields':{'inventory':'NEW1','inj':'KZTNEW1','foreign_identifier':'DE-1','birth_date':'2025-01-01'}}
        self.assertEqual(self.request('POST','/api/animals',payload)[0],403)
        self.login('zootech')
        status,body,_=self.request('POST','/api/animals',payload)
        self.assertEqual(status,201,body); animal=body['animal']
        edit={'expected_revision':animal['revision'],'reason':'Уточнение по документу','fields':{'name':'Новая кличка'}}
        self.assertEqual(self.request('POST',f"/api/animals/{animal['id']}/update",edit)[0],200)
        self.assertEqual(self.request('POST',f"/api/animals/{animal['id']}/update",edit)[0],409)
        detail=self.request('GET',f"/api/animals/{animal['id']}")[1]
        self.assertEqual(detail['animal']['foreign_identifier'],'DE-1')
        self.assertEqual(len(detail['animal']['history']),1)

    def test_correct_and_void_routes_retain_history_and_permissions(self):
        payload={'expected_revision':1,'reason':'Сверка журнала','event_date':'2026-10-20','data':{'Milk (kg)':32}}
        self.login('zootech')
        self.assertEqual(self.request('POST','/api/events/2/correct',payload)[0],403)
        self.login('operator')
        status,body,_=self.request('POST','/api/events/2/correct',payload)
        self.assertEqual(status,200,body); self.assertEqual(body['revision'],2)
        self.assertEqual(self.request('POST','/api/events/2/correct',payload)[0],409)
        self.assertEqual(self.request('POST','/api/events/2/void',{'expected_revision':2,'reason':'Ошибочная дойка'})[0],200)
        detail=self.request('GET','/api/animals/1')[1]
        milk=next(e for e in detail['events'] if e['id']==2)
        self.assertEqual(milk['is_void'],1); self.assertEqual(len(milk['history']),2)
        self.assertEqual(detail['lactations'],[])

    def test_backdated_exit_http_rolls_back(self):
        self.login('zootech')
        self.assertEqual(self.event('exit',day='2026-10-19',data={'Вид выбытия':'Продажа','Причина':'Документ'})[0],409)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'),5)
        self.assertEqual(self.request('GET','/api/animals/1')[1]['animal']['status'],'в стаде')

    def test_review_route_requires_vet_and_reopens_on_correction(self):
        payload={'note':'Результат проверки по документам','expected_revision':1}
        self.login('operator')
        self.assertEqual(self.request('POST','/api/tasks/3/review',payload)[0],403)
        self.login('vet')
        self.assertEqual(self.request('POST','/api/tasks/3/review',payload)[0],200)
        self.assertEqual(self.request('GET','/api/tasks')[1]['items'],[])
        reviewed=self.request('GET','/api/tasks?status=reviewed')[1]['items']
        self.assertEqual(reviewed[0]['treatment_event_id'],3)
        self.assertEqual(self.request('POST','/api/events/3/correct',{'expected_revision':1,'reason':'Уточнён курс',
            'event_date':'2026-10-28','data':self.treatment(**{'Курс, дн.':4})})[0],200)
        self.assertEqual(self.request('GET','/api/tasks')[1]['items'][0]['event_revision'],2)

    def test_quality_severity_status_filters_and_acknowledgment(self):
        with app.connect() as db:
            db.execute("INSERT INTO quality_issues(animal_id,source_sheet,code,severity,message) VALUES(1,'Реестр','check','warning','Проверить паспорт')")
            issue_id=db.execute('SELECT MAX(id) FROM quality_issues').fetchone()[0]
            db.execute("INSERT INTO quality_issues(animal_id,source_sheet,code,severity,message) VALUES(1,'Реестр','notice','info','Информация')")
        self.login('zootech')
        items=self.request('GET','/api/quality?kind=issues&severity=warning')[1]['items']
        self.assertEqual(len(items),1)
        self.assertEqual(self.request('POST',f'/api/quality/issues/{issue_id}/resolve',{'expected_revision':1,'reason':'Сверено с реестром'})[0],200)
        self.assertEqual(self.request('GET','/api/quality?kind=issues&severity=warning')[1]['total'],0)
        self.assertEqual(self.request('GET','/api/quality?kind=issues&status=resolved')[1]['total'],1)

    def test_quarantine_resolution_roles_and_repeated_attempt(self):
        payload={'animal_id':1,'expected_revision':1,'reason':'Сверено по индивидуальному журналу',
          'event_date':'2026-10-29','data':self.treatment()}
        self.login('zootech')
        self.assertEqual(self.request('POST','/api/quarantine/1/resolve',payload)[0],403)
        self.login('vet')
        status,body,_=self.request('POST','/api/quarantine/1/resolve',payload)
        self.assertEqual(status,200,body)
        repeated=self.request('POST','/api/quarantine/1/resolve',payload)
        self.assertEqual(repeated[0],200); self.assertTrue(repeated[1]['already_resolved'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'),6)
        result=self.request('GET','/api/quality?status=resolved')[1]
        self.assertEqual(result['total'],1)
        self.assertEqual(result['items'][0]['resolved_animal_id'],1)

    def test_print_includes_identifiers_revisions_and_review_result(self):
        self.login('zootech')
        self.assertEqual(self.request('POST','/api/animals/1/update',{'expected_revision':1,'reason':'Внесён иностранный номер',
          'fields':{'foreign_identifier':'DE-123'}})[0],200)
        self.login('vet')
        self.assertEqual(self.request('POST','/api/tasks/3/review',{'note':'Протокол врача <test>','expected_revision':1})[0],200)
        self.login('manager')
        status,body,_=self.request('GET','/api/animals/1/export')
        self.assertEqual(status,200); self.assertIn('DE-123',body)
        self.assertIn('Протокол врача &lt;test&gt;',body)
        self.assertIn('История реквизитов паспорта',body)
        self.assertIn('ID отёла',body)

    def test_concurrent_duplicate_api_returns_single_created(self):
        self.login('operator')
        barrier=threading.Barrier(2); statuses=[]
        def send():
            barrier.wait(); statuses.append(self.event(data={'Milk (kg)':37})[0])
        threads=[threading.Thread(target=send) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=15)
        self.assertEqual(sorted(statuses),[201,409])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM events'),6)


if __name__ == '__main__':
    unittest.main()
