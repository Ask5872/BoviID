"""Personal identity, persistent server, and real backup/restore regressions."""
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing

import app
from generate_demo import generate_demo
import manage
from pilot_server import PilotHTTPServer


class OperationsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='boviid-ops-test-')
        cls.root = Path(cls.tmp.name)
        cls.db = cls.root/'pilot.sqlite'
        generate_demo(cls.db)
        manage.prepare_database(cls.db)
        cls.password = secrets.token_urlsafe(24)
        manage.add_user(cls.db, 'chief.test', 'Руководитель теста', 'manager', cls.password)
        manage.add_user(cls.db, 'operator.test', 'Оператор теста', 'operator', cls.password)
        cls.server = PilotHTTPServer(('127.0.0.1', 0), cls.db)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join()
        cls.tmp.cleanup()

    def call(self, method, path, data=None, cookie=None, server=None, headers=None):
        server = server or self.server
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=15)
        request_headers = {'Content-Type': 'application/json'}
        if cookie:
            request_headers['Cookie'] = cookie
        request_headers.update(headers or {})
        connection.request(method, path, json.dumps(data) if data is not None else None, request_headers)
        response = connection.getresponse()
        raw = response.read()
        result = (response.status, dict(response.getheaders()), json.loads(raw) if raw else None)
        connection.close()
        return result

    def login(self, username='chief.test', server=None, headers=None):
        status, response_headers, body = self.call('POST', '/api/login', {'username': username, 'password': self.password}, server=server, headers=headers)
        self.assertEqual(status, 200, body)
        return response_headers['Set-Cookie'].split(';', 1)[0]

    def test_config_requires_personal_accounts(self):
        status, _, data = self.call('GET', '/api/config')
        self.assertEqual(status, 200)
        self.assertEqual(data['storage_mode'], 'persistent')
        self.assertFalse(data['public_demo'])
        self.assertTrue(data['personal_accounts'])

    def test_password_not_stored_and_unique_salts(self):
        with closing(manage.connect(self.db)) as db:
            rows = db.execute("SELECT * FROM users WHERE account_type='personal'").fetchall()
        self.assertGreaterEqual(len(rows), 2)
        self.assertEqual(len({r['salt'] for r in rows}), len(rows))
        for r in rows:
            self.assertEqual(r['iterations'], 600000)
            self.assertNotEqual(r['password_hash'], self.password)

    def test_demo_login_cannot_enter_persistent_server(self):
        self.assertEqual(self.call('POST', '/api/demo-login', {'role': 'manager'})[0], 404)
        self.assertEqual(self.call('POST', '/api/login', {'username': 'manager', 'password': self.password})[0], 401)

    def test_origin_rejected_before_mutation(self):
        cookie = self.login()
        self.assertEqual(self.call('POST', '/api/logout', {}, cookie, headers={'Origin': 'https://unrelated.invalid'})[0], 403)
        self.assertEqual(self.call('GET', '/api/session', cookie=cookie)[0], 200)

    def test_logout_revokes_session(self):
        cookie = self.login()
        self.assertEqual(self.call('POST', '/api/logout', {}, cookie)[0], 200)
        self.assertEqual(self.call('GET', '/api/session', cookie=cookie)[0], 401)

    def test_disable_revokes_sessions_and_password_reset(self):
        username = 'temporary.test'
        manage.add_user(self.db, username, 'Временный сотрудник', 'vet', self.password)
        cookie = self.login(username)
        manage.update_user(self.db, username, enabled=False)
        self.assertEqual(self.call('GET', '/api/session', cookie=cookie)[0], 401)
        self.assertEqual(self.call('POST', '/api/login', {'username': username, 'password': self.password})[0], 401)
        manage.update_user(self.db, username, enabled=True, password=secrets.token_urlsafe(24))
        self.assertEqual(self.call('POST', '/api/login', {'username': username, 'password': self.password})[0], 401)

    def test_cannot_disable_last_manager(self):
        with self.assertRaises(ValueError):
            manage.update_user(self.db, 'chief.test', enabled=False)

    def test_numeric_enabled_cannot_bypass_last_manager_guard(self):
        with self.assertRaisesRegex(ValueError, 'true или false'):
            manage.update_user(self.db, 'chief.test', enabled=0)
        with closing(manage.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT enabled FROM users WHERE username='chief.test'").fetchone()[0], 1)

    def test_role_change_revokes_existing_session(self):
        username = 'changing.test'
        manage.add_user(self.db, username, 'Смена роли', 'vet', self.password)
        cookie = self.login(username)
        manage.update_user(self.db, username, role='operator')
        self.assertEqual(self.call('GET', '/api/session', cookie=cookie)[0], 401)
        cookie = self.login(username)
        self.assertEqual(self.call('GET', '/api/session', cookie=cookie)[2]['user']['role'], 'operator')

    def test_backup_restore_consistency_and_no_live_sessions(self):
        self.login()
        backup = self.root/'snapshot.sqlite'
        restored = self.root/'restored.sqlite'
        before = manage.verify_database(self.db)
        manifest = manage.backup_database(self.db, backup)
        self.assertEqual(before, manifest['counts'])
        result = manage.restore_database(backup, restored)
        self.assertEqual(result['counts'], before)
        with closing(manage.connect(restored)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT account_type FROM users WHERE username='chief.test'").fetchone()[0], 'personal')

    def test_restore_never_overwrites_existing_database(self):
        destination = self.root/'occupied.sqlite'
        destination.write_bytes(b'important-existing-content')
        with self.assertRaises(ValueError):
            manage.restore_database(self.root/'not-needed.sqlite', destination)
        self.assertEqual(destination.read_bytes(), b'important-existing-content')

    def test_backup_checksum_tampering_rejected(self):
        backup = self.root/'tamper.sqlite'
        manage.backup_database(self.db, backup)
        metadata = Path(str(backup)+'.json')
        info = json.loads(metadata.read_text(encoding='utf-8')); info['sha256'] = '0'*64
        metadata.write_text(json.dumps(info), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Контрольная сумма'):
            manage.restore_database(backup, self.root/'tamper-restored.sqlite')
        self.assertFalse((self.root/'tamper-restored.sqlite').exists())

    def test_manifest_count_mismatch_leaves_no_restore_output(self):
        backup = self.root/'counts-tamper.sqlite'
        destination = self.root/'counts-restored.sqlite'
        manage.backup_database(self.db, backup)
        manifest_path = Path(str(backup)+'.json')
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['counts']['animals'] += 1
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Восстановление не начато'):
            manage.restore_database(backup, destination)
        self.assertFalse(destination.exists())
        self.assertFalse(Path(str(destination)+'.json').exists())

    def test_invalid_manifest_shape_does_not_create_output(self):
        backup = self.root/'invalid-manifest.sqlite'
        destination = self.root/'invalid-manifest-restored.sqlite'
        manage.backup_database(self.db, backup)
        Path(str(backup)+'.json').write_text('[]', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Некорректный манифест'):
            manage.restore_database(backup, destination)
        self.assertFalse(destination.exists())

    def test_prepare_does_not_modify_unrelated_sqlite_file(self):
        unrelated = self.root/'unrelated.sqlite'
        with closing(sqlite3.connect(unrelated)) as db, db:
            db.execute('CREATE TABLE unrelated(value TEXT)')
            db.execute("INSERT INTO unrelated VALUES('preserve')")
        before = unrelated.read_bytes()
        with self.assertRaisesRegex(ValueError, 'не база BoviID'):
            manage.prepare_database(unrelated)
        self.assertEqual(unrelated.read_bytes(), before)

    def test_same_persistent_database_after_server_restart(self):
        cookie = self.login()
        with closing(manage.connect(self.db)) as db, db:
            app.audit(db, 'chief.test', 'Проверка перезапуска', {'persistent': True})
        another = PilotHTTPServer(('127.0.0.1', 0), self.db)
        worker = threading.Thread(target=another.serve_forever, daemon=True); worker.start()
        try:
            self.assertEqual(self.call('GET', '/api/session', cookie=cookie, server=another)[0], 200)
            rows = self.call('GET', '/api/audit', cookie=cookie, server=another)[2]['items']
            self.assertTrue(any(r['action'] == 'Проверка перезапуска' for r in rows))
        finally:
            another.shutdown(); another.server_close(); worker.join()

    def test_https_proxy_origin_and_cookie(self):
        secured = PilotHTTPServer(('127.0.0.1', 0), self.db, 'https://pilot.example.test')
        worker = threading.Thread(target=secured.serve_forever, daemon=True); worker.start()
        try:
            headers = {'Host': 'pilot.example.test', 'Origin': 'https://pilot.example.test'}
            status, received, data = self.call('POST', '/api/login', {'username': 'chief.test', 'password': self.password}, server=secured, headers=headers)
            self.assertEqual(status, 200, data)
            self.assertIn('; Secure', received['Set-Cookie'])
            self.assertIn('Strict-Transport-Security', received)
            self.assertEqual(self.call('GET', '/api/config', server=secured)[0], 400)
        finally:
            secured.shutdown(); secured.server_close(); worker.join()

    def test_external_bind_requires_https_origin(self):
        with self.assertRaises(ValueError):
            PilotHTTPServer(('0.0.0.0', 0), self.db)
        with self.assertRaises(ValueError):
            PilotHTTPServer(('127.0.0.1', 0), self.db, 'http://public.example.test')


if __name__ == '__main__':
    unittest.main()
