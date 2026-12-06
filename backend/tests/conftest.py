"""测试隔离：每个用例都从示例数据重新开始，避免持久化 SQLite 互相污染。"""
import json
import sqlite3

import pytest

from app.seed import SEED_ROWS
from app.store import store


@pytest.fixture(autouse=True)
def clean_database():
    with sqlite3.connect(store.path, timeout=10) as db:
        db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        db.execute("DELETE FROM modules")
        db.executemany(
            "INSERT INTO modules VALUES (?,?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
        )
        db.commit()
    yield
