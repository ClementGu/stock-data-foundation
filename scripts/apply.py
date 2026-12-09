#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""apply.py — C7 本地应用（设计 §3.4 事务边界 + §5 因子整段替换，openclaw 派单 M1-4/M2-1）。

本地把校验通过的包落库，语义（设计 §3.4，M3[workbuddy] 修正）：
  1. **先要求 verify 通过**（第 2/3 关，scripts/verify.py）：不通过 → 拒收整包、
     保留旧数据，绝不部分应用；
  2. 幂等：`sync_applied(manifest_sha)` 已存在 → 直接跳过（同包重复应用安全）；
     manifest_sha 取 manifest.sign（包内容唯一指纹，稳定于同一逻辑包）；
  3. **因子整段替换（§5，独立于包主事务）**：M1 的「带 factor 一律拒绝」桩已由
     本版替换。§5.1 判定（factor_version.last_exdate vs 包版本，只读 query_only）
     → §5.2 独立事务整段替换（DELETE factor → 全量重灌 → 重建 factor_version →
     清该 code adj_price 并按 §5.5 单品种重算，一次 COMMIT，不与 kline 交织）。
     排在包主事务**之后**：adj_price 重算覆盖当日新行；主事务失败时因子未动、
     重放全新走；因子失败时 sync_applied 已写但幂等跳过分支会补同步——两个
     方向均幂等安全；
  4. `BEGIN IMMEDIATE` 包主事务（排他写锁，与只读 WAL 读者不互斥）：
       kline 逐行 INSERT ... ON CONFLICT(market,code,date) DO NOTHING（幂等）；
       restatement INSERT OR REPLACE（同 (m,c,d,field) 允许覆盖）；
       写 applied 标记 sync_applied(manifest_sha, date, schema_hash, applied_at)；
     COMMIT。
  5. 任一步异常 → ROLLBACK，本地库回到应用前状态，保留旧数据；
  6. §5.4 恢复：启动先 `PRAGMA integrity_check`（非 ok 停）；连续替换失败 3 次
     → 停自动应用转人工（run/factor_swap_state.json 计数，成功自动清零；
     熔断触发后须人工核查并删除该计数文件方可恢复自动应用）；
  7. 持 locks/market.lock（flock 互斥，复用 load.py MarketLock，超时退出 1）。

环境契约（设计 §2.7）：REPO_ROOT（缺省脚本定位仓库根）；MARKET_DB（缺省
<repo>/data/market.db）；PKG_DIR（包目录，缺省 <repo>/inbox/<date>，与
verify.py 一致）；FACTOR_RECALC_MODE=memory|stream（§5.5，默认 memory）。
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


# ---- M2-1 因子整段替换（设计 §5，替 M1 拒绝桩）----

def group_factor_rows(factor_rows):
    """包内 factor 行按 (market,code) 聚合。
    版本标识 = 该 code 包内最大 exdate（last_exdate，与 manifest.factor.versions
    同源——pack 以行数据生成 versions）。"""
    groups = {}
    for r in factor_rows:
        key = (r["market"], r["code"])
        g = groups.setdefault(key, {"rows": []})
        g["rows"].append((r["exdate"], float(r["hfq"]), float(r["qfq"])))
    for g in groups.values():
        g["rows"].sort(key=lambda x: x[0])
        g["version"] = g["rows"][-1][0]
    return groups


def factor_changed(groups, db_path):
    """§5.1 判定（本地只读侧 query_only，禁止反向写 factor_version [裁定·一]）：
    本地 factor_version.last_exdate 与包版本（max exdate）比对；
    不等或缺失 → 该 (market,code) 需整段替换；一致 → 跳过（幂等）。"""
    conn = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    try:
        changed, unchanged = [], []
        for (m, c), g in groups.items():
            row = conn.execute(
                "SELECT last_exdate FROM factor_version WHERE market=? AND code=?",
                (m, c)).fetchone()
            if row is None or row[0] != g["version"]:
                changed.append((m, c))
            else:
                unchanged.append((m, c))
    finally:
        conn.close()
    return changed, unchanged


