#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重建品种协调层 symbol_registry（#49 设计书 §4）。

输入（只读）：
  · meta_symbol       —— TuShare 在市清单语义，权威字段=name/board
  · daily_kline       —— tdx 全历史，权威事实=是否真有 bar、首末交易日
  · trade_calendar    —— 判定「停牌 vs 退市」的交易日序
  · symbol_alias      —— 已有映射（旧代码 → 新代码）

输出（写）：symbol_registry 全量幂等重建 + 删除已不存在的品种行。

分类规则（#49 设计稿 v6 §2.2-②）：
  status: alias old 端                       → renamed（无论有无 bar/meta，历史归 new）
          last_seen == 最新交易日            → listed
          last_seen 在最近 20 个交易日内      → listed（窗口内停牌 1~19 天，不判 suspended）
          meta 在市 + 超窗口停更（≥20 交易日）→ suspended（stale_ge_20d，告警补数据）
          日历不足以判窗口                    → 有 bar 的非最新品种记 unknown（不进 universe）并告警
          零 bar 且是 alias new 端            → 继承 old 端 bar 归属后按上述规则判定
          在 meta + 零 bar + 无 alias         → unknown（必须人工裁定，不静默归类）
          其余（无 meta 且超窗口停更）        → delisted
  kind:   有 TuShare 板块登记（main/gem/star/bse）→ stock
          否则按代码段：sh 000/999→index，5→fund，11→cb，12/13→bond，6→stock
                        sz 399→index，15/16/18→fund，12→cb，10/11→bond，00/30/302→stock
                        bj 899→index，82→bond，4/8/920→stock
          判不出 → unknown

不填原则：TuShare 未覆盖的 name/board 留 NULL，绝不用 tdx 反填。

退出码：0 成功；1 数据异常（daily_kline 为空 / 聚合为空 / 写库失败）；2 环境不足（库/表缺失、锁超时）。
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
        # sz 指数只有 399 段；000/001/002/003/300/301/302 均为正股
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
    """返回「最近 N 个交易日」的下界日期；日历不足时返回 None（调用方必须显式处理）。

    trade_calendar 是 (date, exchange) 三行制，必须按单一交易所取且只取交易日，
    否则同一日期会被重复计数，窗口被压成 1/3。
    锚点固定为行情最新日 latest（date <= latest），日历预加载到未来日期不会把窗口推后。
    """
    days = [r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM trade_calendar"
        " WHERE is_trading_day = 1 AND exchange = 'sh' AND date <= ?"
        " ORDER BY date DESC LIMIT ?",
        (latest, SUSPEND_WINDOW))]
    return days[-1] if len(days) >= SUSPEND_WINDOW else None


