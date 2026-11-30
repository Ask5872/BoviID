"""Public synthetic demo with an independent, expiring SQLite DB per browser.

Run `python public_server.py`; PORT defaults to 8765. Public HTTPS hosting must
set PUBLIC_ORIGIN (or RENDER_EXTERNAL_URL). No production dataset is opened.
Password login and XLSX upload are intentionally unavailable in this demo.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import signal
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import urlparse

import app
from sample_assets import serve_sample

SESSION_TTL = 8 * 60 * 60
MAX_SESSIONS = 200
MAX_SESSION_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024
TOKEN_PATTERN = re.compile(r'[A-Za-z0-9_-]{43}\Z')
ROLE_USER = {role: username for username, (_, role) in app.USERS.items()}


@dataclass
class DemoSession:
    path: Path
    username: str
    role: str
    expires: float
    active: int = 0
    revoked: bool = False


class DemoStore:
    """Bounded, thread-safe lifetime management; tokens never become paths."""
    def __init__(self, *, baseline_factory=None, runtime_parent=None,
                 max_sessions=MAX_SESSIONS, ttl=SESSION_TTL,
                 max_session_bytes=MAX_SESSION_BYTES, max_total_bytes=MAX_TOTAL_BYTES):
        if not 1 <= max_sessions <= MAX_SESSIONS or not 1 <= ttl <= SESSION_TTL:
            raise ValueError('Session count/TTL exceed demo limits')
        if not 1 <= max_session_bytes <= MAX_SESSION_BYTES or not 1 <= max_total_bytes <= MAX_TOTAL_BYTES:
            raise ValueError('Storage settings exceed demo limits')
        self.max_sessions, self.ttl = max_sessions, ttl
        self.max_session_bytes, self.max_total_bytes = max_session_bytes, max_total_bytes
        self.lock = threading.RLock()
        self.sessions = {}
        self.creation_times = []
        self._temporary = tempfile.TemporaryDirectory(prefix='boviid-demo-', dir=runtime_parent)
        self.root = Path(self._temporary.name).resolve()
        self.baseline = self.root / 'baseline.sqlite'
        self.stop_event = threading.Event()
        self.closed = False
        try:
            if baseline_factory is None:
                from generate_demo import generate_demo
                baseline_factory = generate_demo
            baseline_factory(self.baseline)
            override = app.DB_OVERRIDE.set(self.baseline)
            try:
                app.init_app(password=secrets.token_urlsafe(48))
                with app.connect() as db:
                    db.execute('DELETE FROM sessions')
                    db.execute('DELETE FROM audit')
                    self.as_of = app.meta(db).get('as_of')
            finally:
                app.DB_OVERRIDE.reset(override)
            if self.baseline.stat().st_size > self.max_session_bytes:
                raise ValueError('Synthetic baseline exceeds session storage limit')
        except BaseException:
            self._temporary.cleanup()
            raise
        self.cleaner = threading.Thread(target=self._clean_loop, name='demo-session-cleaner', daemon=True)
        self.cleaner.start()

    def _clean_loop(self):
        while not self.stop_event.wait(60):
            with self.lock:
                self._cleanup_locked()

    @staticmethod
    def token_hash(token):
        if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
            return None
        return hashlib.sha256(token.encode('ascii')).hexdigest()

    @staticmethod
    def _size(path):
        return sum(p.stat().st_size for p in (path, Path(str(path)+'-wal'), Path(str(path)+'-shm'))
                   if p.exists())

    def _total_size_locked(self):
        return self._size(self.baseline) + sum(self._size(s.path) for s in self.sessions.values())

    def _remove_locked(self, key):
        session = self.sessions.pop(key)
        # Only generated filenames retained in this process can be deleted.
        for path in (session.path, Path(str(session.path)+'-wal'), Path(str(session.path)+'-shm')):
            if path.parent.resolve() != self.root:
                raise RuntimeError('Invalid session storage path')
            path.unlink(missing_ok=True)

    def _cleanup_locked(self):
        for key, session in list(self.sessions.items()):
            if not session.active and (session.revoked or session.expires <= time.time()):
                self._remove_locked(key)

    def create(self, role, replace_token=None):
        if not isinstance(role, str) or role not in ROLE_USER:
            raise app.ApiError(400, 'Выберите одну из доступных демонстрационных ролей')
        with self.lock:
            if self.closed:
                raise app.ApiError(503, 'Демонстрация перезапускается. Повторите запрос позже')
            self._cleanup_locked()
            old_key = self.token_hash(replace_token)
            old = self.sessions.get(old_key)
            if old and not old.active:
                self._remove_locked(old_key)
            self.creation_times = [stamp for stamp in self.creation_times if stamp > time.time()-60]
            if len(self.creation_times) >= 60:
                raise app.ApiError(429, 'Слишком много запусков демонстрации. Повторите через минуту')
            if len(self.sessions) >= self.max_sessions:
                raise app.ApiError(429, 'Все демонстрационные сессии заняты. Повторите позже')
            if self._total_size_locked() + self._size(self.baseline) > self.max_total_bytes:
                raise app.ApiError(507, 'Достигнут лимит временного хранилища демонстрации')
            token = secrets.token_urlsafe(32)
            key = self.token_hash(token)
            while key in self.sessions:
                token = secrets.token_urlsafe(32)
                key = self.token_hash(token)
            path = self.root / (key + '.sqlite')
            expiry = time.time() + self.ttl
            username = ROLE_USER[role]
            try:
                with closing(sqlite3.connect(self.baseline)) as source, closing(sqlite3.connect(path)) as target:
                    source.backup(target)
                    target.execute('PRAGMA journal_mode=DELETE')
                    with target:
                        target.execute('INSERT INTO sessions VALUES(?,?,?)', (key, username, expiry))
                        app.audit(target, username, 'Начало демонстрации', {'role': role, 'synthetic': True})
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            self.sessions[key] = DemoSession(path, username, role, expiry)
            self.creation_times.append(time.time())
            if old:
                old.revoked = True
            return token, {'username': username, 'name': app.USERS[username][0], 'role': role}

    @contextmanager
    def lease(self, token, *, writing=False):
        key = self.token_hash(token)
        with self.lock:
            self._cleanup_locked()
            session = self.sessions.get(key)
            if not session or session.revoked or session.expires <= time.time():
                raise app.ApiError(401, 'Начните новую демонстрационную сессию')
            if writing and (self._size(session.path) + MAX_REQUEST_BYTES > self.max_session_bytes
                            or self._total_size_locked() + MAX_REQUEST_BYTES > self.max_total_bytes):
                raise app.ApiError(507, 'Лимит демонстрационных записей исчерпан. Сбросьте демонстрацию')
            session.active += 1
        try:
            yield session
        finally:
            with self.lock:
                session.active -= 1
                self._cleanup_locked()

    def revoke(self, token):
        key = self.token_hash(token)
        with self.lock:
            if key in self.sessions:
                self.sessions[key].revoked = True
            self._cleanup_locked()

    def close(self):
        self.stop_event.set()
        self.cleaner.join(timeout=2)
        with self.lock:
            self.closed = True
            for session in self.sessions.values():
                session.revoked = True
            self._cleanup_locked()
            if any(s.active for s in self.sessions.values()):
                raise RuntimeError('Close the HTTP server before the demo store')
            self._temporary.cleanup()


def parse_public_origin(value):
    if not value:
        return None
    parsed = urlparse(value)
    if (parsed.scheme not in ('https', 'http') or not parsed.netloc or parsed.username
            or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
        raise ValueError('PUBLIC_ORIGIN must be an origin such as https://demo.example.com')
    if parsed.scheme != 'https' and parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('Public origins require HTTPS')
    return f'{parsed.scheme}://{parsed.netloc}'.rstrip('/')


class PublicHandler(app.Handler):
    server_version = 'BoviidDemo/1.0'

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def body(self):
        if hasattr(self, '_body_cache'):
            return self._body_cache
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise app.ApiError(400, 'Некорректный размер запроса')
        if length < 0 or length > MAX_REQUEST_BYTES:
            raise app.ApiError(413, 'В публичной демонстрации доступны только небольшие формы событий')
        self._body_cache = super().body()
        return self._body_cache

    def request_origin(self):
        configured = self.server.public_origin
        host = self.headers.get('Host', '')
        if configured:
            if host.lower() != urlparse(configured).netloc.lower():
                raise app.ApiError(400, 'Недопустимый адрес запроса')
            return configured
        # Forwarded headers are not trusted. Remote hosting must supply its
        # origin through the deployment environment, never through the client.
        parsed = urlparse('http://' + host)
        if parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise app.ApiError(400, 'Для внешнего доступа настройте PUBLIC_ORIGIN')
        return 'http://' + host

    def check_origin(self):
        expected = self.request_origin()
        origin = self.headers.get('Origin')
        if (origin and origin != expected) or self.headers.get('Sec-Fetch-Site') == 'cross-site':
            self.body()
            raise app.ApiError(403, 'Запрос с другого сайта запрещён')

    def session_token(self):
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', ''))
            return cookie['passport_session'].value if 'passport_session' in cookie else None
        except (CookieError, ValueError):
            return None

    def cookie_header(self, token='', *, clear=False):
        secure = '; Secure' if (self.server.public_origin or '').startswith('https://') else ''
        age = 0 if clear else self.server.demo_store.ttl
        return f'passport_session={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={age}{secure}'

    def dispatch(self, method):
        try:
            path = urlparse(self.path).path
            if method == 'GET' and path == '/healthz':
                return self.reply({'status': 'ok'})
            if self.headers.get('Transfer-Encoding'):
                raise app.ApiError(400, 'Передача запроса частями не поддерживается')
            self.request_origin()
            if method == 'GET' and serve_sample(self, path):
                return
            if method == 'POST':
                self.check_origin()
            store = self.server.demo_store
            if method == 'GET' and path == '/api/config':
                return self.reply({'public_demo': True, 'storage': 'server', 'storage_mode': 'server_session',
                                   'as_of': store.as_of, 'roles': app.ROLES,
                                   'session_hours': store.ttl / 3600, 'import_available': False,
                                   'data_note': 'Синтетические данные. Отдельная временная база для вашего браузера.'})
            token = self.session_token()
            if method == 'POST' and path == '/api/demo-login':
                payload = self.json_body()
                new_token, user = store.create(payload.get('role'), replace_token=token)
                return self.reply({'user': user, 'roles': app.ROLES, 'public_demo': True},
                                  headers={'Set-Cookie': self.cookie_header(new_token)})
            if method == 'POST' and path in ('/api/demo-reset', '/api/logout'):
                self.body()
                with store.lease(token):
                    store.revoke(token)
                return self.reply({'ok': True, 'reset': path == '/api/demo-reset'},
                                  headers={'Set-Cookie': self.cookie_header(clear=True)})
            if path in ('/api/login', '/api/import') or path.startswith('/api/import/'):
                if method == 'POST':
                    self.body()
                raise app.ApiError(403, 'В публичной демонстрации вход выполняется выбором роли; импорт доступен только в локальной версии')
            if not path.startswith('/api/'):
                if method == 'GET':
                    return super().dispatch(method)
                self.body()
                raise app.ApiError(404, 'Маршрут не найден')
            with store.lease(token, writing=method == 'POST' and path != '/api/logout') as session:
                override = app.DB_OVERRIDE.set(session.path)
                try:
                    result = super().dispatch(method)
                finally:
                    app.DB_OVERRIDE.reset(override)
                return result
        except app.ApiError as error:
            # Drain bounded POST bodies before closing HTTP/1.0 connections;
            # otherwise Windows clients can receive a reset instead of JSON.
            if method == 'POST' and not hasattr(self, '_body_cache'):
                try:
                    self.body()
                except (app.ApiError, TimeoutError, OSError):
                    pass
            self.reply({'error': error.message}, error.status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            logging.exception('Public demo request failed')
            self.reply({'error': 'Не удалось обработать запрос. Попробуйте начать демонстрацию заново.'}, 500)


class PublicHTTPServer(app.ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True
    request_queue_size = 32

    def __init__(self, address, store, public_origin=None):
        self.demo_store = store
        self.public_origin = parse_public_origin(public_origin)
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(address, PublicHandler)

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
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    origin = os.environ.get('PUBLIC_ORIGIN') or os.environ.get('RENDER_EXTERNAL_URL')
    # Validate deployment configuration before generating any runtime files.
    origin = parse_public_origin(origin)
    port = int(os.environ.get('PORT', '8765'))
    if not 1 <= port <= 65535:
        raise SystemExit('PORT must be between 1 and 65535')
    parent = os.environ.get('BOVIID_RUNTIME_DIR') or None
    store = DemoStore(runtime_parent=parent)
    try:
        server = PublicHTTPServer((os.environ.get('BOVIID_BIND', '127.0.0.1'), port), store, origin)
    except BaseException:
        store.close()
        raise

    def stop(signum, frame):
        # shutdown() must run outside the thread running serve_forever().
        threading.Thread(target=server.shutdown, name='demo-shutdown', daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f'Boviid synthetic demo: {origin or "http://127.0.0.1:"+str(port)}', flush=True)
    print('Guest data expires after 8 hours or a restart. No real farm records are loaded.', flush=True)
    try:
        server.serve_forever(poll_interval=0.3)
    finally:
        server.server_close()
        store.close()


if __name__ == '__main__':
    main()
