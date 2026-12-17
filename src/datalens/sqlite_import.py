"""Validate a standalone SQLite file without executing its application code."""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic

SQLITE_SUFFIXES = frozenset({'.db', '.sqlite', '.sqlite3'})
SQLITE_MAX_BYTES = 50 * 1024 * 1024
SQLITE_MAX_TABLES = 32
SQLITE_MAX_ROWS = 100_000
SQLITE_MAX_CELLS = 2_000_000
SQLITE_MAX_COLUMNS = 100
SQLITE_MAX_CELL_LENGTH = 4096
SQLITE_TIMEOUT = 30


class SQLiteImportError(ValueError):
    pass


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def readonly_connection(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        return db
    except BaseException:
        db.close()
        raise


def _identifier(name):
    if not name or len(name) > 100 or any(ord(c) < 32 for c in name):
        raise SQLiteImportError('数据库包含过长或不受支持的表名/字段名。')
    return name


def _empty_type(declared):
    upper = declared.upper()
    if 'INT' in upper:
        return 'INTEGER'
    if any(token in upper for token in ('CHAR', 'CLOB', 'TEXT')):
        return 'TEXT'
    if not upper or 'BLOB' in upper:
        return 'TEXT'
    if any(token in upper for token in ('REAL', 'FLOA', 'DOUB')):
        return 'REAL'
    return 'NUMERIC'


def _value_type(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        raise SQLiteImportError('数据库包含 BLOB 二进制值，当前版本暂不支持导入。')
    if isinstance(value, int):
        if abs(value) > 2**53 - 1:
            raise SQLiteImportError('数据库包含超出浏览器精确整数范围的值，当前版本暂不支持。')
        return 'INTEGER'
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SQLiteImportError('数据库包含非有限数值，无法安全展示。')
        return 'REAL'
    if len(value) > SQLITE_MAX_CELL_LENGTH or '\x00' in value:
        raise SQLiteImportError('数据库包含过长或无效文本单元格。')
    return 'TEXT'


def _merge(old, new):
    if old is None or old == new:
        return new
    if new is None:
        return old
    return 'TEXT' if 'TEXT' in (old, new) else 'REAL'


def import_sqlite(path, data, profile_database):
    """Write exact bytes to a staging path, validate and profile before publication."""
    if len(data) < 100 or data[:16] != b'SQLite format 3\x00':
        raise SQLiteImportError('文件不是有效的 SQLite 3 数据库。')
    if len(data) > SQLITE_MAX_BYTES:
        raise SQLiteImportError('SQLite 文件最大 50 MiB。')
    if data[18:20] != b'\x01\x01':
        raise SQLiteImportError('请先关闭数据库连接，将 WAL 数据完整 checkpoint 并切换为 DELETE 日志模式，再导入独立数据库文件。')
    page_size = int.from_bytes(data[16:18], 'big')
    page_size = 65536 if page_size == 1 else page_size
    if not 512 <= page_size <= 65536 or page_size & (page_size - 1) or len(data) % page_size:
        raise SQLiteImportError('SQLite 文件页结构不完整。')
    path = Path(path)
    path.write_bytes(data)
    deadline = monotonic() + SQLITE_TIMEOUT
    try:
        with closing(readonly_connection(path)) as db:
            db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            objects = db.execute('SELECT type,name FROM sqlite_schema WHERE substr(name,1,7) != \'sqlite_\'').fetchall()
            if any(kind not in ('table', 'index') for kind, _ in objects):
                raise SQLiteImportError('当前仅支持普通表及索引，不支持包含视图或触发器的数据库。')
            listed = db.execute('PRAGMA main.table_list').fetchall()
            if not listed:
                raise SQLiteImportError('SQLite 运行环境版本过低，需要 SQLite 3.37 或更新版本。')
            names = sorted(name for kind, name in objects if kind == 'table')
            if not 1 <= len(names) <= SQLITE_MAX_TABLES:
                raise SQLiteImportError('SQLite 数据库必须包含 1–32 张普通数据表。')
            actual = {row[1]: row[2] for row in listed if row[0] == 'main'}
            if any(actual.get(name) != 'table' or name.casefold().startswith(('sqlite_', 'pragma_')) for name in names):
                raise SQLiteImportError('数据库包含虚拟表、影子表或保留表名，暂不支持导入。')
            if db.execute('PRAGMA main.integrity_check(1)').fetchall() != [('ok',)]:
                raise SQLiteImportError('SQLite 数据库完整性检查失败。')
            tables = []
            rows_total = cells_total = 0
            for name in names:
                _identifier(name)
                info = db.execute('PRAGMA main.table_xinfo(' + quote(name) + ')').fetchall()
                if not 1 <= len(info) <= SQLITE_MAX_COLUMNS or any(row[6] != 0 for row in info):
                    raise SQLiteImportError('数据库每表最多 100 列，暂不支持隐藏列或生成列。')
                columns = [{'name': _identifier(row[1]), 'original_name': row[1],
                            'declared_type': row[2], 'primary_key': row[5]} for row in info]
                types = [None] * len(columns)
                count = 0
                for row in db.execute('SELECT * FROM main.' + quote(name)):
                    count += 1
                    rows_total += 1
                    cells_total += len(columns)
                    if rows_total > SQLITE_MAX_ROWS or cells_total > SQLITE_MAX_CELLS:
                        raise SQLiteImportError('SQLite 数据库最多 100,000 行和 200 万单元格。')
                    if monotonic() >= deadline:
                        raise SQLiteImportError('SQLite 导入超时，请缩小数据库。')
                    for i, value in enumerate(row):
                        types[i] = _merge(types[i], _value_type(value))
                for col, kind in zip(columns, types):
                    col['type'] = kind or _empty_type(col['declared_type'])
                foreign_keys = [list(row) for row in db.execute('PRAGMA main.foreign_key_list(' + quote(name) + ')')]
                tables.append({'name': name, 'original_name': name, 'columns': columns,
                               'row_count': count, 'foreign_keys': foreign_keys})
            profile = profile_database(db, tables)
            if monotonic() >= deadline:
                raise SQLiteImportError('SQLite 导入超时，请缩小数据库。')
            return tables, profile
    except SQLiteImportError:
        raise
    except (sqlite3.Error, UnicodeError, ValueError) as exc:
        if monotonic() >= deadline:
            raise SQLiteImportError('SQLite 导入超时，请缩小数据库。') from None
        raise SQLiteImportError('无法安全读取 SQLite 数据库，请检查文件完整性及 Schema。') from None
