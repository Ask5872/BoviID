"""Offline administration: personal accounts, consistent backups and safe restore.

Passwords are read interactively or from stdin, never command-line arguments.
Restore always creates a NEW database; it never overwrites a running database.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone

import app

ITERATIONS = 600_000
USERNAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@-]{2,63}\Z')


def auth_schema(db):
    columns = {r[1] for r in db.execute('PRAGMA table_info(users)')}
    for name, spec in [('enabled', 'INTEGER NOT NULL DEFAULT 1'),
                       ('iterations', 'INTEGER NOT NULL DEFAULT 200000'),
                       ('account_type', "TEXT NOT NULL DEFAULT 'legacy'")]:
        if name not in columns:
            db.execute(f'ALTER TABLE users ADD COLUMN {name} {spec}')
    db.execute('CREATE INDEX IF NOT EXISTS ix_sessions_username ON sessions(username)')


def prepare_database(path):
    path = Path(path).resolve()
    if not path.is_file():
        raise ValueError('База не найдена. Сначала выполните init-demo или импорт Excel.')
    # Refuse an unrelated/corrupt SQLite file before creating any application
    # tables or changing its journal mode.
    verify_database(path)
    context = app.DB_OVERRIDE.set(path)
    try:
        app.init_app(create_demo_users=False)
        with app.connect() as db:
            auth_schema(db)
    finally:
        app.DB_OVERRIDE.reset(context)
    return path


def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def password_hash(password):
    if not isinstance(password, str) or len(password) < 12 or len(password) > 256:
        raise ValueError('Пароль должен содержать от 12 до 256 символов.')
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), ITERATIONS).hex()
    return salt, digest


def add_user(path, username, name, role, password):
    if not USERNAME.fullmatch(username or ''):
        raise ValueError('Логин: 3–64 латинских символа, цифры, точка, _, @ или дефис.')
    if role not in app.ROLES or not str(name).strip() or len(name) > 120:
        raise ValueError('Укажите имя сотрудника и допустимую роль.')
    salt, digest = password_hash(password)
    with closing(connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM users WHERE username=?', (username,)).fetchone():
            raise ValueError('Логин уже существует. Для смены пароля используйте user-password.')
        db.execute('INSERT INTO users(username,name,role,salt,password_hash,enabled,iterations,account_type) VALUES(?,?,?,?,?,1,?,?)',
                   (username, name.strip(), role, salt, digest, ITERATIONS, 'personal'))
        app.audit(db, 'Администратор CLI', 'Создание сотрудника', {'username': username, 'name': name.strip(), 'role': role})


def update_user(path, username, *, password=None, enabled=None, role=None):
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError('Состояние доступа должно быть true или false.')
    credentials = password_hash(password) if password is not None else None
    if role is not None and role not in app.ROLES:
        raise ValueError('Неизвестная роль.')
    with closing(connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT * FROM users WHERE username=? AND account_type='personal'", (username,)).fetchone()
        if not row:
            raise ValueError('Персональная учётная запись не найдена.')
        if row['enabled'] and row['role'] == 'manager' and (enabled is False or role not in (None, 'manager')):
            others = db.execute("SELECT COUNT(*) FROM users WHERE account_type='personal' AND enabled=1 AND role='manager' AND username<>?", (username,)).fetchone()[0]
            if not others:
                raise ValueError('Нельзя отключить или понизить последнего руководителя.')
        changes = {'username': username}
        if credentials:
            db.execute('UPDATE users SET salt=?,password_hash=?,iterations=? WHERE username=?', (*credentials, ITERATIONS, username))
            changes['password_changed'] = True
        if enabled is not None:
            db.execute('UPDATE users SET enabled=? WHERE username=?', (int(enabled), username))
            changes['enabled'] = enabled
        if role is not None:
            db.execute('UPDATE users SET role=? WHERE username=?', (role, username))
            changes['role'] = role
        db.execute('DELETE FROM sessions WHERE username=?', (username,))
        app.audit(db, 'Администратор CLI', 'Изменение доступа сотрудника', changes)


def verify_database(path):
    """Read-only integrity check. Does not run migrations or alter source."""
    path = Path(path).resolve()
    if not path.is_file():
        raise ValueError('Файл базы не найден.')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Проверка целостности SQLite не пройдена.')
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Нарушены связи базы данных.')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {'animals', 'events', 'import_meta', 'source_records'}
        if not required <= tables:
            raise ValueError('Это не база BoviID.')
        return {name: db.execute('SELECT COUNT(*) FROM ' + name).fetchone()[0]
                for name in ('animals', 'events', 'source_records', 'quarantine', 'users', 'audit') if name in tables}


def backup_database(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if destination.exists() or Path(str(destination) + '.json').exists() or source == destination:
        raise ValueError('Выберите новое имя резервной копии; существующие файлы не заменяются.')
    verify_database(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents overwriting an unrelated file after the check.
    with destination.open('xb'):
        pass
    try:
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(destination)) as dst:
            src.backup(dst)
            tables = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'sessions' in tables:
                dst.execute('DELETE FROM sessions')
                dst.commit()
            dst.execute('PRAGMA journal_mode=DELETE')
        counts = verify_database(destination)
        manifest = {'format': 'boviid-sqlite-backup-v1', 'created_at': datetime.now(timezone.utc).isoformat(),
                    'sha256': hashlib.sha256(destination.read_bytes()).hexdigest(), 'counts': counts,
                    'sessions_removed': True}
        with Path(str(destination) + '.json').open('x', encoding='utf-8') as out:
            json.dump(manifest, out, ensure_ascii=False, indent=2)
        return manifest
    except BaseException:
        # Only this function's newly created file, never the source, is removed.
        destination.unlink(missing_ok=True)
        raise


def restore_database(backup, destination):
    backup, destination = Path(backup).resolve(), Path(destination).resolve()
    if destination.exists() or backup == destination:
        raise ValueError('Восстановление допускается только в новый файл базы.')
    manifest = json.loads(Path(str(backup) + '.json').read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or not isinstance(manifest.get('counts'), dict):
        raise ValueError('Некорректный манифест резервной копии.')
    if any(not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, int) or value < 0
           for key, value in manifest['counts'].items()):
        raise ValueError('Некорректные количества записей в манифесте.')
    if manifest.get('format') != 'boviid-sqlite-backup-v1' or not secrets.compare_digest(
            hashlib.sha256(backup.read_bytes()).hexdigest(), str(manifest.get('sha256', ''))):
        raise ValueError('Контрольная сумма резервной копии не совпадает.')
    actual_counts = verify_database(backup)
    if actual_counts != manifest['counts']:
        raise ValueError('Число записей резервной копии не совпадает с манифестом. Восстановление не начато.')
    result = backup_database(backup, destination)
    if result['counts'] != manifest['counts']:
        raise ValueError('Число записей восстановленной базы не совпадает с манифестом.')
    return result


def read_password(stdin=False):
    if stdin:
        value = sys.stdin.readline().rstrip('\r\n')
    else:
        value = getpass.getpass('Новый пароль: ')
        if value != getpass.getpass('Повторите пароль: '):
            raise ValueError('Пароли не совпадают.')
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('init-demo', 'migrate', 'check', 'users'):
        p = commands.add_parser(name)
        p.add_argument('--db', type=Path, default=Path('data/pilot.db'))
    for name in ('user-add', 'user-password', 'user-disable', 'user-enable', 'user-role'):
        p = commands.add_parser(name)
        p.add_argument('username')
        p.add_argument('--db', type=Path, default=Path('data/pilot.db'))
        if name in ('user-add', 'user-password'):
            p.add_argument('--password-stdin', action='store_true')
        if name == 'user-add':
            p.add_argument('--name', required=True)
            p.add_argument('--role', choices=app.ROLES, required=True)
        if name == 'user-role':
            p.add_argument('--role', choices=app.ROLES, required=True)
    p = commands.add_parser('backup'); p.add_argument('--db', type=Path, default=Path('data/pilot.db')); p.add_argument('--out', type=Path, required=True)
    p = commands.add_parser('restore'); p.add_argument('--backup', type=Path, required=True); p.add_argument('--db', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'init-demo':
            if args.db.exists():
                raise ValueError('Файл уже существует; init-demo не заменяет существующую базу.')
            from generate_demo import generate_demo
            generate_demo(args.db)
            prepare_database(args.db)
        elif args.command == 'check':
            print(json.dumps(verify_database(args.db), ensure_ascii=False)); return
        elif args.command == 'backup':
            print(json.dumps(backup_database(args.db, args.out), ensure_ascii=False)); return
        elif args.command == 'restore':
            print(json.dumps(restore_database(args.backup, args.db), ensure_ascii=False)); return
        else:
            path = prepare_database(args.db)
            if args.command == 'user-add':
                add_user(path, args.username, args.name, args.role, read_password(args.password_stdin))
            elif args.command == 'user-password':
                update_user(path, args.username, password=read_password(args.password_stdin))
            elif args.command in ('user-disable', 'user-enable'):
                update_user(path, args.username, enabled=args.command == 'user-enable')
            elif args.command == 'user-role':
                update_user(path, args.username, role=args.role)
            elif args.command == 'users':
                with closing(connect(path)) as db:
                    print(json.dumps([dict(r) for r in db.execute("SELECT username,name,role,enabled FROM users WHERE account_type='personal' ORDER BY username")], ensure_ascii=False)); return
        print('Готово. Секреты не записаны в исходный код.')
    except (ValueError, OSError, sqlite3.DatabaseError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
