#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据库连接器（PR-M3-1，设计 §2.3/§3.4/§7.5）——分库 + 行情只读连接。

约定（设计 §2.3 [裁定·一]）：
  - personal.db 与 market.db 是**两个独立库文件**，各自单独打开，
    绝不 ATTACH 混写、绝不共用连接；
  - 个人侧逻辑对 market.db 的连接一律 `PRAGMA query_only=ON`
    （写行情必须被拒，T09）；行情侧写手（load/apply 等）不受本模块约束；
  - 环境变量：REPO_ROOT / MARKET_DB / PERSONAL_DB，不写死路径（§2.7）。

用法（个人侧脚本统一经此拿连接）：
  from db import open_market_readonly, open_personal
  mkt = open_market_readonly()   # 只读行情：能 SELECT/聚合，写即抛 SQLITE_READONLY
  per = open_personal()          # 个人库：可读写（本地权威）
"""
import os
import sqlite3


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def market_db_path():
    return os.environ.get("MARKET_DB",
                           os.path.join(repo_root(), "data", "market.db"))


def personal_db_path():
    return os.environ.get("PERSONAL_DB",
                          os.path.join(repo_root(), "data", "personal.db"))


def open_market_readonly(db_path=None):
    """对 market.db 的只读连接：一律 PRAGMA query_only=ON（T09 边界）。

    读（SELECT/聚合/视图 v_daily_kline）不受影响；任何写语句被 SQLite 拒绝
    （sqlite3.OperationalError: cannot modify ... because it is read-only /
    attempt to write a readonly database / query_only is set）。
    """
    path = db_path or market_db_path()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA query_only=ON")
    return conn


def open_personal(db_path=None):
    """打开 personal.db（个人库，本地权威，可读写）。

    与 market.db 物理分离：本连接绝不指向行情库（调用方也不要把
    market.db 路径传进来做写操作——那是 T09 负例要防的事）。
    """
    path = db_path or personal_db_path()
    return sqlite3.connect(path)