def recalc_adj_price(conn, market, code, factor_rows):
    """§5.5 单品种复权价重算：只载入该 code 的 factor 行（几十行）+
    daily_kline 行（数千行），禁全库重灌。FACTOR_RECALC_MODE=memory|stream。
    每日有效因子 = exdate <= date 的最近一条；更早（上市至首次除权）→ 1.0。
    close_hfq = close × hfq；close_qfq = close × qfq。返回重算行数。"""
    mode = os.environ.get("FACTOR_RECALC_MODE", "memory")
    if mode not in ("memory", "stream"):
        print(f"WARN FACTOR_RECALC_MODE={mode!r} 非法，按默认 memory")
        mode = "memory"
    ins = ("INSERT INTO adj_price(market, code, date, close_hfq, close_qfq) "
           "VALUES (?, ?, ?, ?, ?)")
    n = 0
    wcur = conn.cursor()  # 写游标与流式读游标分离（stream 模式同 cursor 会重置结果集）
    if mode == "memory":
        klines = conn.cursor().execute(
            "SELECT date, close FROM daily_kline WHERE market=? AND code=? "
            "ORDER BY date", (market, code)).fetchall()
        for date, close in klines:
            hfq = qfq = 1.0
            for ex, h, q in factor_rows:  # 已按 exdate 升序
                if ex <= date:
                    hfq, qfq = h, q
                else:
                    break
            wcur.execute(ins, (market, code, date, close * hfq, close * qfq))
            n += 1
    else:  # stream：kline 逐行流式，因子指针单调推进（峰值恒定，供内存紧张机器）
        rcur = conn.cursor()
        rcur.execute("SELECT date, close FROM daily_kline "
                     "WHERE market=? AND code=? ORDER BY date", (market, code))
        fi, hfq, qfq = 0, 1.0, 1.0
        while True:
            row = rcur.fetchone()
            if row is None:
                break
            date, close = row
            while fi < len(factor_rows) and factor_rows[fi][0] <= date:
                hfq, qfq = factor_rows[fi][1], factor_rows[fi][2]
                fi += 1
            wcur.execute(ins, (market, code, date, close * hfq, close * qfq))
            n += 1
    return n


def swap_factors(conn, groups, changed):
    """§5.2 替换事务：独立于包主事务、一次 COMMIT、不按文件分段提交。
    每个涉及 (market,code) 整段：DELETE factor → 全量重灌 → 重建
    factor_version → DELETE adj_price + §5.5 单品种重算（同事务内）。
    任一步异常由调用方 ROLLBACK（§5.3：WAL 下读者不见半段）。"""
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    adj_rows = 0
    for (m, c) in changed:
        g = groups[(m, c)]
        cur.execute("DELETE FROM factor WHERE market=? AND code=?", (m, c))
        cur.executemany(
            "INSERT INTO factor(market, code, exdate, hfq, qfq) "
            "VALUES (?, ?, ?, ?, ?)",
            [(m, c, ex, hfq, qfq) for ex, hfq, qfq in g["rows"]])
        cur.execute("DELETE FROM factor_version WHERE market=? AND code=?", (m, c))
        cur.execute("INSERT INTO factor_version(market, code, last_exdate, "
                    "updated_at) VALUES (?, ?, ?, ?)",
                    (m, c, g["version"], now_rfc3339()))
        cur.execute("DELETE FROM adj_price WHERE market=? AND code=?", (m, c))
        adj_rows += recalc_adj_price(conn, m, c, g["rows"])
    conn.commit()
    return adj_rows


def _swap_state_path(root):
    return os.path.join(root, "run", "factor_swap_state.json")


def apply_factor_swap(root, conn, db_path, factor_rows):
    """§5 因子整段替换总入口（判定 → 熔断 → 独立事务）。
    返回统计 dict；版本一致（幂等跳过）不动库；失败返回 None（调用方 exit 1）。"""
    stat = {"codes": 0, "swapped": 0, "skipped": 0, "adj_rows": 0,
            "recalc_mode": os.environ.get("FACTOR_RECALC_MODE", "memory")}
    groups = group_factor_rows(factor_rows)
    stat["codes"] = len(groups)
    if not groups:
        return stat
    changed, unchanged = factor_changed(groups, db_path)
    stat["swapped"], stat["skipped"] = len(changed), len(unchanged)
    if not changed:
        return stat  # §5.1 一致 → 跳过（幂等，本地只读不反向写）
    streak = read_fail_streak(root)
    if streak >= 3:
        print(f"FAIL 因子替换连续失败 {streak} 次 ≥ 3 → 停止自动应用，"
              f"转人工告警（设计 §5.4）")
        return None
    try:
        stat["adj_rows"] = swap_factors(conn, groups, changed)
    except Exception as e:
        conn.rollback()
        write_fail_streak(root, streak + 1)
        print(f"FAIL 因子替换异常已 ROLLBACK，factor/factor_version/adj_price "
              f"保持替换前状态（连续失败 {streak + 1}/3）: {e}")
        return None
    write_fail_streak(root, 0)
    print(f"OK 因子整段替换 {len(changed)}/{len(groups)} code → "
          f"adj_price 重算 {stat['adj_rows']} 行（{stat['recalc_mode']} 模式，"
          f"独立事务）")
    return stat


