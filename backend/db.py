# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS db_instance(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  inst_code TEXT NOT NULL,
  engine_name TEXT NOT NULL,
  page_bytes REAL NOT NULL,
  wal_dir TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS wal_segment(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  seg_no TEXT NOT NULL,
  inst_code TEXT NOT NULL,
  start_lsn REAL NOT NULL,
  byte_len REAL NOT NULL,
  fixture_path TEXT,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS wal_checkpoint(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ckpt_no TEXT NOT NULL,
  seg_no TEXT NOT NULL,
  redo_lsn REAL NOT NULL,
  fuzzy_flag TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS torn_page(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  torn_no TEXT NOT NULL,
  seg_no TEXT NOT NULL,
  page_no REAL NOT NULL,
  half_gap REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS crash_replay(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  replay_no TEXT NOT NULL,
  ckpt_no TEXT NOT NULL,
  applied REAL NOT NULL,
  skipped REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS replay_verify(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  verify_no TEXT NOT NULL,
  replay_no TEXT NOT NULL,
  expect_lsn REAL NOT NULL,
  got_lsn REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS wal_promote(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  promo_no TEXT NOT NULL,
  verify_no TEXT NOT NULL,
  signer TEXT NOT NULL,
  seal TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT,
  row_id INTEGER,
  action TEXT,
  detail TEXT,
  actor TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS wal_seal(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  seal_no TEXT NOT NULL UNIQUE,
  inst_code TEXT NOT NULL,
  promo_no TEXT,
  verify_no TEXT,
  replay_no TEXT,
  ckpt_no TEXT,
  seg_no TEXT,
  baseline_redo_lsn REAL,
  seal_mark TEXT NOT NULL DEFAULT '升正封印',
  state TEXT NOT NULL DEFAULT '封印中',
  reason TEXT,
  actor TEXT,
  created_at TEXT,
  sealed_at TEXT,
  lifted_at TEXT,
  lift_actor TEXT,
  lift_reason TEXT
);
CREATE TABLE IF NOT EXISTS wal_pin_attempt(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ckpt_no TEXT,
  inst_code TEXT,
  requested_lsn REAL,
  current_lsn REAL,
  baseline_lsn REAL,
  decision TEXT,
  code TEXT,
  reason TEXT,
  shadow_lsn REAL,
  session_id TEXT,
  actor TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS wal_replay_run(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_no TEXT NOT NULL UNIQUE,
  replay_no TEXT,
  ckpt_no TEXT,
  inst_code TEXT,
  from_redo_lsn REAL,
  outcome TEXT,
  code TEXT,
  reason TEXT,
  actor TEXT,
  created_at TEXT
);
"""

# 旧库增量迁移：崩溃重放的开跑计数（只在真正开跑时 +1，被封印闸拒绝不写）。
MIGRATIONS = [
    ("crash_replay", "run_count", "ALTER TABLE crash_replay ADD COLUMN run_count INTEGER NOT NULL DEFAULT 0"),
]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def data_dir() -> Path:
    return Path(os.environ.get("WALREPRO_DATA") or "/data")


def connect() -> sqlite3.Connection:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(folder / "walrepro.sqlite3", timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=8000")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        cols = [row["name"] for row in conn.execute("PRAGMA table_info(" + table + ")").fetchall()]
        if column not in cols:
            conn.execute(ddl)


def ensure_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (table, row_id, action, detail, actor, now_iso()),
        )
        conn.commit()
