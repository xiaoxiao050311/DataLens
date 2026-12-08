"""Synthetic e-commerce fixture generator for isolated automated tests only.

This module lives under tests/fixtures and is never imported by product runtime code.
"""

from __future__ import annotations

import random
import sqlite3
from contextlib import closing
from pathlib import Path

PRODUCTS = [
    ('无线耳机', '数码电器', 19900), ('便携充电宝', '数码电器', 12900),
    ('智能台灯', '家居生活', 15900), ('保温杯', '家居生活', 7900),
    ('护手霜', '美妆个护', 5900), ('洁面乳', '美妆个护', 8900),
    ('休闲背包', '服饰配件', 18900), ('运动帽', '服饰配件', 6900),
    ('坚果礼盒', '食品饮品', 9900), ('精品咖啡', '食品饮品', 11900),
]


def build_demo_database(path: Path) -> Path:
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
