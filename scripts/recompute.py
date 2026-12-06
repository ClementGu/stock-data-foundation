#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""adj_price 局部重算（M2-3，派单 13-派单-M2-3-豆包.md，设计 §5.4/§5.5/§2.6-10）。

--since D 语义 = 因子变更生效日（openclaw 2026-12-07 裁定，PR 描述须复述）：
  - hfq（后复权，锚定最早）：只重算 date >= D 的行；date < D 的行
    close_hfq **逐行不变**（新 exdate=D 因子不影响 D 之前行的有效因子）；
  - qfq（前复权，锚定最新）：最新因子一变全历史都变 → **整段重算该 code**
    的 close_qfq，输出标 qfq_full_recalc=true；
  - 只重算 --codes 指定或「该 D 有因子变更」（factor.exdate=D）的 code，
    禁无差别全库重灌（§5.5）；幂等：同 --since 同 --codes 重跑逐行相同；
  - D 必须在 trade_calendar 内且为交易日，缺表/越界 → exit 2。

失败负例（T07 扩展，断电/磁盘满/组合）：
  - RECOMPUTE_CRASH_AT=before_commit：提交前 os._exit(9)（断电等价注入）
    → 事务未 COMMIT，重启后 adj_price 与重算前逐行相同（WAL 原子性）；
  - RECOMPUTE_IOFAIL_AT=before_commit：提交前抛 OSError（磁盘满等价注入）
    → ROLLBACK，adj_price 与 factor_version 不变；
  - 因子替换成功但重算失败：因子不回退、adj_price 保持旧值，
    recompute.json 记 status=fail + factor_price_inconsistent=true
    （因子新/价格旧，禁静默不一致，显式标记 + 告警）；
  - 连续失败 3 次熔断：复用 run/factor_swap_state.json（与 apply.py 同一
    计数器与机制，不重复造轮子）。

环境契约（设计 §2.7）：REPO_ROOT（缺省脚本定位仓库根）；MARKET_DB（缺省
<repo>/data/market.db）。输出 run/<D>/recompute.json：
  {since, codes, hfq_rows, qfq_rows, qfq_full_recalc, duration_ms[, ...]}
退出码：0 成功；1 失败（已回滚）；2 环境不足/参数校验失败。
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply import now_rfc3339, read_fail_streak, write_fail_streak, repo_root  # noqa: E402


def load_factors(conn, market, code):
    """该 code 全部因子行，按 exdate 升序：[(exdate, hfq, qfq), ...]。"""
    return conn.execute(
        "SELECT exdate, hfq, qfq FROM factor WHERE market=? AND code=? "
        "ORDER BY exdate", (market, code)).fetchall()


def effective_factors(factor_rows, date):
    """date 的有效因子：exdate <= date 的最近一条；更早（上市至首次除权）→ 1.0。"""
    hfq, qfq = 1.0, 1.0
    for ex, h, q in factor_rows:
        if ex <= date:
            hfq, qfq = h, q
        else:
            break
    return hfq, qfq


def recompute_code(cur, market, code, since):
    """单 code 重算（§5.5 边界：只载该 code，禁全库重灌）。

    date >= D：close_hfq/close_qfq 两列都重算（REPLACE 覆盖旧行）；
    date <  D：close_hfq 保持原值（逐行不变，openclaw 裁定语义），
               close_qfq 按最新因子整段重算（qfq_full_recalc）。
               （kline 行在 adj_price 缺行时按重算值补齐，不静默丢行。）
    返回 (hfq_rows, qfq_rows)：date>=D 行数 / 全段行数。
    """
    factors = load_factors(cur, market, code)
    rows = cur.execute(
        "SELECT k.date, k.close, a.close_hfq FROM daily_kline k "
        "LEFT JOIN adj_price a ON a.market=k.market AND a.code=k.code "
        "AND a.date=k.date WHERE k.market=? AND k.code=? ORDER BY k.date",
        (market, code)).fetchall()
    hfq_rows = qfq_rows = 0
    for date, close, old_hfq in rows:
        qfq_rows += 1
        hfq_eff, qfq_eff = effective_factors(factors, date)
        if date >= since:
            hfq_val = close * hfq_eff          # D 起两列都重算
            hfq_rows += 1
        else:
            # D 之前：hfq 锚定最早，有效因子未变 → 保持原值（缺行按重算值补齐）
            hfq_val = old_hfq if old_hfq is not None else close * hfq_eff
        cur.execute(
            "INSERT OR REPLACE INTO adj_price(market, code, date, "
            "close_hfq, close_qfq) VALUES (?, ?, ?, ?, ?)",
            (market, code, date, hfq_val, close * qfq_eff))
    return hfq_rows, qfq_rows


