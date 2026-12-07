"""Reproducible demonstration data and read-only sales statistics."""

from __future__ import annotations

import random
import sqlite3
from datetime import date
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEMO_DB = ROOT / 'data' / 'ecommerce.db'

PRODUCTS = [
    ('无线耳机', '数码电器', 19900), ('便携充电宝', '数码电器', 12900),
    ('智能台灯', '家居生活', 15900), ('保温杯', '家居生活', 7900),
    ('护手霜', '美妆个护', 5900), ('洁面乳', '美妆个护', 8900),
    ('休闲背包', '服饰配件', 18900), ('运动帽', '服饰配件', 6900),
    ('坚果礼盒', '食品饮品', 9900), ('精品咖啡', '食品饮品', 11900),
]


def build_demo_database(path: Path = DEMO_DB) -> Path:
    """Build a separate demo once; refuse to modify any existing file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation also prevents a concurrent startup from overwriting it.
    with path.open('xb'):
        pass
    rng = random.Random(2025)
    cities = ['北京', '上海', '广州', '深圳', '杭州', '成都', '武汉', '南京']
    try:
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('''
                PRAGMA foreign_keys = ON;
                CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    category TEXT NOT NULL, list_price_cents INTEGER NOT NULL);
                CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    city TEXT NOT NULL);
                CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL
                    REFERENCES customers(id), ordered_at TEXT NOT NULL, status TEXT NOT NULL);
                CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL
                    REFERENCES orders(id), product_id INTEGER NOT NULL REFERENCES products(id),
                    quantity INTEGER NOT NULL, unit_price_cents INTEGER NOT NULL);
            ''')
            db.executemany('INSERT INTO products(name,category,list_price_cents) VALUES(?,?,?)', PRODUCTS)
            db.executemany('INSERT INTO customers(id,name,city) VALUES(?,?,?)',
                [(i, f'客户{i:04}', rng.choice(cities)) for i in range(1, 301)])
            for order_id in range(1, 1801):
                month = rng.randint(1, 12)
                day = rng.randint(1, 28)
                status = rng.choices(['completed', 'paid', 'shipped', 'cancelled'], [75, 10, 10, 5])[0]
                db.execute('INSERT INTO orders VALUES(?,?,?,?)',
                    (order_id, rng.randint(1, 300), f'2025-{month:02}-{day:02}', status))
                for product_id in rng.sample(range(1, len(PRODUCTS) + 1), rng.randint(1, 3)):
                    db.execute('INSERT INTO order_items(order_id,product_id,quantity,unit_price_cents) VALUES(?,?,?,?)',
                        (order_id, product_id, rng.randint(1, 3), PRODUCTS[product_id - 1][2]))
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def get_dashboard(path: Path = DEMO_DB, *, start_date: str = '2025-01-01',
                  end_date: str = '2025-12-31', city: str | None = None,
                  category: str | None = None, compare: str = 'none') -> dict:
    """Return filter-consistent sales metrics and four analysis dimensions.

    Revenue is item-level gross sales for paid, shipped and completed orders.
    Orders are distinct order IDs; average order value uses that distinct count.
    The comparison period is calculated from the selected date window and uses
    exactly the same city/category filters.
    """
    from datetime import timedelta

    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except (TypeError, ValueError):
        raise ValueError('日期格式应为 YYYY-MM-DD。') from None
    if start > end:
        raise ValueError('结束日期不能早于开始日期。')
    if compare not in ('none', 'previous', 'year'):
        raise ValueError('对比周期无效。')

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f'未找到示例数据库：{path}')

    conditions = ["o.status IN ('paid','shipped','completed')",
                  'o.ordered_at >= ?', 'o.ordered_at <= ?']
    params: list[str] = [start.isoformat(), end.isoformat()]
    if city:
        conditions.append('c.city = ?')
        params.append(city)
    if category:
        conditions.append('p.category = ?')
        params.append(category)
    where = ' AND '.join(conditions)
    joins = '''FROM orders o
        JOIN customers c ON c.id=o.customer_id
        JOIN order_items i ON i.order_id=o.id
        JOIN products p ON p.id=i.product_id'''

    def totals_for(db, period_start, period_end):
        selected = [conditions[0], 'o.ordered_at >= ?', 'o.ordered_at <= ?']
        values: list[str] = [period_start.isoformat(), period_end.isoformat()]
        if city:
            selected.append('c.city = ?')
            values.append(city)
        if category:
            selected.append('p.category = ?')
            values.append(category)
        row = db.execute(f'''SELECT COALESCE(SUM(i.quantity*i.unit_price_cents),0) revenue,
            COUNT(DISTINCT o.id) orders, COALESCE(SUM(i.quantity),0) units
            {joins} WHERE {' AND '.join(selected)}''', values).fetchone()
        count = row['orders']
        return {'revenue_cents': row['revenue'], 'orders': count, 'units': row['units'],
                'average_order_cents': round(row['revenue'] / count) if count else 0}

    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        totals = totals_for(db, start, end)
        monthly = db.execute(f'''SELECT substr(o.ordered_at,1,7) month, substr(o.ordered_at,1,7) period,
            SUM(i.quantity*i.unit_price_cents) revenue_cents,
            COUNT(DISTINCT o.id) orders, SUM(i.quantity) units
            {joins} WHERE {where} GROUP BY month ORDER BY month''', params).fetchall()
        weekly = db.execute(f'''SELECT strftime('%Y-W%W',o.ordered_at) period,
            SUM(i.quantity*i.unit_price_cents) revenue_cents,
            COUNT(DISTINCT o.id) orders, SUM(i.quantity) units
            {joins} WHERE {where} GROUP BY period ORDER BY period''', params).fetchall()
        daily = db.execute(f'''SELECT o.ordered_at period,
            SUM(i.quantity*i.unit_price_cents) revenue_cents,
            COUNT(DISTINCT o.id) orders, SUM(i.quantity) units
            {joins} WHERE {where} GROUP BY period ORDER BY period''', params).fetchall()
        cities = db.execute(f'''SELECT c.city, SUM(i.quantity*i.unit_price_cents) revenue_cents,
            COUNT(DISTINCT o.id) orders, SUM(i.quantity) units
            {joins} WHERE {where} GROUP BY c.city ORDER BY revenue_cents DESC,c.city''', params).fetchall()
        categories = db.execute(f'''SELECT p.category, SUM(i.quantity*i.unit_price_cents) revenue_cents,
            COUNT(DISTINCT o.id) orders, SUM(i.quantity) units
            {joins} WHERE {where} GROUP BY p.category ORDER BY revenue_cents DESC,p.category''', params).fetchall()
        products = db.execute(f'''SELECT p.id, p.name product, p.category,
            SUM(i.quantity*i.unit_price_cents) revenue_cents,
            COUNT(DISTINCT o.id) orders, SUM(i.quantity) units
            {joins} WHERE {where} GROUP BY p.id,p.name,p.category
            ORDER BY revenue_cents DESC,p.name''', params).fetchall()
        customers = db.execute(f'''SELECT c.id, c.name customer, c.city,
            SUM(i.quantity*i.unit_price_cents) revenue_cents,
            COUNT(DISTINCT o.id) orders, SUM(i.quantity) units
            {joins} WHERE {where} GROUP BY c.id,c.name,c.city
            ORDER BY revenue_cents DESC,c.id''', params).fetchall()
        filter_cities = db.execute('SELECT DISTINCT city FROM customers ORDER BY city').fetchall()
        filter_categories = db.execute('SELECT DISTINCT category FROM products ORDER BY category').fetchall()
        bounds = db.execute("""SELECT MIN(ordered_at),MAX(ordered_at) FROM orders
            WHERE status IN ('paid','shipped','completed')""").fetchone()

        comparison = None
        if compare != 'none':
            if compare == 'previous':
                duration = (end - start).days + 1
                compare_end = start - timedelta(days=1)
                compare_start = compare_end - timedelta(days=duration - 1)
                label = '上一周期'
            else:
                def previous_year(value):
                    try:
                        return value.replace(year=value.year - 1)
                    except ValueError:
                        return value.replace(year=value.year - 1, day=28)
                compare_start, compare_end = previous_year(start), previous_year(end)
                label = '去年同期'
            comparison = {
                'label': label,
                'start_date': compare_start.isoformat(),
                'end_date': compare_end.isoformat(),
                **totals_for(db, compare_start, compare_end),
            }
            comparison['revenue_change_rate'] = (
                (totals['revenue_cents'] - comparison['revenue_cents']) / comparison['revenue_cents']
                if comparison['revenue_cents'] else None)
            comparison['orders_change_rate'] = (
                (totals['orders'] - comparison['orders']) / comparison['orders']
                if comparison['orders'] else None)

    return {
        **totals,
        'monthly': [dict(row) for row in monthly],
        'weekly': [dict(row) for row in weekly],
        'daily': [dict(row) for row in daily],
        'cities': [dict(row) for row in cities],
        'categories': [dict(row) for row in categories],
        'products': [dict(row) for row in products],
        'customers': [dict(row) for row in customers],
        'comparison': comparison,
        'filters': {
            'cities': [row['city'] for row in filter_cities],
            'categories': [row['category'] for row in filter_categories],
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'city': city or '',
            'category': category or '',
            'compare': compare,
            'min_date': bounds[0] or start.isoformat(),
            'max_date': bounds[1] or end.isoformat(),
        },
    }
