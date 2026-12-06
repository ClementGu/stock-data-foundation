#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""migrations 执行器（依据 01-详细设计 §10，P1 修正版）。

关键语义（v-P1）：应用历史**跟 DB 走**，不在仓库里。
  · 目标库内建表 _schema_history(seq INTEGER PRIMARY KEY, schema_hash TEXT, ts TEXT)；
  · 重放判定读的是「本 DB」的 _schema_history，不是 migrations/.schema_history 文件；
  · 仓库 migrations/.schema_history 仅留注释模板，不提交任何应用记录（修复 openclaw 26d36d5 P1：
    旧实现按仓库级文件跳过，导致新库/新副本永远建不出表）。

执行规则：
  1. 按 seq 升序跑本 DB 未记录的 NNNN_*.sql；
  2. 每跑一个，记录跑前/跑后 schema 哈希；把跑后哈希写入本 DB 的 _schema_history
     （<seq> <schema_hash> <RFC3339+08:00>），并打印 pre/post 供漂移核对；
  3. 重放安全：本 DB 已记录的 seq 跳过，不重复执行；
  4. 漂移/损坏：本 DB 已有记录时，重算「最大 seq」的 schema_hash 与记录不符（=库被迁移外改动或
     记录损坏）→ 非 0 退出（fail-closed，不静默重放掩盖）。
  5. 只用标准库 sqlite3；schema 哈希取自 sqlite_master（等价 ".schema"），不 fork 外部二进制。

用法：
  python3 scripts/migrate.py                 # 临时库（默认，打印库路径）
  python3 scripts/migrate.py --db <path>     # 指定库
  python3 scripts/migrate.py --db <path> --scope personal   # 个人库（只跑 *_personal*.sql）
分库执行（PR-M3-1，设计 §2.3/§564）：迁移文件按命名分域——
  文件名含 "_personal" 的（如 0003_personal.sql）属 personal 域，只在
  personal.db 上跑；其余属 market 域，只在 market.db 上跑。--scope 默认
  market（既有调用零改动：market 库不会被建进 personal 表）。
退出码：0 成功（含无待应用迁移）；1 失败；2 漂移/损坏。
"""
import argparse
import hashlib
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_CST = timezone(timedelta(hours=8))
_MIG_RE = re.compile(r"^([0-9]{4})_[A-Za-z0-9_.-]+\.sql$")


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def list_migrations(mig_dir):
    found = []
    if not os.path.isdir(mig_dir):
        return found
    for name in os.listdir(mig_dir):
        m = _MIG_RE.match(name)
        if m:
            found.append((int(m.group(1)), name, os.path.join(mig_dir, name)))
    found.sort(key=lambda t: (t[0], t[1]))
    return found


def schema_hash(conn):
    """等价 sqlite3 ".schema"：取 sqlite_master 含 sql 的对象，确定性排序后 sha256。"""
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL ORDER BY type, name"
    ).fetchall()
    text = "\n".join("{}|{}|{}".format(t, n, q) for (t, n, q) in rows)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_rfc3339():
    return datetime.now(_CST).isoformat(timespec="seconds")


def ensure_history_table(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS _schema_history ("
        "seq INTEGER PRIMARY KEY, schema_hash TEXT NOT NULL, ts TEXT NOT NULL)")
    conn.commit()


def read_applied(conn):
    """返回 {seq: schema_hash}（本 DB 内已应用记录）。"""
    try:
        rows = conn.execute("SELECT seq, schema_hash FROM _schema_history").fetchall()
    except sqlite3.Error:
        return {}
    return {int(s): h for (s, h) in rows}


def main(argv=None):
    ap = argparse.ArgumentParser(description="migrations executor (§10, 历史跟 DB 走)")
    ap.add_argument("--db", default=None, help="目标 SQLite 库；缺省用临时库")
    ap.add_argument("--scope", default="market", choices=["market", "personal"],
                    help="迁移域（PR-M3-1 分库）：market=非 *_personal*.sql；"
                         "personal=只跑 *_personal*.sql。默认 market")
    args = ap.parse_args(argv)

    mig_dir = os.path.join(repo_root(), "migrations")
    all_migs = list_migrations(mig_dir)
    if args.scope == "personal":
        migs = [t for t in all_migs if "_personal" in t[1]]
    else:
        migs = [t for t in all_migs if "_personal" not in t[1]]

    db = args.db
    temp_used = False
    if not db:
        fd, db = tempfile.mkstemp(suffix=".db", prefix="migrate_")
        os.close(fd)
        temp_used = True
        print("migrate: 使用临时库 {}".format(db))

    conn = sqlite3.connect(db)
    try:
        ensure_history_table(conn)
        applied = read_applied(conn)

        # 漂移/损坏检测：本库已有记录时，最大 seq 记录的哈希须等于当前 schema 哈希
        if applied:
            max_seq = max(applied)
            cur = schema_hash(conn)
            if cur != applied[max_seq]:
                print("migrate: DRIFT/损坏 — 库内最大 seq={} 记录哈希={} 但当前 schema={}，"
                      "疑似库被迁移外改动或记录损坏，fail-closed".format(
                          max_seq, applied[max_seq][:12], cur[:12]))
                return 2

        todo = [t for t in migs if t[0] not in applied]
        print("migrate: 本库已记录 seq={} 待应用 seq={}".format(
            sorted(applied) if applied else "[]",
            [t[0] for t in todo] if todo else "[]"))

        for seq, name, path in todo:
            with open(path, "r", encoding="utf-8") as f:
                sql = f.read()
            pre = schema_hash(conn)
            conn.executescript(sql)
            conn.commit()
            post = schema_hash(conn)
            ts = now_rfc3339()
            conn.execute(
                "INSERT OR REPLACE INTO _schema_history(seq, schema_hash, ts) VALUES(?,?,?)",
                (seq, post, ts))
            conn.commit()
            print("migrate: applied {} seq={} pre={} post={} ts={}".format(
                name, seq, pre[:12], post[:12], ts))

        print("migrate: 完成，本轮应用 {} 个迁移".format(len(todo)))
    finally:
        conn.close()

    if temp_used:
        print("migrate: 临时库路径（可自删）{}".format(db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
