"""Bounded, local file imports. Each source has its own immutable SQLite database."""
from __future__ import annotations

import csv
import io
import json
import math
import re
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import date, datetime, time, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .profiling import PROFILE_VERSION, profile_database

MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
MAX_COLUMNS = 100
MAX_SHEETS = 12
MAX_CELLS = 1_000_000
MAX_CELL_LENGTH = 4096
DEMO_ID = 'demo'
DEMO_NAME = '电商演示数据'


class SourceError(ValueError):
    pass


class SourceNotFound(SourceError):
    pass


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def identifiers(values, prefix):
    result, used = [], set()
    for i, value in enumerate(values, 1):
        base = re.sub(r'[^\w]', '_', str(value or '').strip(), flags=re.UNICODE).strip('_')[:64]
        if not base or base.lower().startswith('sqlite_'):
            base = f'{prefix}_{i}'
        if base[0].isdigit():
            base = prefix + '_' + base
        name, suffix = base, 2
        while name.casefold() in used:
            name, suffix = f'{base}_{suffix}', suffix + 1
        result.append(name)
        used.add(name.casefold())
    return result


def normalize(v):
    if v is None or v == '':
        return None
    if isinstance(v, (datetime, date, time)):
        v = v.isoformat()
    elif isinstance(v, bool):
        v = '1' if v else '0'
    else:
        v = str(v)
    if len(v) > MAX_CELL_LENGTH or '\x00' in v:
        raise SourceError('单元格过长或包含无效字符。')
    return v


def kind(value):
    if value is None:
        return None
    if re.fullmatch(r'[+-]?(?:0|[1-9][0-9]*)', value):
        if len(value) <= 20 and -(2**53-1) <= int(value) <= 2**53-1:
            return 'INTEGER'
        return 'TEXT'
    if re.fullmatch(r'[+-]?(?:0|[1-9][0-9]*)[.][0-9]+(?:[eE][+-]?[0-9]+)?|[+-]?(?:0|[1-9][0-9]*)[eE][+-]?[0-9]+', value):
        number = float(value)
        if math.isfinite(number):
            return 'REAL'
    return 'TEXT'


def merge_kind(a, b):
    if a is None:
        return b
    if b is None or a == b:
        return a
    return 'TEXT' if 'TEXT' in (a,b) else 'REAL'


def csv_rows(data):
    try:
        decoded = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            decoded = data.decode('gb18030')
        except UnicodeDecodeError:
            raise SourceError('CSV 编码不支持，请保存为 UTF-8 或 GB18030。') from None
    return csv.reader(io.StringIO(decoded, newline=''), strict=True)


def collect(rows, totals):
    iterator = iter(rows)
    header = next(iterator, None)
    if header is None or not (1 <= len(header) <= MAX_COLUMNS):
        raise SourceError('第一行必须是表头，最多 100 列。')
    originals = [normalize(v) or '' for v in header]
    if not any(originals):
        raise SourceError('表头不能为空。')
    names = identifiers(originals, 'column')
    types = [None] * len(names)
    values = []
    for row in iterator:
        totals[0] += 1
        totals[1] += len(row)
        if totals[0] > MAX_ROWS or totals[1] > MAX_CELLS:
            raise SourceError('文件最多包含 50,000 行和 100 万个单元格。')
        if not any(v is not None and v != '' for v in row):
            continue
        if len(row) != len(names):
            raise SourceError('数据行的列数与表头不一致。')
        normalized = [normalize(v) for v in row]
        types = [merge_kind(old,kind(v)) for old,v in zip(types, normalized)]
        values.append(normalized)
    types = [t or 'TEXT' for t in types]
    return [
        {'name': name, 'original_name': original, 'type': t}
        for name,original,t in zip(names, originals,types)
    ], values


