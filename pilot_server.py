"""Persistent shared BoviID server behind an HTTPS reverse proxy.

Local use: python pilot_server.py --db data/pilot.db
Network use: set PUBLIC_ORIGIN=https://your-domain and bind the internal service.
Users are personal accounts managed with manage.py; demo identities cannot log in.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import logging
import os
from pathlib import Path
import secrets
import signal
import threading
import time
from contextlib import closing
from http.cookies import SimpleCookie, CookieError
from urllib.parse import urlparse

import app
import manage
from public_server import parse_public_origin
from sample_assets import serve_sample


class PilotHandler(app.Handler):
    server_version = 'BoviID/2.0'

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def body(self):
        if not hasattr(self, '_body_cache'):
            self._body_cache = super().body()
        return self._body_cache

    def request_origin(self):
        host = self.headers.get('Host', '')
        configured = self.server.public_origin
        if configured:
            if host.lower() != urlparse(configured).netloc.lower():
                raise app.ApiError(400, 'Недопустимый адрес запроса')
            return configured
        parsed = urlparse('http://' + host)
        try:
            valid = parsed.hostname in ('127.0.0.1', 'localhost', '::1') and parsed.port == self.server.server_port
        except ValueError:
            valid = False
        if not valid:
            raise app.ApiError(400, 'Для сетевого доступа настройте PUBLIC_ORIGIN')
        return 'http://' + host

    def check_origin(self):
        origin = self.headers.get('Origin')
        if (origin and origin != self.request_origin()) or self.headers.get('Sec-Fetch-Site') == 'cross-site':
            self.body()
            raise app.ApiError(403, 'Запрос с другого сайта запрещён')

    def reply(self, value, status=200, content_type='application/json; charset=utf-8', headers=None):
        headers = dict(headers or {})
        if (self.server.public_origin or '').startswith('https://'):
            headers['Strict-Transport-Security'] = 'max-age=31536000'
            cookie = headers.get('Set-Cookie')
            if cookie and '; Secure' not in cookie:
                headers['Set-Cookie'] = cookie + '; Secure'
        return super().reply(value, status, content_type, headers)

    def user(self, db):
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', ''))
            token = cookie['passport_session'].value
        except (KeyError, ValueError, CookieError):
            raise app.ApiError(401, 'Войдите под персональной учётной записью')
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        row = db.execute("SELECT u.username,u.name,u.role FROM sessions s JOIN users u ON u.username=s.username WHERE s.token_hash=? AND s.expires>? AND u.enabled=1 AND u.account_type='personal'",
                         (token_hash, time.time())).fetchone()
        if not row:
            raise app.ApiError(401, 'Сессия завершена или доступ сотрудника отключён')
        return dict(row)

    def login(self, db):
        payload = self.json_body()
        username, password = payload.get('username'), payload.get('password')
        if not isinstance(username, str) or not isinstance(password, str) or len(username) > 64 or len(password) > 256:
            raise app.ApiError(400, 'Некорректные данные входа')
        key = (self.client_address[0], username)
        stamp = time.time()
        with app.LOGIN_LOCK:
            if len(app.LOGIN_ATTEMPTS) > 10000:
                stale = [k for k, v in app.LOGIN_ATTEMPTS.items() if not v or max(v) < stamp-60]
                for old in stale:
                    app.LOGIN_ATTEMPTS.pop(old, None)
                if len(app.LOGIN_ATTEMPTS) > 10000:
                    raise app.ApiError(429, 'Повторите вход через минуту')
            attempts = [t for t in app.LOGIN_ATTEMPTS.get(key, []) if t > stamp-60]
            app.LOGIN_ATTEMPTS[key] = attempts
            if len(attempts) >= 8:
                raise app.ApiError(429, 'Слишком много попыток. Повторите через минуту')
        row = db.execute("SELECT * FROM users WHERE username=? AND enabled=1 AND account_type='personal'", (username,)).fetchone()
        salt = bytes.fromhex(row['salt']) if row else b'boviid-unknown-account'
        iterations = row['iterations'] if row else manage.ITERATIONS
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations).hex()
        if not row or not hmac.compare_digest(digest, row['password_hash']):
            with app.LOGIN_LOCK:
                app.LOGIN_ATTEMPTS[key].append(stamp)
            raise app.ApiError(401, 'Неверный логин или пароль')
        # A fresh login rotates this browser's previous session.
        try:
            previous = SimpleCookie(self.headers.get('Cookie', ''))['passport_session'].value
            db.execute('DELETE FROM sessions WHERE token_hash=?', (hashlib.sha256(previous.encode()).hexdigest(),))
        except (KeyError, ValueError, CookieError):
            pass
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM sessions WHERE expires<?', (stamp,))
        db.execute('INSERT INTO sessions(token_hash,username,expires) VALUES(?,?,?)',
                   (hashlib.sha256(token.encode()).hexdigest(), username, stamp+8*3600))
        app.audit(db, username, 'Вход сотрудника', {'role': row['role']})
        db.commit()
        with app.LOGIN_LOCK:
            app.LOGIN_ATTEMPTS.pop(key, None)
        return self.reply({'user': {k: row[k] for k in ('username', 'name', 'role')}, 'roles': app.ROLES},
                          headers={'Set-Cookie': f'passport_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800'})

    def dispatch(self, method):
        context = app.DB_OVERRIDE.set(self.server.database_path)
        try:
            if self.headers.get('Transfer-Encoding'):
                raise app.ApiError(400, 'Передача запроса частями не поддерживается')
            self.request_origin()
            path = urlparse(self.path).path
            if method == 'GET' and serve_sample(self, path):
                return
            if method == 'GET' and path == '/healthz':
                with app.connect() as db:
                    db.execute('SELECT 1 FROM animals LIMIT 1').fetchone()
                return self.reply({'status': 'ok', 'mode': 'persistent'})
            if method == 'GET' and path == '/api/config':
                return self.reply({'public_demo': False, 'storage': 'server', 'storage_mode': 'persistent',
                                   'roles': app.ROLES, 'session_hours': 8, 'import_available': True,
                                   'personal_accounts': True})
            if path.startswith('/api/demo-'):
                if method == 'POST':
                    self.body()
                raise app.ApiError(404, 'Демонстрационные сессии в постоянном режиме отключены')
            return super().dispatch(method)
        except app.ApiError as error:
            if method == 'POST' and not hasattr(self, '_body_cache'):
                try:
                    self.body()
                except (app.ApiError, OSError, TimeoutError):
                    pass
            return self.reply({'error': error.message}, error.status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            app.DB_OVERRIDE.reset(context)


class PilotHTTPServer(app.ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True
    request_queue_size = 32

    def __init__(self, address, database_path, public_origin=None, *, require_manager=True):
        self.public_origin = parse_public_origin(public_origin)
        if address[0] not in ('127.0.0.1', 'localhost', '::1') and not self.public_origin:
            raise ValueError('Сетевой запуск требует PUBLIC_ORIGIN=https://ваш-домен')
        self.database_path = manage.prepare_database(database_path)
        with closing(manage.connect(self.database_path)) as db:
            if require_manager and not db.execute("SELECT 1 FROM users WHERE account_type='personal' AND enabled=1 AND role='manager' LIMIT 1").fetchone():
                raise ValueError('Сначала создайте персонального руководителя: python manage.py user-add ... --role manager')
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(address, PilotHandler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=Path(os.getenv('BOVIID_DB', 'data/pilot.db')))
    parser.add_argument('--host', default=os.getenv('BOVIID_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.getenv('PORT', '8765')))
    parser.add_argument('--origin', default=os.getenv('PUBLIC_ORIGIN'))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    server = PilotHTTPServer((args.host, args.port), args.db, args.origin)

    def stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    print(f'BoviID: {server.public_origin or "http://127.0.0.1:"+str(server.server_port)}', flush=True)
    print('Постоянная общая база. Вход только под персональными учётными записями.', flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
