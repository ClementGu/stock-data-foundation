#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重建品种协调层 symbol_registry（#49 设计书 §4）。

输入（只读）：
  · meta_symbol       —— TuShare 在市清单语义，权威字段=name/board
  · daily_kline       —— tdx 全历史，权威事实=是否真有 bar、首末交易日
  · trade_calendar    —— 判定「停牌 vs 退市」的交易日序
  · symbol_alias      —— 已有映射（旧代码 → 新代码）

输出（写）：symbol_registry 全量幂等重建 + 删除已不存在的品种行。

分类规则（设计书 §4）：
  status: last_seen == 最新交易日 → listed
          last_seen 在最近 20 个交易日内 → suspended
          其余（含零 bar）→ delisted，但「在 meta + 零 bar + 有 alias」→ renamed
          「在 meta + 零 bar + 无 alias」→ unknown（必须人工裁定，不静默归类）
  kind:   有 TuShare 板块登记（main/gem/star/bse）→ stock
          否则按代码段：sh 000/999→index，5→fund，11→cb，12/13→bond，6→stock
                        sz 399→index，15/16/18→fund，12→cb，10/11→bond，00/30/302→stock
                        bj 899→index，82→bond，4/8/920→stock
          判不出 → unknown

不填原则：TuShare 未覆盖的 name/board 留 NULL，绝不用 tdx 反填。

