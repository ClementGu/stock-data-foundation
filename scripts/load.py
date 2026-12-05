#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""load.py — C3 入库（设计 §6）：staged/<D>/kline.ndjson → daily_kline。

关键语义：
  · 幂等（DO NOTHING）：INSERT OR IGNORE——重复 (market,code,date) 行不报错、
    不覆盖，主键冲突异常恒 0（设计 T03）；
  · 连跑结果不变（设计 T01）：重复行被忽略，ingested_at 只在首次插入时写；
  · 持 locks/market.lock（内容 {domain,owner,pid,acquired_at}，设计 §7）：
    flock 互斥，busy_timeout=30s 超时退出码 1，绝不跳锁硬写；
  · ingested_at = RFC3339 +08:00（契约 source=loader，本步负责）；
  · 只用标准库 sqlite3；显式列名（禁 SELECT *，设计 §2.6-9）。

环境契约（设计 §2.7）：REPO_ROOT（缺省脚本定位仓库根）；MARKET_DB 环境变量
指定目标库（缺省 <repo>/data/market.db）。
退出码：0 成功；1 失败/锁超时；2 环境/配置不足。
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import sqlite3
import sys
import time

_INSERT_SQL = (
    "INSERT OR IGNORE INTO daily_kline "
    "(market, code, date, open, high, low, close, volume, amount_cents, "
    " src, provider, as_of, ingested_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def now_rfc3339():
    cst = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(cst).strftime("%Y-%m-%dT%H:%M:%S+08:00")


class MarketLock:
    """locks/market.lock：flock 互斥 + 元数据留痕；超时抛 RuntimeError。"""

    def __init__(self, root, timeout=30.0):
        self.path = os.path.join(root, "locks", "market.lock")
        self.timeout = timeout
        self.f = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "a+", encoding="utf-8")
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= deadline:
                    self.f.close()
                    raise RuntimeError(f"获取 market.lock 超时（{self.timeout:.0f}s）")
                time.sleep(0.5)
        self.f.seek(0)
        self.f.truncate()
        self.f.write(json.dumps({"domain": "market", "owner": "load.py",
                                  "pid": os.getpid(), "acquired_at": now_rfc3339()}))
        self.f.flush()
        return self

    def __exit__(self, *exc):
        try:
            self.f.seek(0)
            self.f.truncate()
        finally:
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()
        return False


def load_rows(root, db_path, date):
    staged = os.path.join(root, "staged", date, "kline.ndjson")
    if not os.path.isfile(staged):
        print(f"FAIL 没有可入库数据: staged/{date}/kline.ndjson 不存在（先跑 collect+normalize）")
        return None
    rows = []
    with open(staged, "r", encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if not row.get("src"):
                    print(f"FAIL staged 第 {ln} 行缺 src 字段（normalizer 应显式写入）")
                    return None
                rows.append(row)
            except json.JSONDecodeError as e:
                print(f"FAIL staged 第 {ln} 行 JSON 非法: {e}")
                return None
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        with conn:
            cur = conn.cursor()
            inserted = 0
            for r in rows:
                cur.execute(_INSERT_SQL, (
                    r["market"], r["code"], r["date"],
                    r["open"], r["high"], r["low"], r["close"],
                    r["volume"], r["amount_cents"],
                    r["src"], r.get("provider") or r["src"],
                    r.get("as_of"), now_rfc3339()))
                inserted += cur.rowcount  # IGNORE 时 rowcount=0
            ignored = len(rows) - inserted
    except sqlite3.IntegrityError as e:
        print(f"FAIL 主键冲突异常（应恒 0）: {e}")
        return None
    finally:
        conn.close()
    return {"rows": len(rows), "inserted": inserted, "ignored": ignored}


def main():
    p = argparse.ArgumentParser(description="C3 入库：staged/<D>/kline.ndjson → daily_kline（幂等）")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    p.add_argument("--db", default=None,
                   help="目标库路径（缺省取 MARKET_DB 环境变量，再缺省 <repo>/data/market.db）")
    args = p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    root = repo_root()
    db_path = args.db or os.environ.get("MARKET_DB") or os.path.join(root, "data", "market.db")
    if not os.path.isfile(db_path):
        print(f"FAIL 目标库不存在（先跑 migrate.py）：{db_path}")
        return 1
    t0 = time.time()
    try:
        with MarketLock(root):
            result = load_rows(root, db_path, args.date)
    except RuntimeError as e:
        print(f"FAIL {e}")
        return 1
    if result is None:
        return 1
    result.update({"date": args.date, "duration_ms": int((time.time() - t0) * 1000)})
    run_dir = os.path.join(root, "run", args.date)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "c3_load.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"OK date={args.date} rows={result['rows']} inserted={result['inserted']} "
          f"ignored={result['ignored']} pk_conflict_exceptions=0 db={os.path.relpath(db_path, root)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