def write_result(root, since, payload):
    run_dir = os.path.join(root, "run", since)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "recompute.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def main():
    p = argparse.ArgumentParser(
        description="adj_price 局部重算（--since=因子变更生效日，M2-3）")
    p.add_argument("--since", required=True, help="因子变更生效日 YYYY-MM-DD")
    p.add_argument("--codes", default=None,
                   help="重算品种 market.code 逗号分隔；缺省=该 D 有因子变更的 code")
    args = p.parse_args()

    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
        print("FAIL --since 须为 YYYY-MM-DD")
        return 2
    since = args.since
    root = repo_root()
    db_path = os.environ.get("MARKET_DB", os.path.join(root, "data", "market.db"))
    if not os.path.isfile(db_path):
        print(f"环境不足：目标库不存在: {db_path}")
        return 2

    # D 必须在 trade_calendar 内且为交易日（缺表/越界/非交易日 → exit 2）
    conn = sqlite3.connect(db_path)
    try:
        try:
            cal = conn.execute(
                "SELECT is_trading_day FROM trade_calendar WHERE date=?",
                (since,)).fetchone()
        except sqlite3.OperationalError as e:
            print(f"环境不足：trade_calendar 查询失败（缺表或库异常）: {e}")
            return 2
        if cal is None or cal[0] != 1:
            print(f"FAIL --since {since} 不在 trade_calendar 内"
                  f"（{'无该日历行' if cal is None else '非交易日'}），"
                  f"须为有因子变更的交易日")
            return 2

        # code 集：--codes 显式指定，或「该 D 有因子变更」（factor.exdate=D）
        if args.codes:
            codes = []
            for item in args.codes.split(","):
                item = item.strip()
                if not item or "." not in item:
                    print(f"FAIL --codes 条目非法（须 market.code）: {item!r}")
                    return 2
                market, code = item.split(".", 1)
                codes.append((market, code))
        else:
            codes = conn.execute(
                "SELECT DISTINCT market, code FROM factor WHERE exdate=?",
                (since,)).fetchall()
        if not codes:
            print(f"FAIL 无可重算品种：--since {since} 无因子变更记录"
                  f"（factor.exdate 无该日），且未显式指定 --codes")
            return 2

        # 熔断（§5.4，复用 factor_swap_state：与 apply.py 同一计数器）
        streak = read_fail_streak(root)
        if streak >= 3:
            print(f"FAIL 重算连续失败 {streak} 次 ≥ 3 → 停止自动重算，"
                  f"转人工告警（设计 §5.4，复用 factor_swap_state）")
            return 1

        t0 = time.monotonic()
        cur = conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            hfq_rows = qfq_rows = 0
            for market, code in codes:
                h, q = recompute_code(cur, market, code, since)
                hfq_rows += h
                qfq_rows += q
            # 断电等价注入：COMMIT 前杀进程（未提交 → 事务回滚，无半段）
            if os.environ.get("RECOMPUTE_CRASH_AT") == "before_commit":
                sys.stdout.flush()
                os._exit(9)
            # 磁盘满等价注入：COMMIT 前模拟写入失败 → 异常回滚
            if os.environ.get("RECOMPUTE_IOFAIL_AT") == "before_commit":
                raise OSError("simulated disk full (RECOMPUTE_IOFAIL_AT)")
            conn.commit()
        except Exception as e:
            conn.rollback()
            write_fail_streak(root, streak + 1)
            duration_ms = int((time.monotonic() - t0) * 1000)
            # 因子替换成功但重算失败：因子不回退、adj_price 保持旧值——
            # 显式标记禁静默不一致（T07 组合负例）+ 告警
            factor_price_inconsistent = bool(cur.execute(
                "SELECT 1 FROM factor WHERE exdate=? LIMIT 1", (since,)).fetchone())
            write_result(root, since, {
                "status": "fail", "since": since,
                "codes": [f"{m}.{c}" for m, c in codes],
                "hfq_rows": 0, "qfq_rows": 0, "qfq_full_recalc": False,
                "duration_ms": duration_ms, "error": f"{type(e).__name__}: {e}",
                "factor_price_inconsistent": factor_price_inconsistent,
                "fail_streak": streak + 1})
            if factor_price_inconsistent:
                print(f"WARN 因子新/价格旧不一致：factor.exdate={since} 已存在"
                      f"但本次 adj_price 重算失败（已 ROLLBACK 保持旧值），"
                      f"须人工核查后重跑（禁静默不一致，设计 §5.4/T07）")
            print(f"FAIL 重算异常已 ROLLBACK，adj_price/factor/factor_version "
                  f"保持重算前状态（连续失败 {streak + 1}/3）: {e}")
            return 1
        write_fail_streak(root, 0)
        duration_ms = int((time.monotonic() - t0) * 1000)
    finally:
        conn.close()

    write_result(root, since, {
        "status": "ok", "since": since,
        "codes": [f"{m}.{c}" for m, c in codes],
        "hfq_rows": hfq_rows, "qfq_rows": qfq_rows,
        "qfq_full_recalc": True,   # qfq 锚定最新：整段重算（openclaw 裁定）
        "duration_ms": duration_ms,
        "finished_at": now_rfc3339()})
    print(f"OK recompute since={since} codes={len(codes)} "
          f"hfq_rows={hfq_rows}（date>=D 两列重算） "
          f"qfq_rows={qfq_rows}（整段重算 close_qfq，qfq_full_recalc=true） "
          f"duration_ms={duration_ms} out=run/{since}/recompute.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
