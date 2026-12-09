import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'fixtures'))

import pytest

from ecommerce import build_demo_database


def test_demo_database_has_reproducible_complete_order_data(tmp_path):
    first, second = tmp_path / 'first.db', tmp_path / 'second.db'
    build_demo_database(first)
    build_demo_database(second)
    with sqlite3.connect(first) as a, sqlite3.connect(second) as b:
        counts = [a.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                  for table in ('products', 'customers', 'orders', 'order_items')]
        assert all(count > 0 for count in counts)
        assert a.execute('SELECT * FROM orders ORDER BY id').fetchall() == b.execute(
            'SELECT * FROM orders ORDER BY id').fetchall()
        assert not a.execute('PRAGMA foreign_key_check').fetchall()


def test_demo_generation_never_overwrites_existing_database(tmp_path):
    db = tmp_path / 'data.db'
    db.write_bytes(b'original')
    with pytest.raises(FileExistsError):
        build_demo_database(db)
    assert db.read_bytes() == b'original'