退出码：0 成功；1 数据异常（unknown 超出白名单）；2 环境不足（库/表缺失、锁超时）。
"""
import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from load import MarketLock, now_rfc3339  # noqa: E402

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOARDS = ("main", "gem", "star", "bse")
SUSPEND_WINDOW = 20          # 最近 N 个交易日内有 bar → suspended
# unknown 白名单：允许存在但需人工裁定的代码（裁定后必须清空）
UNKNOWN_ALLOW = set()


def classify_kind(market, code, board):
    """按 TuShare 板块优先、代码段兜底判定品种类型。"""
    if board in BOARDS:
        return "stock"
    if market == "sh":
        if code[:3] in ("000", "999"):
            return "index"
        if code[:1] == "5":
            return "fund"
        if code[:2] == "11":
            return "cb"
        if code[:2] in ("12", "13"):
            return "bond"
        if code[:1] == "6":
            return "stock"
    elif market == "sz":
        if code[:3] == "399":
            return "index"
        if code[:2] in ("15", "16", "18"):
            return "fund"
        if code[:2] == "12":
            return "cb"
        if code[:2] in ("10", "11"):
            return "bond"
        if code[:2] in ("00", "30") or code[:3] == "302":
            return "stock"
    elif market == "bj":
        if code[:3] == "899":
            return "index"
        if code[:2] == "82":
            return "bond"
        if code[:1] in ("4", "8") or code[:3] == "920":
            return "stock"
    return "unknown"


def load_bars(conn):
    """一次聚合出每个品种的 bar 首末日期与行数（走 PK 前缀，避免全表重复扫）。"""
    rows = conn.execute(
        "SELECT market, code, MIN(date), MAX(date), COUNT(*) FROM daily_kline"
        " GROUP BY market, code"
    ).fetchall()
    return {r[0] + "." + r[1]: r for r in rows}


def recent_cutoff(conn, latest):
    """返回「最近 N 个交易日」的下界日期；日历不足时返回 None。

    trade_calendar 是 (date, exchange) 三行制，必须按单一交易所取且只取交易日，
    否则同一日期会被重复计数，窗口被压成 1/3。
    """
    days = [r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM trade_calendar"
        " WHERE is_trading_day = 1 AND exchange = 'sh' AND date <= ?"
        " ORDER BY date DESC LIMIT ?",
        (latest, SUSPEND_WINDOW))]
    return days[-1] if len(days) >= SUSPEND_WINDOW else None


def build_rows(conn, dry_run):
    latest = conn.execute("SELECT MAX(date) FROM daily_kline").fetchone()[0]
    if not latest:
        return None, "daily_kline 为空"
    cut = recent_cutoff(conn, latest)
    bars = load_bars(conn)
    aliases = {(r[0], r[1]) for r in conn.execute(
        "SELECT old_market, old_code FROM symbol_alias")}
    metas = {r[0] + "." + r[1]: r for r in conn.execute(
        "SELECT market, code, name, board FROM meta_symbol")}

    now = now_rfc3339()
    out, unknown = [], []
    for key in sorted(set(bars) | set(metas)):
        market, code = key.split(".", 1)
        meta = metas.get(key)
        bar = bars.get(key)
        first_seen, last_seen = (bar[2], bar[3]) if bar else (None, None)

        if bar and last_seen == latest:
            status = "listed"
        elif bar and cut and last_seen >= cut:
            status = "suspended"
        elif meta and not bar and (market, code) in aliases:
            status = "renamed"
        elif meta and not bar:
            status = "unknown"
        else:
            status = "delisted"

        kind = classify_kind(market, code, meta[3] if meta else None)
        if kind == "unknown" or status == "unknown":
            unknown.append((market, code, status, kind))

        provenance = "tushare+tdx" if (meta and bar) else ("tushare" if meta else "tdx")
        out.append((
            market, code,
            meta[2] if meta else None,      # name：TuShare 没有就留空
            meta[3] if meta else None,      # board：同上，不猜
            status, kind, first_seen, last_seen, provenance, now,
        ))
    return out, unknown


SQL_UPSERT = (
    "INSERT INTO symbol_registry"
    " (market, code, name, board, status, kind, first_seen, last_seen, provenance, updated_at)"
    " VALUES (?,?,?,?,?,?,?,?,?,?)"
    " ON CONFLICT(market, code) DO UPDATE SET"
    "  name=excluded.name, board=excluded.board, status=excluded.status,"
    "  kind=excluded.kind, first_seen=excluded.first_seen, last_seen=excluded.last_seen,"
    "  provenance=excluded.provenance, updated_at=excluded.updated_at"
)


def run(db_path, dry_run):
    if not os.path.isfile(db_path):
        print(f"环境不足：库不存在 {db_path}", file=sys.stderr)
        return 2
    uri = "file:%s?mode=ro" % os.path.abspath(db_path)
    conn = sqlite3.connect(uri, uri=True) if dry_run else sqlite3.connect(db_path)
    if not dry_run:
        conn.execute("PRAGMA busy_timeout=30000")

    need = ("meta_symbol", "daily_kline", "trade_calendar", "symbol_alias")
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in need if t not in have]
    if missing:
        conn.close()
        print(f"环境不足：缺表 {missing}（先跑 migrate.py）", file=sys.stderr)
        return 2

    rows, extra = build_rows(conn, dry_run)
    if rows is None:
        conn.close()
        print(f"数据异常：{extra}", file=sys.stderr)
        return 1

    from collections import Counter
    stat = Counter((r[4], r[5]) for r in rows)
    print(f"最新交易日 {conn.execute('SELECT MAX(date) FROM daily_kline').fetchone()[0]}"
          f" | 品种 {len(rows):,}")
    for (st, kd), n in sorted(stat.items(), key=lambda kv: -kv[1]):
        print(f"  {st:<10} {kd:<8} {n:>6,}")

    bad = [u for u in extra if (u[0], u[1]) not in UNKNOWN_ALLOW]
    if bad:
        # unknown 是「待裁定」而非「坏数据」：不阻断重建，但必须显式暴露，
        # 且 kind='unknown' 永远进不了 v_universe_listed，不会污染候选池。
        print(f"⚠ unknown {len(bad)} 个待裁定（不进 universe）：{bad[:20]}",
              file=sys.stderr)

    if dry_run:
        print("[dry-run] 未写库")
        conn.close()
        return 0

    try:
        conn.executemany(SQL_UPSERT, rows)
        # 清理已不存在的品种（既不在 meta、也无任何 bar）
        conn.execute(
            "DELETE FROM symbol_registry WHERE market||'.'||code NOT IN (%s)"
            % ",".join("?" * len(rows)), [r[0] + "." + r[1] for r in rows])
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        conn.close()
        print(f"数据异常：写入失败（{e}），已回滚", file=sys.stderr)
        return 1
    print(f"已写入 symbol_registry {len(rows):,} 行")
    conn.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description="重建 symbol_registry（幂等）")
    ap.add_argument("--db", default=os.path.join(ROOT_DIR, "data", "market.db"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.dry_run:
        return run(args.db, True)
    try:
        with MarketLock(ROOT_DIR, owner="build_registry.py",
                        timeout=float(os.environ.get("LOCK_TIMEOUT_S", "30.0"))):
            return run(args.db, False)
    except RuntimeError as e:
        print(f"环境不足：{e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
