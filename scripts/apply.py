#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""apply.py — C7 本地应用（设计 §3.4 事务边界，openclaw M1-4 派单）。

本地把校验通过的包落库，语义（设计 §3.4，M3[workbuddy] 修正）：
  1. **先要求 verify 通过**（第 2/3 关，scripts/verify.py）：不通过 → 拒收整包、
     保留旧数据，绝不部分应用；
  2. 幂等：`sync_applied(manifest_sha)` 已存在 → 直接跳过（同包重复应用安全）；
     manifest_sha 取 manifest.sign（包内容唯一指纹，稳定于同一逻辑包）；
  3. `BEGIN IMMEDIATE` 单事务（排他写锁，与只读 WAL 读者不互斥）：
       kline 逐行 INSERT ... ON CONFLICT(market,code,date) DO NOTHING（幂等）；
       restatement INSERT OR REPLACE（同 (m,c,d,field) 允许覆盖）；
       写 applied 标记 sync_applied(manifest_sha, date, schema_hash, applied_at)；
     COMMIT。因子整段替换**不在本包主事务内**（设计 §5.2）——M1 留桩：包含
     factor 数据则拒绝应用（不部分应用），M2 接独立事务；
  4. 任一步异常 → ROLLBACK，本地库回到应用前状态，保留旧数据；
  5. 持 locks/market.lock（flock 互斥，复用 load.py MarketLock，超时退出 1）。

环境契约（设计 §2.7）：REPO_ROOT（缺省脚本定位仓库根）；MARKET_DB（缺省
<repo>/data/market.db）；PKG_DIR（包目录，缺省 <repo>/inbox/<date>，与
verify.py 一致）。
退出码：0 成功/幂等跳过；1 拒收/失败/锁超时；2 环境/配置不足。
"""
import argparse
import datetime
import json
import os
import re
import sqlite3
import sys

try:
    from compression import zstd
except ImportError:
    print("环境不足：需 Python ≥3.14（stdlib compression.zstd），请用 python3.14 调用本脚本")
    sys.exit(2)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from load import MarketLock  # noqa: E402  （locks/market.lock 共用实现，不复制漂移）
from migrate import schema_hash as db_schema_hash  # noqa: E402
from verify import load_pkg_rows, verify_package  # noqa: E402

_CST = datetime.timezone(datetime.timedelta(hours=8))

_KLINE_SQL = (
    "INSERT INTO daily_kline "
    "(market, code, date, open, high, low, close, volume, amount_cents, "
    " src, provider, as_of, ingested_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(market, code, date) DO NOTHING"
)

_RSTAT_SQL = (
    "INSERT OR REPLACE INTO restatement "
    "(market, code, date, field, old_value, new_value, reason, approved_by, applied_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_APPLIED_SQL = (
    "INSERT OR REPLACE INTO sync_applied "
    "(manifest_sha, date, schema_hash, applied_at) VALUES (?, ?, ?, ?)"
)


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def now_rfc3339():
    return datetime.datetime.now(_CST).isoformat(timespec="seconds")


def main():
    p = argparse.ArgumentParser(description="C7 本地应用：校验通过的包 → market.db（单事务幂等）")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    args = p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    root = repo_root()
    date = args.date

    db_path = os.environ.get("MARKET_DB", os.path.join(root, "data", "market.db"))
    if not os.path.isfile(db_path):
        print(f"环境不足：目标库不存在（先跑 migrate.py）: {db_path}")
        return 2
    pkg_dir = os.environ.get("PKG_DIR", os.path.join(root, "inbox", date))
    if not os.path.isdir(pkg_dir):
        print(f"FAIL 包目录不存在: {pkg_dir}（本地收包位置，可用 PKG_DIR 指定）")
        return 1

    # 1. 先要求 verify 通过（第 2/3 关；失败 → 拒收，绝不部分应用）
    passed, manifest, kline_rows, _result = verify_package(root, db_path, date, pkg_dir)
    if not passed:
        print("FAIL verify 未通过 → 拒收整包，不应用（保留旧数据）")
        return 1
    manifest_sha = manifest["sign"]

    # 2. 因子替换留桩（M2）：包含 factor → 拒绝应用（不部分应用）
    if (manifest.get("factor") or {}).get("present"):
        print("FAIL 因子整段替换留桩（M2，设计 §5.2 独立事务）："
              "本包含 factor 数据，M1 拒绝应用，不做部分应用")
        return 1

    restatement_rows = []
    if (manifest.get("restatement") or {}).get("present"):
        restatement_rows = load_pkg_rows(pkg_dir, "restatement.ndjson.zst")

    # 3. 单事务应用（锁内）
    try:
        with MarketLock(root, owner="apply.py"):
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.execute("PRAGMA busy_timeout=30000")
            try:
                cur = conn.cursor()
                row = cur.execute(
                    "SELECT applied_at FROM sync_applied WHERE manifest_sha = ?",
                    (manifest_sha,)).fetchone()
                if row is not None:
                    print(f"OK 幂等跳过：manifest_sha={manifest_sha[:12]}… "
                          f"已应用（applied_at={row[0]}，设计 §3.4 断点续传）")
                    return 0

                inserted = 0
                applied_at = now_rfc3339()
                try:
                    cur.execute("BEGIN IMMEDIATE")  # 排他写锁，WAL 只读读者不阻塞
                    for r in kline_rows:
                        cur.execute(_KLINE_SQL, (
                            r["market"], r["code"], r["date"],
                            r["open"], r["high"], r["low"], r["close"],
                            r["volume"], r["amount_cents"],
                            r["src"], r.get("provider") or r["src"],
                            r.get("as_of"), applied_at))
                        inserted += cur.rowcount  # PK 冲突 DO NOTHING → 0
                    for rr in restatement_rows:
                        cur.execute(_RSTAT_SQL, (
                            rr["market"], rr["code"], rr["date"], rr["field"],
                            rr.get("old_value"), rr.get("new_value"),
                            rr["reason"], rr["approved_by"], applied_at))
                    shash = db_schema_hash(conn)
                    cur.execute(_APPLIED_SQL, (manifest_sha, date, shash, applied_at))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    print(f"FAIL 应用异常已 ROLLBACK，本地库回到应用前状态（保留旧数据）: {e}")
                    return 1
            finally:
                conn.close()
    except RuntimeError as e:
        print(f"FAIL {e}")
        return 1

    result = {"date": date, "status": "ok", "rows": len(kline_rows),
              "inserted": inserted, "ignored": len(kline_rows) - inserted,
              "restatement": len(restatement_rows),
              "manifest_sha": manifest_sha,
              "factor": "stub(M2)", "applied_at": applied_at}
    run_dir = os.path.join(root, "run", date)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "c7_apply.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"OK apply date={date} rows={len(kline_rows)} inserted={inserted} "
          f"ignored={len(kline_rows) - inserted} restatement={len(restatement_rows)} "
          f"manifest_sha={manifest_sha[:12]}… factor=stub(M2)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