def read_fail_streak(root):
    """§5.4 连续失败计数（持久化，成功清零）。读不到视为 0（不阻断首跑）。"""
    p = _swap_state_path(root)
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as f:
                return int(json.load(f).get("fail_streak", 0))
        except (ValueError, OSError):
            return 0
    return 0


def write_fail_streak(root, n):
    os.makedirs(os.path.dirname(_swap_state_path(root)), exist_ok=True)
    with open(_swap_state_path(root), "w", encoding="utf-8") as f:
        json.dump({"fail_streak": n, "updated_at": now_rfc3339()}, f,
                  ensure_ascii=False, indent=2)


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

    # 2. 因子数据装载（M2-1：整段替换，替 M1 拒绝桩）
    factor_rows = []
    if (manifest.get("factor") or {}).get("present"):
        factor_rows = load_pkg_rows(pkg_dir, "factor.ndjson.zst")

    restatement_rows = []
    if (manifest.get("restatement") or {}).get("present"):
        restatement_rows = load_pkg_rows(pkg_dir, "restatement.ndjson.zst")

    # 3. 应用（锁内）：integrity_check → 幂等判定（含因子补同步）→ kline 主事务
    #    → 因子独立替换事务（在主事务之后：adj_price 重算含当日新行）
    #    锁超时（§7.5）默认 30s；LOCK_TIMEOUT_S 可覆盖（测试锁竞争用，不改语义）
    lock_timeout = float(os.environ.get("LOCK_TIMEOUT_S", "30.0"))
    try:
        with MarketLock(root, timeout=lock_timeout, owner="apply.py"):
            conn = sqlite3.connect(db_path, timeout=30.0)
            conn.execute("PRAGMA busy_timeout=30000")
            try:
                cur = conn.cursor()
                row = cur.execute(
                    "SELECT applied_at FROM sync_applied WHERE manifest_sha = ?",
                    (manifest_sha,)).fetchone()
                if row is not None:
                    # 幂等跳过（§3.4 断点续传）；因子独立于主事务（§5.2），
                    # 若上次因子事务在主事务成功后失败（sync_applied 已写而
                    # factor 未同步），在此补替换后再跳过，杜绝因子被吞
                    factor_stat = apply_factor_swap(root, conn, db_path, factor_rows)
                    if factor_stat is None:
                        return 1
                    print(f"OK 幂等跳过：manifest_sha={manifest_sha[:12]}… "
                          f"已应用（applied_at={row[0]}，设计 §3.4 断点续传）")
                    return 0

                # 3a. §5.4 恢复：启动先查完整性（断电/磁盘满后 WAL 不半提交）
                ic = conn.execute("PRAGMA integrity_check").fetchone()[0]
                if ic != "ok":
                    print(f"FAIL integrity_check 非 ok（{ic}）→ 停自动应用，"
                          f"转人工（设计 §5.4）")
                    return 1

                # 3b. 包主事务（§3.4）：kline + restatement + sync_applied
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

                # 3c. M2-1 因子整段替换（§5.1 判定 → §5.2 独立事务）：
                #     在主事务之后——adj_price 重算覆盖当日新行；主事务失败时
                #     因子未动（重放全新走），因子失败时 sync_applied 已写但
                #     幂等分支会补同步（见上），两个方向均幂等安全
                factor_stat = apply_factor_swap(root, conn, db_path, factor_rows)
                if factor_stat is None:
                    return 1
            finally:
                conn.close()
    except RuntimeError as e:
        # §9.1 契约：锁超时=环境失败 → exit 2（未进事务，零部分写入）
        print(f"FAIL {e}")
        return 2

    result = {"date": date, "status": "ok", "rows": len(kline_rows),
              "inserted": inserted, "ignored": len(kline_rows) - inserted,
              "restatement": len(restatement_rows),
              "manifest_sha": manifest_sha,
              "factor": factor_stat, "applied_at": applied_at}
    run_dir = os.path.join(root, "run", date)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "c7_apply.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"OK apply date={date} rows={len(kline_rows)} inserted={inserted} "
          f"ignored={len(kline_rows) - inserted} restatement={len(restatement_rows)} "
          f"manifest_sha={manifest_sha[:12]}… factor=swapped:{factor_stat['swapped']}"
          f"/{factor_stat['codes']} adj:{factor_stat['adj_rows']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