class SourceStore:
    def __init__(self, root: Path, demo: Path):
        self.root, self.demo = Path(root), Path(demo)
        self.lock = RLock()

    def _demo(self):
        tables = []
        with closing(sqlite3.connect(self.demo.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
                columns = [{'name':r[1], 'original_name':r[1], 'type':r[2]} for r in db.execute('PRAGMA table_info(' + quote(name) + ')')]
                tables.append({'name':name,'original_name':name,'columns':columns,
                               'row_count':db.execute('SELECT COUNT(*) FROM '+quote(name)).fetchone()[0]})
        return {'id':DEMO_ID,'name':DEMO_NAME,'kind':'demo','archived':False,
                'tables':tables,'table_count':len(tables),'row_count':sum(t['row_count'] for t in tables)}

    def resolve(self, source_id, allow_archived=False):
        with self.lock:
            if source_id == DEMO_ID:
                return self.demo, self._demo()
            if not re.fullmatch(r'[a-f0-9]{32}', source_id or ''):
                raise SourceNotFound('数据源不存在。')
            directory = self.root / source_id
            if not (directory / 'data.db').is_file() or not (directory / 'meta.json').is_file():
                raise SourceNotFound('数据源不存在。')
            meta = json.loads((directory / 'meta.json').read_text(encoding='utf-8'))
            if meta['archived'] and not allow_archived:
                raise SourceError('该数据源已归档，无法用于新会话。')
            return directory / 'data.db', meta

    def list(self):
        with self.lock:
            result = [self._demo()]
            if self.root.exists():
                imported = []
                for directory in self.root.iterdir():
                    if directory.is_dir() and re.fullmatch(r'[a-f0-9]{32}',directory.name):
                        try:
                            imported.append(self.resolve(directory.name, True)[1])
                        except SourceNotFound:
                            pass
                result.extend(sorted(imported,key=lambda m:m['created_at'],reverse=True))
            return [{k:v for k,v in m.items() if k != 'tables'} for m in result]

    @staticmethod
    def clean_name(name):
        name = name.strip()
        if not name or len(name)>80 or any(ord(c)<32 for c in name):
            raise SourceError('数据源名称应为 1–80 个字符。')
        return name

    def import_file(self, filename, data, name=None):
        if not data or len(data)>MAX_BYTES:
            raise SourceError('请选择不超过 10 MiB 的非空文件。')
        filename = re.split(r'[/\\]', filename)[-1]
        suffix = Path(filename).suffix.lower()
        if suffix not in ('.csv','.xlsx'):
            raise SourceError('仅支持 CSV 和 XLSX 文件。')
        name = self.clean_name(name if name else Path(filename).stem[:80])
        source_id = uuid4().hex
        self.root.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.import-',dir=self.root) as temp:
            directory = Path(temp) / source_id
            directory.mkdir()
            tables, totals = [], [0,0]
            def write_table(db, table, original, rows):
                columns, values = collect(rows,totals)
                db.execute('CREATE TABLE ' + quote(table) + ' (' + ','.join(quote(c['name'])+' '+c['type'] for c in columns)+')')
                db.executemany('INSERT INTO '+quote(table)+' VALUES ('+','.join('?' for _ in columns)+')',values)
                tables.append({'name':table,'original_name':original,'columns':columns,'row_count':len(values)})
            try:
                with closing(sqlite3.connect(directory / 'data.db')) as db, db:
                    if suffix == '.csv':
                        write_table(db,identifiers([Path(filename).stem],'table')[0],Path(filename).stem,csv_rows(data))
                    else:
                        from openpyxl import load_workbook
                        with zipfile.ZipFile(io.BytesIO(data)) as archive:
                            if len(archive.infolist()) > 2000 or sum(x.file_size for x in archive.infolist()) > 64*1024*1024:
                                raise SourceError('Excel 解压后体积过大。')
                        book = load_workbook(io.BytesIO(data),read_only=True,data_only=True,keep_links=False)
                        try:
                            if not 1 <= len(book.worksheets) <= MAX_SHEETS:
                                raise SourceError('Excel 最多支持 12 张工作表。')
                            for table,sheet in zip(identifiers([s.title for s in book.worksheets],'table'),book.worksheets):
                                if (sheet.max_column or 0)>MAX_COLUMNS or (sheet.max_row or 0)>MAX_ROWS+1:
                                    raise SourceError('Excel 工作表超出导入限制。')
                                write_table(db,table,sheet.title,sheet.iter_rows(values_only=True))
                        finally:
                            book.close()
                    profiling = profile_database(db, tables)
            except SourceError:
                raise
            except Exception:
                raise SourceError('无法读取文件，请检查文件格式、表头和数据行。') from None
            meta = {'id':source_id,'name':name,'kind':suffix[1:],'filename':filename[:255],
                    'created_at':datetime.now(timezone.utc).isoformat(),'archived':False,
                    'tables':tables,'table_count':len(tables),'row_count':sum(t['row_count'] for t in tables)}
            (directory/'meta.json').write_text(json.dumps(meta,ensure_ascii=False),encoding='utf-8')
            profiling['signature'] = self._signature(directory / 'data.db')
            self._write_profile(directory / 'profile.json', profiling)
            with self.lock:
                directory.rename(self.root/source_id)
        return meta

    def _profile_path(self, source_id):
        if source_id == DEMO_ID:
            return self.root / '.demo-profile.json'
        return self.root / source_id / 'profile.json'

    @staticmethod
    def _signature(path):
        stat = Path(path).stat()
        return {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}

    @staticmethod
    def _write_profile(path, profile):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + '.tmp')
        temp.write_text(json.dumps(profile, ensure_ascii=False), encoding='utf-8')
        temp.replace(path)

    @staticmethod
    def _public_profile(profile, source_id):
        public = {key: value for key, value in profile.items() if key != 'signature'}
        public['source_id'] = source_id
        return public

    @staticmethod
    def _preserve_confirmed_semantics(profile, previous):
        if not previous:
            return profile
        old_tables = {table.get('name'): table for table in previous.get('tables', [])}
        for table in profile.get('tables', []):
            old_table = old_tables.get(table.get('name'))
            if not old_table:
                continue
            old_columns = {column.get('name'): column for column in old_table.get('columns', [])}
            for column in table.get('columns', []):
                old_column = old_columns.get(column.get('name'))
                old_semantic = old_column.get('semantic') if old_column else None
                if not old_semantic:
                    continue
                if old_semantic.get('source') == 'user' and old_semantic.get('confirmed'):
                    column['semantic'] = old_semantic
                    continue
                # Explicit metadata edits remain valid even when the inferred role is not confirmed.
                for key in ('unit', 'aggregation'):
                    value = old_semantic.get(key)
                    if value is not None:
                        column['semantic'][key] = value
        return profile

    @staticmethod
    def _populate_measure_ranges(db, profile):
        for table in profile.get('tables', []):
            quoted_table = quote(table['name'])
            for column in table.get('columns', []):
                semantic = column.get('semantic', {})
                if (semantic.get('role') == 'measure'
                        and column.get('storage_type') in {'INTEGER', 'REAL', 'NUMERIC'}
                        and column.get('non_null_count', 0)):
                    quoted_column = quote(column['name'])
                    column['minimum'], column['maximum'] = db.execute(
                        f'SELECT MIN({quoted_column}), MAX({quoted_column}) FROM {quoted_table}'
                    ).fetchone()
                else:
                    column['minimum'] = None
                    column['maximum'] = None
        return profile

    def profile(self, source_id):
        with self.lock:
            path, meta = self.resolve(source_id, True)
            profile_path = self._profile_path(source_id)
            signature = self._signature(path)
            previous = None
            try:
                previous = json.loads(profile_path.read_text(encoding='utf-8'))
                if not isinstance(previous, dict):
                    previous = None
            except (OSError, ValueError, TypeError):
                previous = None

            table_names = {table.get('name') for table in meta.get('tables', [])}
            cached_names = {table.get('name') for table in previous.get('tables', [])} if previous else set()
            if (previous and previous.get('version') == PROFILE_VERSION
                    and previous.get('signature') == signature and cached_names == table_names):
                return self._public_profile(previous, source_id)

            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                profile = profile_database(db, meta.get('tables', []))
                profile = self._preserve_confirmed_semantics(profile, previous)
                profile = self._populate_measure_ranges(db, profile)
            profile['signature'] = signature
            self._write_profile(profile_path, profile)
            return self._public_profile(profile, source_id)

    def update_semantics(self, source_id, updates):
        with self.lock:
            profile = self.profile(source_id)
            path, _ = self.resolve(source_id, True)
            tables = {table['name']: table for table in profile.get('tables', [])}
            seen = set()
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                for update in updates:
                    table_name = update.get('table')
                    column_name = update.get('column')
                    key = (table_name, column_name)
                    if key in seen:
                        raise SourceError('同一次请求不能重复提交同一个字段。')
                    seen.add(key)
                    table = tables.get(table_name)
                    column = next((item for item in table.get('columns', [])
                                   if item.get('name') == column_name), None) if table else None
                    if column is None:
                        raise SourceError('数据表或字段不存在，请刷新后重试。')

                    semantic = column['semantic']
                    has_role = 'role' in update
                    has_aggregation = 'aggregation' in update
                    has_unit = 'unit' in update
                    if not (has_role or has_aggregation or has_unit):
                        raise SourceError('请至少提供一个字段语义修改项。')

                    role = update.get('role')
                    if has_role:
                        if role not in {'time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'}:
                            raise SourceError('字段语义角色不受支持。')
                        semantic.update({
                            'role': role,
                            'status': 'confirmed',
                            'source': 'user',
                            'confirmed': True,
                            'confirmed_at': datetime.now(timezone.utc).isoformat(),
                        })

                    effective_role = semantic.get('role')
                    if has_aggregation:
                        aggregation = update.get('aggregation')
                        if aggregation not in (None, 'none', 'sum', 'avg', 'min', 'max', 'count', 'count_distinct'):
                            raise SourceError('指标聚合方式不受支持。')
                        if effective_role != 'measure':
                            raise SourceError('请先将字段确认为数值指标，再设置聚合方式。')
                        semantic['aggregation'] = None if aggregation in (None, 'none') else aggregation
                    elif has_role and effective_role != 'measure':
                        semantic['aggregation'] = None

                    if effective_role == 'measure' and column.get('storage_type') in {'INTEGER', 'REAL', 'NUMERIC'} and column.get('non_null_count', 0):
                        quoted_table = quote(table_name)
                        quoted_column = quote(column_name)
                        column['minimum'], column['maximum'] = db.execute(
                            f'SELECT MIN({quoted_column}), MAX({quoted_column}) FROM {quoted_table}'
                        ).fetchone()
                    else:
                        column['minimum'] = None
                        column['maximum'] = None

                    if has_unit:
                        unit = update.get('unit')
                        semantic['unit'] = (unit.strip()[:32] or None) if isinstance(unit, str) else None

            profile['signature'] = self._signature(path)
            self._write_profile(self._profile_path(source_id), profile)
            return self._public_profile(profile, source_id)

    def update(self, source_id, name=None, archived=None):
        if source_id == DEMO_ID:
            raise SourceError('演示数据源不可修改或归档。')
        with self.lock:
            _, meta = self.resolve(source_id,True)
            if name is not None:
                meta['name'] = self.clean_name(name)
            if archived is not None:
                meta['archived'] = archived
            path = self.root / source_id / 'meta.json'
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps(meta,ensure_ascii=False),encoding='utf-8')
            temp.replace(path)
            return meta

    def preview(self, source_id, table):
        path, meta = self.resolve(source_id,True)
        selected = next((t for t in meta['tables'] if t['name']==table),None)
        if selected is None:
            raise SourceNotFound('数据表不存在。')
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            rows = db.execute('SELECT * FROM '+quote(table)+' LIMIT 20').fetchall()
        return {**selected,'rows':[list(row) for row in rows]}
