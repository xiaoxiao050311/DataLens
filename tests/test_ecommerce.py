import sqlite3

import pytest

from sql_agent.ecommerce import build_demo_database, get_dashboard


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


def test_dashboard_excludes_cancelled_orders_and_counts_distinct_orders(tmp_path):
    db = tmp_path / 'sales.db'
    build_demo_database(db)
    with sqlite3.connect(db) as conn:
        conn.execute('DELETE FROM order_items')
        conn.execute('DELETE FROM orders')
        conn.executemany('INSERT INTO orders(id,customer_id,ordered_at,status) VALUES(?,?,?,?)', [
            (1, 1, '2025-01-05', 'completed'), (2, 1, '2025-02-02', 'cancelled')])
        conn.executemany('INSERT INTO order_items(order_id,product_id,quantity,unit_price_cents) VALUES(?,?,?,?)', [
            (1, 1, 2, 3000), (1, 2, 1, 5000), (2, 1, 9, 3000)])
    dashboard = get_dashboard(db)
    assert dashboard['revenue_cents'] == 11000
    assert dashboard['orders'] == 1
    assert dashboard['units'] == 3
    assert dashboard['average_order_cents'] == 11000
    assert sum(row['revenue_cents'] for row in dashboard['monthly']) == 11000
    assert sum(row['revenue_cents'] for row in dashboard['categories']) == 11000
