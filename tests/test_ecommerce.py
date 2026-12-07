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


def test_dashboard_global_filters_update_totals_and_dimensions(tmp_path):
    db = tmp_path / 'sales.db'
    build_demo_database(db)
    full = get_dashboard(db)
    january = get_dashboard(db, start_date='2025-01-01', end_date='2025-01-31')
    shanghai = get_dashboard(db, city='上海')
    electronics = get_dashboard(db, category='数码电器')
    focused = get_dashboard(db, start_date='2025-01-01', end_date='2025-06-30',
                            city='上海', category='数码电器')

    assert full['orders'] > 0
    assert january['orders'] <= full['orders']
    assert all(row['month'] == '2025-01' for row in january['monthly'])
    assert shanghai['revenue_cents'] <= full['revenue_cents']
    assert electronics['revenue_cents'] <= full['revenue_cents']
    assert focused['revenue_cents'] <= min(shanghai['revenue_cents'], electronics['revenue_cents'])
    assert sum(row['revenue_cents'] for row in focused['monthly']) == focused['revenue_cents']
    assert focused['filters']['city'] == '上海'
    assert focused['filters']['category'] == '数码电器'
    assert focused['filters']['cities']
    assert focused['filters']['categories']
    assert focused['cities'] and focused['categories']


def test_dashboard_rejects_invalid_or_reversed_date_filters(tmp_path):
    db = tmp_path / 'sales.db'
    build_demo_database(db)
    with pytest.raises(ValueError, match='日期格式'):
        get_dashboard(db, start_date='2025-13-01')
    with pytest.raises(ValueError, match='结束日期'):
        get_dashboard(db, start_date='2025-02-01', end_date='2025-01-31')


def test_dashboard_exposes_city_product_customer_and_time_dimensions(tmp_path):
    db = tmp_path / 'sales.db'
    build_demo_database(db)
    result = get_dashboard(db)
    assert result['cities'] and result['products'] and result['customers']
    assert result['monthly'] and result['weekly'] and result['daily']
    assert sum(row['revenue_cents'] for row in result['products']) == result['revenue_cents']
    assert sum(row['revenue_cents'] for row in result['customers']) == result['revenue_cents']
    assert sum(row['revenue_cents'] for row in result['cities']) == result['revenue_cents']
    assert result['filters']['min_date'] <= result['filters']['max_date']


def test_dashboard_comparison_uses_same_filters_and_previous_window(tmp_path):
    db = tmp_path / 'sales.db'
    build_demo_database(db)
    result = get_dashboard(db, start_date='2025-07-01', end_date='2025-12-31',
                           city='上海', compare='previous')
    assert result['comparison']['label'] == '上一周期'
    assert result['comparison']['start_date'] == '2024-12-29'
    assert result['comparison']['end_date'] == '2025-06-30'
    assert result['comparison']['orders'] >= 0
    assert result['comparison']['revenue_change_rate'] is None or isinstance(
        result['comparison']['revenue_change_rate'], float)


def test_dashboard_rejects_unknown_comparison_mode(tmp_path):
    db = tmp_path / 'sales.db'
    build_demo_database(db)
    with pytest.raises(ValueError, match='对比周期'):
        get_dashboard(db, compare='random')
