#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""migrations 执行器（依据 01-详细设计 §10）。

规则：
  1. 按 seq 升序跑 migrations/ 下未记录的 NNNN_*.sql；
  2. 每跑一个，记录跑前/跑后的 schema 哈希，把结果行写入 migrations/.schema_history
     （格式：<seq> <schema_hash> <RFC3339>），一行代表该 seq 已应用的最终 schema；
     ——§10「执行前后各算一次」用于漂移检测（本脚本打印 pre/post 两枚哈希），
       持久化行取跑后哈希，与 <seq> <hash> <RFC3339> 单哈希列格式一致；
  3. 重放安全：已在 .schema_history 记录的 seq 跳过，不重复执行、不重复追加；
  4. 只用标准库 sqlite3；schema 哈希取自 sqlite_master（等价 sqlite3 ".schema"），
     不 fork 外部 sqlite3 二进制。

用法：
  python3 scripts/migrate.py                 # 临时库（默认，跑完打印库路径）
  python3 scripts/migrate.py --db <path>     # 指定库
退出码：0 成功（含无待应用迁移）；非 0 失败。
"""
import argparse
import hashlib
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_CST = timezone(timedelta(hours=8))  # RFC3339 +08:00
_MIG_RE = re.compile(r"^([0-9]{4})_[A-Za-z0-9_.-]+\.sql$")


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def list_migrations(mig_dir):
    """返回按 (seq, name) 升序的 [(int_seq, name, path)]，只收 NNNN_*.sql。"""
    found = []
    if not os.path.isdir(mig_dir):
        return found
    for name in os.listdir(mig_dir):
        m = _MIG_RE.match(name)
        if m:
            found.append((int(m.group(1)), name, os.path.join(mig_dir, name)))
    found.sort(key=lambda t: (t[0], t[1]))
    return found


def read_applied_seq(history_path):
    """解析 .schema_history 已记录的 seq（首列为 4 位数字的行）。"""
    applied = set()
    if not os.path.isfile(history_path):
        return applied
    with open(history_path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            first = s.split()[0]
            if re.match(r"^\d{4}$", first):
                applied.add(int(first))
    return applied


def schema_hash(conn):
    """等价 sqlite3 ".schema"：取 sqlite_master 中所有含 sql 的对象，确定性排序后 sha256。"""
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL ORDER BY type, name"
    ).fetchall()
    text = "\n".join("{}|{}|{}".format(t, n, q) for (t, n, q) in rows)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_rfc3339():
    return datetime.now(_CST).isoformat(timespec="seconds")


def append_history(history_path, seq, digest, ts):
    with open(history_path, "a", encoding="utf-8") as f:
        f.write("{:04d} {} {}\n".format(int(seq), digest, ts))


def main(argv=None):
    ap = argparse.ArgumentParser(description="migrations executor (§10)")
    ap.add_argument("--db", default=None, help="目标 SQLite 库路径；缺省用临时库")
    args = ap.parse_args(argv)

    root = repo_root()
    mig_dir = os.path.join(root, "migrations")
    history = os.path.join(mig_dir, ".schema_history")

    if not os.path.isfile(history):
        with open(history, "w", encoding="utf-8") as f:
            f.write("# schema 应用历史：<seq> <schema_hash> <RFC3339>（由 scripts/migrate.py 追加，勿手工编辑）\n")

    db = args.db
    temp_used = False
    if not db:
        fd, db = tempfile.mkstemp(suffix=".db", prefix="migrate_")
        os.close(fd)
        temp_used = True
        print("migrate: 使用临时库 {}".format(db))

    applied = read_applied_seq(history)
    todo = [t for t in list_migrations(mig_dir) if t[0] not in applied]

    print("migrate: 已记录 seq={} 待应用 seq={}".format(
        sorted(applied) or "[]", [t[0] for t in todo] or "[]"))

    conn = sqlite3.connect(db)
    try:
        for seq, name, path in todo:
            with open(path, "r", encoding="utf-8") as f:
                sql = f.read()
            pre = schema_hash(conn)          # 跑前哈希（漂移检测）
            conn.executescript(sql)
            conn.commit()
            post = schema_hash(conn)         # 跑后哈希（最终 schema，写入历史）
            ts = now_rfc3339()
            append_history(history, seq, post, ts)
            print("migrate: applied {} seq={} pre={} post={} ts={}".format(
                name, seq, pre[:12], post[:12], ts))
    finally:
        conn.close()

    print("migrate: 完成，本轮应用 {} 个迁移".format(len(todo)))
    if temp_used:
        print("migrate: 临时库路径（可自删）{}".format(db))
    return 0


if __name__ == "__main__":
    sys.exit(main())
