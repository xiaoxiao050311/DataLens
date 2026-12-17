"""Bounded, local file imports. Each source has its own immutable SQLite database."""
from __future__ import annotations

import csv
import io
import json
import math
import re
import sqlite3
import shutil
import tempfile
import zipfile
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

from .profiling import PROFILE_VERSION, profile_database
from .sqlite_import import SQLITE_SUFFIXES, SQLITE_MAX_BYTES, SQLiteImportError, import_sqlite, readonly_connection

MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
MAX_COLUMNS = 100
MAX_SHEETS = 12
MAX_CELLS = 1_000_000
MAX_CELL_LENGTH = 4096

class SourceError(ValueError):
    pass


class SourceNotFound(SourceError):
    pass


class SourceDeleted(SourceNotFound):
    def __init__(self, meta):
        self.meta = meta
        super().__init__("数据源正在等待删除清理，不能继续使用。" if meta.get("cleanup_pending")
                         else "该数据源已永久删除。历史记录仍可查看，但无法继续查询或评估。")


class SourceInUse(SourceError):
    def __init__(self, usages):
        self.usages = dict(usages)
        super().__init__("数据源仍被运行中的任务使用，请等待任务结束后重试。")


def import_byte_limit(filename):
    return SQLITE_MAX_BYTES if Path(filename).suffix.lower() in SQLITE_SUFFIXES else MAX_BYTES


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


_NUMERIC_MISSING_TOKENS = frozenset({"na", "n/a", "null", "nan"})


def csv_rows(data):
    try:
        decoded = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            decoded = data.decode('gb18030')
        except UnicodeDecodeError:
            raise SourceError('CSV 编码不支持，请保存为 UTF-8 或 GB18030。') from None
    sample = decoded[:65_536]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    # Infer only the separator. Sniffer can also enable skipinitialspace or
    # disable doubled-quote handling, silently changing otherwise valid values.
    return csv.reader(io.StringIO(decoded, newline=''), delimiter=dialect.delimiter, strict=True)


def _apply_numeric_missing_tokens(values, types):
    """Treat common missing markers as NULL only in otherwise numeric columns.

    Text columns retain tokens such as "NA" because they may be legitimate
    category codes (for example, a country code). This avoids silently
    rewriting categorical source data.
    """
    for index, current_type in enumerate(types):
        if current_type != "TEXT":
            continue
        observed = []
        has_marker = False
        for row in values:
            value = row[index]
            if value is None:
                continue
            if value.strip().casefold() in _NUMERIC_MISSING_TOKENS:
                has_marker = True
            else:
                observed.append(value)
        if not has_marker or not observed:
            continue
        observed_kinds = [kind(value) for value in observed]
        if not all(value_kind in {"INTEGER", "REAL"} for value_kind in observed_kinds):
            continue
        merged = None
        for value_kind in observed_kinds:
            merged = merge_kind(merged, value_kind)
        for row in values:
            value = row[index]
            if value is not None and value.strip().casefold() in _NUMERIC_MISSING_TOKENS:
                row[index] = None
        types[index] = merged or current_type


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
    _apply_numeric_missing_tokens(values, types)
    return [
        {'name': name, 'original_name': original, 'type': t}
        for name,original,t in zip(names, originals,types)
    ], values


class SourceStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.lock = RLock()
        self._active_uses = {}
        self.retry_pending_deletions()

    def _deleted_path(self, source_id):
        return self.root / '.deleted' / (source_id + '.json')

    def deleted_meta(self, source_id):
        if not re.fullmatch(r'[a-f0-9]{32}', source_id or ''):
            return None
        path = self._deleted_path(source_id)
        try:
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
                return None
            meta = json.loads(path.read_text(encoding='utf-8'))
            return meta if isinstance(meta, dict) and meta.get('id') == source_id else None
        except (OSError, ValueError, TypeError):
            return None

    def active_uses(self, source_id):
        with self.lock:
            return dict(self._active_uses.get(source_id, {}))

    def acquire(self, source_id, *, allow_archived=False, purpose='analysis'):
        if not isinstance(purpose, str) or not re.fullmatch(r'[a-z_]{1,32}', purpose):
            raise ValueError('数据源使用类型无效。')
        with self.lock:
            path, meta = self.resolve(source_id, allow_archived)
            usages = self._active_uses.setdefault(source_id, {})
            usages[purpose] = usages.get(purpose, 0) + 1
            return path, meta

    def release(self, source_id, *, purpose='analysis'):
        with self.lock:
            usages = self._active_uses.get(source_id)
            if not usages or usages.get(purpose, 0) <= 0:
                return
            usages[purpose] -= 1
            if usages[purpose] == 0:
                usages.pop(purpose, None)
            if not usages:
                self._active_uses.pop(source_id, None)

    @contextmanager
    def lease(self, source_id, *, allow_archived=False, purpose='analysis'):
        path, meta = self.acquire(source_id, allow_archived=allow_archived, purpose=purpose)
        try:
            yield path, meta
        finally:
            self.release(source_id, purpose=purpose)

    def resolve(self, source_id, allow_archived=False):
        with self.lock:
            if not re.fullmatch(r'[a-f0-9]{32}', source_id or ''):
                raise SourceNotFound('数据源不存在。')
            directory = self.root / source_id
            if directory.is_symlink() or any(
                (directory / name).is_symlink()
                for name in ('data.db', 'meta.json', 'profile.json')
            ):
                raise SourceNotFound('数据源不存在或文件路径无效。')
            if not (directory / 'data.db').is_file() or not (directory / 'meta.json').is_file():
                deleted = self.deleted_meta(source_id)
                if deleted:
                    raise SourceDeleted(deleted)
                raise SourceNotFound('数据源不存在。')
            meta = json.loads((directory / 'meta.json').read_text(encoding='utf-8'))
            if meta['archived'] and not allow_archived:
                raise SourceError('该数据源已归档，无法用于新会话。')
            return directory / 'data.db', meta

    def list(self):
        with self.lock:
            result = []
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
        limit = import_byte_limit(filename)
        if not data or len(data)>limit:
            raise SourceError(f'请选择不超过 {limit // (1024*1024)} MiB 的非空文件。')
        filename = re.split(r'[/\\]', filename)[-1]
        suffix = Path(filename).suffix.lower()
        if suffix not in {'.csv', '.xlsx', *SQLITE_SUFFIXES}:
            raise SourceError('仅支持 CSV、XLSX 和 SQLite 数据库文件（.db/.sqlite/.sqlite3）。')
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
                if suffix in SQLITE_SUFFIXES:
                    tables, profiling = import_sqlite(directory / 'data.db', data, profile_database)
                else:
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
            except SQLiteImportError as exc:
                raise SourceError(str(exc)) from None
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
        return self.root / source_id / 'profile.json'

    @staticmethod
    def _signature(path):
        stat = Path(path).stat()
        return {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}

    @staticmethod
    def _write_profile(path, profile):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
        try:
            with temp.open('x', encoding='utf-8') as handle:
                json.dump(profile, handle, ensure_ascii=False)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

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

    def profile(self, source_id, *, refresh=True):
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

            if not refresh:
                return None
            with closing(readonly_connection(path)) as db:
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
            with closing(readonly_connection(path)) as db:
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
        with self.lock:
            _, meta = self.resolve(source_id,True)
            if name is not None:
                meta['name'] = self.clean_name(name)
            if archived is not None:
                meta['archived'] = archived
            path = self.root / source_id / 'meta.json'
            temp = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
            try:
                with temp.open('x', encoding='utf-8') as handle:
                    json.dump(meta, handle, ensure_ascii=False)
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
            return meta

    def preview(self, source_id, table):
        with self.lease(source_id, allow_archived=True, purpose='preview') as (path, meta):
            selected = next((t for t in meta['tables'] if t['name']==table),None)
            if selected is None:
                raise SourceNotFound('数据表不存在。')
            with closing(readonly_connection(path)) as db:
                rows = db.execute('SELECT * FROM '+quote(table)+' LIMIT 20').fetchall()
            return {**selected,'rows':[list(row) for row in rows]}

    def _write_tombstone(self, meta):
        path = self._deleted_path(meta['id'])
        temp = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
        try:
            temp.write_text(json.dumps(meta, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    def _finish_delete(self, meta):
        # A partially cleaned directory must never be restored as a live source.
        staging = self.root / ('.deleting-' + meta['id'])
        if staging.is_symlink():
            raise OSError('Invalid staging directory')
        if staging.exists():
            shutil.rmtree(staging)
        final = {**meta, 'cleanup_pending': False}
        self._write_tombstone(final)
        return final

    def retry_pending_deletions(self):
        """Resume interrupted cleanup; never restore a partially deleted database."""
        with self.lock:
            folder = self.root / '.deleted'
            if folder.is_symlink() or not folder.is_dir():
                return
            for path in folder.glob('*.json'):
                meta = self.deleted_meta(path.stem)
                if not meta or not meta.get('cleanup_pending'):
                    continue
                try:
                    live = self.root / path.stem
                    staging = self.root / ('.deleting-' + path.stem)
                    if live.exists() and not staging.exists():
                        # Interrupted before the atomic rename: deletion never began.
                        path.unlink()
                    elif not live.exists():
                        self._finish_delete(meta)
                except OSError:
                    # Keep the pending marker; a later restart or DELETE can retry.
                    continue

    def delete(self, source_id, *, preserved_dependencies=None):
        """Remove managed source bytes, retaining a small provenance marker."""
        with self.lock:
            if not re.fullmatch(r'[a-f0-9]{32}', source_id or ''):
                raise SourceNotFound('数据源不存在。')
            directory = self.root / source_id
            pending = self.deleted_meta(source_id)
            if pending and pending.get('cleanup_pending') and not directory.exists():
                try:
                    return self._finish_delete(pending)
                except OSError:
                    raise SourceError('数据源已停用，但文件清理尚未完成；请检查文件占用后重试删除。') from None
            _, meta = self.resolve(source_id, allow_archived=True)
            usages = self._active_uses.get(source_id, {})
            if usages:
                raise SourceInUse(usages)
            if directory.is_symlink() or not directory.is_dir():
                raise SourceNotFound('数据源不存在。')
            deleted_root = self.root / '.deleted'
            if deleted_root.is_symlink():
                raise SourceError('数据源删除记录目录无效。')
            deleted_root.mkdir(parents=True, exist_ok=True)
            staging = self.root / ('.deleting-' + source_id)
            if staging.exists() or staging.is_symlink():
                raise SourceError('存在未完成的删除目录，请检查本地文件。')
            tombstone = {
                'id': source_id, 'name': meta.get('name'), 'filename': meta.get('filename'),
                'kind': meta.get('kind'), 'created_at': meta.get('created_at'),
                'deleted_at': datetime.now(timezone.utc).isoformat(),
                'table_count': meta.get('table_count', 0), 'row_count': meta.get('row_count', 0),
                'preserved_dependencies': preserved_dependencies or {},
                'cleanup_pending': True,
            }
            self._write_tombstone(tombstone)
            try:
                directory.rename(staging)
            except OSError:
                self._deleted_path(source_id).unlink(missing_ok=True)
                raise SourceError('无法移除数据源，请检查文件占用和本地目录权限。') from None
            try:
                return self._finish_delete(tombstone)
            except OSError:
                raise SourceError('数据源已停用，但文件清理尚未完成；请检查文件占用后重试删除。') from None