def build_rows(conn):
    """聚合 + 分类。返回 (rows, unknown_list, warnings)；rows 为 None 表示数据不足。"""
    latest = conn.execute("SELECT MAX(date) FROM daily_kline").fetchone()[0]
    if not latest:
        return None, [], ["daily_kline 为空"]

    warnings = []
    cut = recent_cutoff(conn, latest)
    if cut is None:
        warnings.append(
            "trade_calendar 不足 %d 个交易日，停牌窗口无法判定："
            "有 bar 的非最新品种一律记 unknown，不进 universe（补日历后复核）" % SUSPEND_WINDOW)

    bars = load_bars(conn)
    alias_map = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute(
        "SELECT old_market, old_code, new_market, new_code FROM symbol_alias")}
    alias_old = set(alias_map)
    alias_new = {(m, c) for m, c in alias_map.values()}
    metas = {r[0] + "." + r[1]: r for r in conn.execute(
        "SELECT market, code, name, board FROM meta_symbol")}

    # alias new 端继承 old 端 bar 归属（v6 §2.2-②）：换码目标（如 302132）物理零 bar，
    # 但历史归 old 端（300114），继承其首末日期用于状态判定，避免走「零 bar unknown」。
    inherited = {}
    for (old_m, old_c), (new_m, new_c) in alias_map.items():
        old_key = old_m + "." + old_c
        if old_key in bars:
            inherited[new_m + "." + new_c] = bars[old_key]

    now = now_rfc3339()
    out, unknown = [], []
    unresolved = 0
    stale = []
    # 品种集合 = meta ∪ daily_kline ∪ alias 的 old 端 ∪ alias 的 new 端：
    # 换码后的旧代码（如 300114）一旦 bar 被删、又不在 meta，仍必须留一行 renamed，
    # 否则重建会把旧代码清掉，symbol_alias 变成「有源无头」；
    # 新代码（如 302132）物理零 bar 且可能不在 meta，也必须留一行（unknown），
    # 否则 alias 链末端「不在库」，check_alias_chains 会误判断链、build 挂掉。
    keys = (set(bars) | set(metas)
            | {m + "." + c for m, c in alias_old}
            | {m + "." + c for m, c in alias_new})
    for key in sorted(keys):
        market, code = key.split(".", 1)
        meta = metas.get(key)
        phys_bar = bars.get(key)
        bar = phys_bar or inherited.get(key)   # new 端继承 old 端
        first_seen, last_seen = (bar[2], bar[3]) if bar else (None, None)

        if (market, code) in alias_old:
            # old 端一律 renamed（无论有无 bar/meta），历史归 new，供 canon 折叠。
            status = "renamed"
        elif (market, code) in alias_new and not bar:
            # alias new 端物理零 bar 且无继承（old 端也零 bar）→ unknown：
            # 不静默归 delisted，也不进 universe，等回填后复核。
            status = "unknown"
        elif bar and last_seen == latest:
            status = "listed"
        elif bar and cut and last_seen >= cut:
            # 窗口内（含停牌 1~19 天）一律 listed：一天没 bar 分不清停牌还是采集缺口，
            # 判 suspended 会把缺口洗成停牌、误杀可交易票。
            status = "listed"
        elif bar and cut and last_seen < cut and meta:
            # 超窗口停更（≥20 交易日）且 meta 在市 → suspended（stale_ge_20d，告警补数据）。
            status = "suspended"
            stale.append((market, code, last_seen))
        elif bar and cut is None:
            # 日历不足无法判窗口：一律记 unknown（待补日历复核），绝不进 universe。
            status = "unknown"
            unresolved += 1
        elif meta and not bar:
            status = "unknown"
        else:
            status = "delisted"

        kind = classify_kind(market, code, meta[3] if meta else None)
        if kind == "unknown" or status == "unknown":
            unknown.append((market, code, status, kind))

        # provenance 按「物理来源」如实反映：继承 bar 的 new 端物理零 bar，不虚报 tdx。
        provenance = ("tushare+tdx" if (meta and phys_bar)
                      else "tushare" if meta
                      else "tdx" if phys_bar
                      else "alias")
        out.append((
            market, code,
            meta[2] if meta else None,      # name：TuShare 没有就留空
            meta[3] if meta else None,      # board：同上，不猜
            status, kind, first_seen, last_seen, provenance, now,
        ))

    if stale:
        warnings.append("%d 个在市品种超窗口停更，记 suspended 待补数据：%s"
                        % (len(stale), stale[:10]))
    if unresolved:
        warnings.append("%d 个非最新品种因日历不足暂记 unknown，需补日历后复核" % unresolved)
    return out, unknown, warnings


