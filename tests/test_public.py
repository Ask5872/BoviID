"""HTTP-level public-demo isolation and permission tests using artificial rows."""
import http.client
import json
import os
import sqlite3
import sys
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from import_data import SCHEMA
from public_server import DemoStore, PublicHTTPServer, parse_public_origin


def make_fixture(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute('''INSERT INTO animals(id,inventory,inj,name,birth_date,arrival_date,
                          source_group,status,source_row) VALUES(1,?,?,?,?,?,?,?,?)''',
                       ('9001', 'DEMO-ANIMAL-01', 'Демо 01', '2020-01-01', '2021-01-01',
                        'Дойное 1', 'в стаде', 2))
            db.execute('''INSERT INTO events(animal_id,kind,event_date,data_json,
                          source_sheet,source_row,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)''',
                       (1, 'milk', '2026-10-30', app.encode({'Milk (kg)': 30}),
                        'Контрольные дойки', 2, 'Генератор демо', '2026-10-31'))
            db.executemany('INSERT INTO import_meta VALUES(?,?)', [
                ('as_of', '2026-10-31'), ('source_file', 'Искусственный набор'),
                ('synthetic', 'true'),
            ])


class Browser:
    def __init__(self, port):
        self.port = port
        self.cookie = ''

    def request(self, method, path, body=None, headers=None):
        headers = dict(headers or {})
        if self.cookie:
            headers['Cookie'] = self.cookie
        if body is not None:
            body = json.dumps(body).encode()
            headers.setdefault('Content-Type', 'application/json')
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=headers)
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

    def login(self, role='operator', headers=None):
        return self.request('POST', '/api/demo-login', {'role': role}, headers)

    def milk(self, kg=31.5):
        return self.request('POST', '/api/animals/1/events',
                            {'kind': 'milk', 'event_date': '2026-10-31', 'data': {'Milk (kg)': kg}})


class PublicApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = DemoStore(baseline_factory=make_fixture)
        cls.server = PublicHTTPServer(('127.0.0.1', 0), cls.store)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.store.close()

    def setUp(self):
        with self.store.lock:
            for session in self.store.sessions.values():
                session.revoked = True
            self.store._cleanup_locked()
            self.store.creation_times = []
        self.server.public_origin = None
        self.a, self.b = Browser(self.port), Browser(self.port)

    def test_health_and_config_do_not_require_session(self):
        self.assertEqual(self.a.request('GET', '/healthz')[0], 200)
        status, config, _ = self.a.request('GET', '/api/config')
        self.assertEqual(status, 200)
        self.assertTrue(config['public_demo'])
        self.assertEqual(config['storage_mode'], 'server_session')
        self.assertFalse(config['import_available'])
        self.assertEqual(config['as_of'], '2026-10-31')

    def test_independent_browsers_have_isolated_writes(self):
        self.assertEqual(self.a.login()[0], 200)
        self.assertEqual(self.b.login()[0], 200)
        self.assertNotEqual(self.a.cookie, self.b.cookie)
        self.assertEqual(self.a.milk()[0], 201)
        a = self.a.request('GET', '/api/animals/1')[1]
        b = self.b.request('GET', '/api/animals/1')[1]
        self.assertEqual(len(a['events']), 2)
        self.assertEqual(len(b['events']), 1)
        self.assertEqual(a['events'][0]['data']['Milk (kg)'], 31.5)
        with closing(sqlite3.connect(self.store.baseline)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 1)

    def test_server_still_enforces_selected_role(self):
        self.a.login('manager')
        self.assertEqual(self.a.milk()[0], 403)
        self.b.login('operator')
        status, _, _ = self.b.request('POST', '/api/animals/1/events', {
            'kind': 'treatment', 'event_date': '2026-10-31',
            'data': {'Диагноз': 'Демо', 'Препарат': 'Демо', 'Курс, дн.': 2, 'Ожидание по молоку, дн.': 1}})
        self.assertEqual(status, 403)
        self.assertEqual(self.b.request('GET', '/api/audit')[0], 403)

    def test_veterinary_event_is_saved_in_only_its_session(self):
        self.a.login('vet')
        self.b.login('vet')
        status, _, _ = self.a.request('POST', '/api/animals/1/events', {
            'kind': 'treatment', 'event_date': '2026-10-31',
            'data': {'Диагноз': 'Демо', 'Препарат': 'Демо', 'Курс, дн.': 2, 'Ожидание по молоку, дн.': 1}})
        self.assertEqual(status, 201)
        self.assertIn('treatment', {e['kind'] for e in self.a.request('GET', '/api/animals/1')[1]['events']})
        self.assertNotIn('treatment', {e['kind'] for e in self.b.request('GET', '/api/animals/1')[1]['events']})

    def test_missing_unknown_and_path_like_tokens_are_rejected(self):
        for cookie in ('', 'passport_session=' + 'x'*43, 'passport_session=../../baseline.sqlite'):
            with self.subTest(cookie=cookie):
                self.a.cookie = cookie
                self.assertEqual(self.a.request('GET', '/api/animals')[0], 401)

    def test_static_path_traversal_cannot_read_source_or_database(self):
        for path in ('/../app.py', '/data/demo.db', '/static/../app.py', '/%2e%2e/app.py'):
            with self.subTest(path=path):
                self.assertEqual(self.a.request('GET', path)[0], 404)

    def test_non_api_post_never_opens_global_database(self):
        original = app.DB_PATH
        forbidden = self.store.root / 'must-not-be-created.sqlite'
        try:
            app.DB_PATH = forbidden
            self.assertEqual(self.a.request('POST', '/not-an-api', {})[0], 404)
            self.assertFalse(forbidden.exists())
        finally:
            app.DB_PATH = original

    def test_cross_origin_login_is_rejected(self):
        status, _, _ = self.a.login(headers={'Origin': 'https://untrusted.example'})
        self.assertEqual(status, 403)
        self.assertEqual(len(self.store.sessions), 0)

    def test_spoofed_forwarded_proto_does_not_authorize_origin(self):
        status, _, _ = self.a.login(headers={'Origin': f'https://127.0.0.1:{self.port}',
                                            'X-Forwarded-Proto': 'https'})
        self.assertEqual(status, 403)

    def test_configured_https_origin_uses_secure_cookie(self):
        self.server.public_origin = 'https://demo.example.com'
        status, _, headers = self.a.login(headers={'Host': 'demo.example.com', 'Origin': 'https://demo.example.com'})
        self.assertEqual(status, 200)
        self.assertIn('; Secure', headers['Set-Cookie'])
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        self.assertIn('SameSite=Lax', headers['Set-Cookie'])
        self.assertEqual(self.b.login(headers={'Host': 'attacker.example', 'Origin': 'https://demo.example.com'})[0], 400)

    def test_invalid_roles_do_not_create_sessions(self):
        for role in ('admin', None, [], {'role': 'vet'}):
            with self.subTest(role=role):
                self.assertEqual(self.a.login(role)[0], 400)
        self.assertEqual(len(self.store.sessions), 0)

    def test_upload_and_password_login_are_disabled(self):
        self.a.login('manager')
        self.assertEqual(self.a.request('POST', '/api/import', {})[0], 403)
        self.assertEqual(self.a.request('POST', '/api/login', {'username': 'manager', 'password': 'unused'})[0], 403)

    def test_reset_revokes_old_token_and_restores_baseline(self):
        self.a.login()
        old_cookie = self.a.cookie
        self.a.milk()
        status, body, headers = self.a.request('POST', '/api/demo-reset', {})
        self.assertEqual(status, 200)
        self.assertTrue(body['reset'])
        self.assertIn('Max-Age=0', headers['Set-Cookie'])
        self.a.cookie = old_cookie
        self.assertEqual(self.a.request('GET', '/api/session')[0], 401)
        self.a.login()
        self.assertEqual(len(self.a.request('GET', '/api/animals/1')[1]['events']), 1)

    def test_role_switch_starts_a_fresh_database(self):
        self.a.login('operator')
        old_cookie = self.a.cookie
        self.a.milk()
        self.a.login('manager')
        self.assertNotEqual(old_cookie, self.a.cookie)
        self.assertEqual(len(self.a.request('GET', '/api/animals/1')[1]['events']), 1)
        self.assertEqual(len(self.store.sessions), 1)

    def test_logout_revokes_and_removes_database(self):
        self.a.login()
        old_cookie = self.a.cookie
        self.assertEqual(self.a.request('POST', '/api/logout', {})[0], 200)
        self.assertEqual(len(self.store.sessions), 0)
        self.a.cookie = old_cookie
        self.assertEqual(self.a.request('GET', '/api/session')[0], 401)

    def test_expiry_reclaims_database_and_denies_old_session(self):
        self.a.login()
        with self.store.lock:
            session = next(iter(self.store.sessions.values()))
            path = session.path
            session.expires = time.time()-1
        self.assertEqual(self.a.request('GET', '/api/session')[0], 401)
        self.assertFalse(path.exists())

    def test_session_storage_cap_prevents_new_writes(self):
        self.a.login()
        previous = self.store.max_session_bytes
        try:
            with self.store.lock:
                session = next(iter(self.store.sessions.values()))
                self.store.max_session_bytes = self.store._size(session.path) + 1
            self.assertEqual(self.a.milk()[0], 507)
            self.assertEqual(len(self.a.request('GET', '/api/animals/1')[1]['events']), 1)
        finally:
            self.store.max_session_bytes = previous


class PublicConfigurationTests(unittest.TestCase):
    def test_session_limit_is_enforced_and_released(self):
        store = DemoStore(baseline_factory=make_fixture, max_sessions=1)
        try:
            token, _ = store.create('operator')
            with self.assertRaises(app.ApiError) as error:
                store.create('vet')
            self.assertEqual(error.exception.status, 429)
            store.revoke(token)
            self.assertEqual(store.create('vet')[1]['role'], 'vet')
        finally:
            store.close()

    def test_non_https_external_origin_is_rejected(self):
        for origin in ('http://public.example', 'https://user:secret@public.example', 'https://public.example/path'):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                parse_public_origin(origin)

    def test_local_mode_requires_explicit_password(self):
        with patch.dict(os.environ):
            os.environ.pop('BOVIID_LOCAL_PASSWORD', None)
            with self.assertRaises(SystemExit):
                app.init_app()

    def test_source_contains_no_previous_demo_password(self):
        self.assertNotIn('demo2026', Path(app.__file__).read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
