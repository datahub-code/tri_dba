#!/usr/bin/env python3
"""Redshift provisioned: database/schema/table DDL export and safe restore.
Requires: pip install psycopg2-binary
Password: REDSHIFT_PASSWORD environment variable, or interactive prompt.
"""
import argparse
import getpass
import json
import logging
import os
from pathlib import Path
import re
import sys
from datetime import datetime, timezone

try:
    import psycopg2
    from psycopg2 import sql
except ImportError:
    sys.exit('Install dependency: pip install psycopg2-binary')

log = logging.getLogger('redshift_ddl')

def quote(s):
    return '"' + s.replace('"', '""') + '"'

def key(s):
    return s.encode('utf-8').hex()

def save(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')

def connect(args, database=None):
    password = os.environ.get('REDSHIFT_PASSWORD')
    if password is None:
        if not hasattr(args, '_password'):
            args._password = getpass.getpass('Redshift password: ')
        password = args._password
    return psycopg2.connect(host=args.host, port=args.port,
        dbname=database or args.database, user=args.user, password=password,
        sslmode=args.sslmode, connect_timeout=15)

def query(conn, statement, params=None):
    with conn.cursor() as cur:
        cur.execute(statement, params)
        return cur.fetchall()

def execute(conn, statement):
    with conn.cursor() as cur:
        cur.execute(statement)

def backup(args):
    root = Path(args.output).resolve()
    if root.exists() and any(root.iterdir()):
        raise RuntimeError('Output folder must be empty. Choose a new folder.')
    root.mkdir(parents=True, exist_ok=True)
    manifest = {'version': 1, 'created_utc': datetime.now(timezone.utc).isoformat(),
                'source_host': args.host, 'databases': []}
    with connect(args) as conn:
        conn.autocommit = True
        dbs = [r[0] for r in query(conn,
            "SELECT database_name FROM svv_redshift_databases WHERE database_type='local' ORDER BY 1")]
    if args.only_database:
        missing = set(args.only_database) - set(dbs)
        if missing:
            raise RuntimeError('Databases not accessible: ' + ', '.join(sorted(missing)))
        dbs = [d for d in dbs if d in args.only_database]
    if not dbs:
        raise RuntimeError('No local databases found')
    db_script = ['-- Database names only; excludes ownership and special options.\n']
    schema_script = ['-- REFERENCE ONLY: schemas belong to different databases.\n']
    for db in dbs:
        log.info('Exporting %s', db)
        prefix = Path('databases') / key(db)
        db_script.append('CREATE DATABASE ' + quote(db) + ';\n')
        entry = {'name': db, 'schemas': []}
        schema_lines = ['-- Connect to ' + quote(db) + ' before running.\n']
        with connect(args, db) as conn:
            conn.autocommit = True
            schemas = [r[0] for r in query(conn,
                "SELECT nspname FROM pg_namespace WHERE LEFT(nspname, 3) <> 'pg_' "
                "AND nspname <> 'information_schema' ORDER BY nspname")]
            for schema in schemas:
                if schema != 'public':
                    stmt = 'CREATE SCHEMA ' + quote(schema) + ';'
                    schema_lines.append(stmt + '\n')
                    schema_script.append('-- DATABASE: ' + db + '\n' + stmt + '\n')
                sch = {'name': schema, 'tables': []}
                tables = query(conn, "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema=%s AND table_type='BASE TABLE' ORDER BY table_name", (schema,))
                for (table,) in tables:
                    with conn.cursor() as cur:
                        cur.execute(sql.SQL('SHOW TABLE {}.{}').format(
                            sql.Identifier(schema), sql.Identifier(table)))
                        ddl = '\n'.join(str(r[0]) for r in cur.fetchall()).strip()
                    if not ddl.upper().startswith('CREATE TABLE'):
                        raise RuntimeError('Unexpected SHOW TABLE output for ' + db + '.' + schema + '.' + table)
                    relative = prefix / 'tables' / key(schema) / (key(table) + '.sql')
                    save(root / relative, ddl.rstrip('; \n') + ';\n')
                    sch['tables'].append({'name': table, 'file': str(relative)})
                entry['schemas'].append(sch)
        save(root / prefix / 'schemas.sql', ''.join(schema_lines))
        manifest['databases'].append(entry)
    save(root / '00_all_databases.sql', ''.join(db_script))
    save(root / '01_all_schemas.sql', ''.join(schema_script))
    save(root / 'manifest.json', json.dumps(manifest, indent=2) + '\n')
    log.info('Complete: %d databases, %d tables in %s', len(dbs),
        sum(len(s['tables']) for d in manifest['databases'] for s in d['schemas']), root)

def read_safe(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise RuntimeError('Unsafe path in manifest: ' + name)
    return path.read_text(encoding='utf-8')

def restore(args):
    root = Path(args.input).resolve()
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('version') != 1:
        raise RuntimeError('Unsupported manifest version')
    dbs = manifest['databases']
    if args.only_database:
        dbs = [d for d in dbs if d['name'] in args.only_database]
    if not dbs:
        raise RuntimeError('No matching databases in backup')
    if not args.apply:
        log.warning('DRY RUN: nothing will be changed. Use --apply to execute.')
    with connect(args) as admin:
        admin.autocommit = True
        for db_entry in dbs:
            db = db_entry['name']
            present = bool(query(admin, 'SELECT 1 FROM pg_database WHERE datname=%s', (db,)))
            if present and not args.allow_existing:
                log.warning('SKIP existing database %s (use --allow-existing to add missing objects)', db)
                continue
            if not present:
                log.info('%s CREATE DATABASE %s', 'APPLY' if args.apply else 'PLAN', db)
                if args.apply:
                    execute(admin, 'CREATE DATABASE ' + quote(db))
            if not args.apply and not present:
                for sch in db_entry['schemas']:
                    log.info('PLAN %s.%s: %d tables', db, sch['name'], len(sch['tables']))
                continue
            with connect(args, db) as conn:
                conn.autocommit = True
                for sch in db_entry['schemas']:
                    schema = sch['name']
                    exists = bool(query(conn, 'SELECT 1 FROM pg_namespace WHERE nspname=%s', (schema,)))
                    if not exists and schema != 'public':
                        log.info('%s CREATE SCHEMA %s.%s', 'APPLY' if args.apply else 'PLAN', db, schema)
                        if args.apply:
                            execute(conn, 'CREATE SCHEMA ' + quote(schema))
                    for table in sch['tables']:
                        name = table['name']
                        exists = bool(query(conn, 'SELECT 1 FROM information_schema.tables '
                            'WHERE table_schema=%s AND table_name=%s', (schema, name)))
                        if exists:
                            log.info('SKIP existing %s.%s.%s', db, schema, name)
                            continue
                        ddl = read_safe(root, table['file'])
                        if not re.match(r'^\s*CREATE\s+TABLE\b', ddl, re.I):
                            raise RuntimeError('Invalid table DDL: ' + table['file'])
                        log.info('%s CREATE TABLE %s.%s.%s', 'APPLY' if args.apply else 'PLAN', db, schema, name)
                        if args.apply:
                            execute(conn, ddl)
    log.info('Restore %s', 'finished' if args.apply else 'preview finished')

def main():
    parser = argparse.ArgumentParser(description='Redshift Provisioned DDL backup/restore, no data')
    subs = parser.add_subparsers(dest='action', required=True)
    for action in ('backup', 'restore'):
        p = subs.add_parser(action)
        p.add_argument('--host', required=True)
        p.add_argument('--port', type=int, default=5439)
        p.add_argument('--database', default='dev')
        p.add_argument('--user', required=True)
        p.add_argument('--sslmode', default='require', choices=['require', 'verify-ca', 'verify-full'])
        p.add_argument('--only-database', action='append')
        if action == 'backup':
            p.add_argument('--output', required=True)
        else:
            p.add_argument('--input', required=True)
            p.add_argument('--apply', action='store_true')
            p.add_argument('--allow-existing', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        (backup if args.action == 'backup' else restore)(args)
    except Exception as exc:
        log.error('%s', exc)
        sys.exit(1)

if __name__ == '__main__':
    main()