def check_alias_chains(conn, status_by_key):
    """校验 alias 链：必须终止于 registry 中「非 renamed」的代码。

    环与断链都是映射表的坏数据（映射是权威，不能猜），必须暴露并阻断重建，
    否则 v_symbol_canon 会把下游引到一个不存在或已归并的代码上。

    合法形态：单条链 + 分叉（多个旧代码指向同一新代码，公司多次更名）。
    出边唯一由 symbol_alias 的主键 (old_market, old_code) 保证，故不检测分叉。
    """
    amap = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute(
        "SELECT old_market, old_code, new_market, new_code FROM symbol_alias")}
    problems = []
    for start in sorted(amap):
        seen, cur, hit_cycle = {start}, start, False
        for _ in range(10):
            nxt = amap.get(cur)
            if nxt is None:
                break
            if nxt in seen:
                problems.append("环 %s.%s -> %s.%s" % (start[0], start[1], nxt[0], nxt[1]))
                hit_cycle = True
                break
            seen.add(nxt)
            cur = nxt
        if hit_cycle:
            continue
        st = status_by_key.get(cur)
        if st is None:
            problems.append("断链 %s.%s 末端 %s.%s 不在库"
                            % (start[0], start[1], cur[0], cur[1]))
        elif st == "renamed":
            problems.append("断链 %s.%s 末端 %s.%s 仍是 renamed"
                            % (start[0], start[1], cur[0], cur[1]))
    return problems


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
    if dry_run:
        conn = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(db_path), uri=True)
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA query_only=1")
    else:
        conn = sqlite3.connect(db_path, isolation_level=None)   # 事务由本脚本显式管理
        conn.execute("PRAGMA busy_timeout=30000")

    need = ("meta_symbol", "daily_kline", "trade_calendar", "symbol_alias")
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in need if t not in have]
    if missing:
        conn.close()
        print(f"环境不足：缺表 {missing}（先跑 migrate.py）", file=sys.stderr)
        return 2

    rows, extra, warnings = build_rows(conn)
    for w in warnings:
        print(f"⚠ {w}", file=sys.stderr)
    if rows is None:
        conn.close()
        print(f"数据异常：{'；'.join(extra)}", file=sys.stderr)
        return 1
    if not rows:
        # 空结果绝不执行清理：否则会把整张 registry 抹掉
        conn.close()
        print("数据异常：聚合结果为空，拒绝清理并退出", file=sys.stderr)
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

    problems = check_alias_chains(conn, {(r[0], r[1]): r[4] for r in rows})
    if problems:
        for p in problems[:20]:
            print(f"⚠ alias 链异常：{p}", file=sys.stderr)
        conn.close()
        print(f"数据异常：alias 链异常 {len(problems)} 条（映射表是权威数据，必须先修）",
              file=sys.stderr)
        return 1

    if dry_run:
        print("[dry-run] 未写库")
        conn.close()
        return 0

    try:
        conn.execute("BEGIN IMMEDIATE")
        # 用临时表做保留集：避免 NOT IN 拼接占位符触发变量上限，也避免空集时语法错误
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _keep"
                     " (market TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY(market, code))")
        conn.execute("DELETE FROM _keep")
        # 分批写入：真实库 6 千行级别，1k/批可把单条语句峰值与持锁抖动压到可忽略
        BATCH = 1000
        for i in range(0, len(rows), BATCH):
            chunk = rows[i:i + BATCH]
            conn.executemany("INSERT INTO _keep(market, code) VALUES (?,?)",
                             [(r[0], r[1]) for r in chunk])
            conn.executemany(SQL_UPSERT, chunk)
        deleted = conn.execute(
            "DELETE FROM symbol_registry WHERE NOT EXISTS ("
            " SELECT 1 FROM _keep k"
            " WHERE k.market = symbol_registry.market AND k.code = symbol_registry.code)"
        ).rowcount
        conn.execute("COMMIT")
    except sqlite3.Error as e:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.close()
        print(f"数据异常：写入失败（{e}），已回滚", file=sys.stderr)
        return 1
    print(f"已写入 symbol_registry {len(rows):,} 行，清理已消失品种 {deleted:,} 行")
    conn.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description="重建 symbol_registry（幂等）")
    ap.add_argument("--db", default=os.path.join(ROOT_DIR, "data", "market.db"))
    ap.add_argument("--dry-run", action="store_true",
                    help="只读预览；仍执行全部校验，数据异常同样返回非 0")
    args = ap.parse_args()

    if args.dry_run:
        # 只读预览不加写锁：写库是单事务原子提交，读事务只会看到提交前/后的完整快照，
        # 不存在「upsert 已写、delete 未执行」的半套状态；加锁反而会改写真实 locks 目录。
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
