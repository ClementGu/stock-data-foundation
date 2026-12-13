#!/usr/bin/env python3.14
"""backfill_tdx.py — 通达信 hsjday.zip 全历史回填（仅正股）

背景：normalize_tdx() 只取「目标单日」的行，用于每日增量；对 6261 只 × 约 3000 个
交易日的历史初始填充，逐日调用要遍历 12275 个文件 × 8500 次 = 不可行。本脚本一次
遍历所有 .day 文件，把全历史按品种顺序批量写库。

数据源：通达信官网「沪深京日线数据完整包」hsjday.zip
        每个 .day 为 32 字节定长记录 <IIIIIfII>：
        date(int YYYYMMDD) open high low close(int 分) amount(float 元) volume(int 股) reserved

收录范围：仅正股。ETF/LOF/转债/指数/B 股一律不收，后续另立专表。
        sh: 600/601/603/605/688/689
        sz: 000/001/002/003/300/301
        bj: 4*/8*/920*
        （sh 目录下的 000xxx 是上证系列指数、sz 下的 399xxx 是深证指数，均不在白名单）
        ETF/LOF/转债/指数/B股 一律不收，后续另立专表。

字段映射到 daily_kline：
        date int→TEXT 'YYYY-MM-DD'；OHLC int 分→REAL 元(÷100)；
        amount float 元→amount_cents int 分(round×100)；volume 原值(股)；
        src/provider='tdx'；as_of=包日期(默认 --as-of 或空)；ingested_at=运行时刻。

幂等：INSERT ... ON CONFLICT(market, code, date) DO NOTHING（只吞 PK 冲突，NOT NULL/CHECK 仍报错），
        重放不涨行。
停牌占位（OHLC 全 0）跳过并计数，不写假 0；OHLC 矛盾/非法日期/尾部残记录按契约拒收并计数。
写库前持 locks/market.lock（与 load.py / apply.py 同一把锁，设计 §7.5）。

用法：
  python3 scripts/backfill_tdx.py --zip <hsjday.zip> --db <market.db> \
      [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--as-of YYYY-MM-DD] \
      [--dry-run]

退出码：0 成功；1 数据异常（零行入库）；2 环境不足（zip/db/表 缺失、lock 超时）
"""

from __future__ import annotations

import argparse
import datetime as dt
import math
import os
import sqlite3
import struct
import sys
import urllib.parse
import zipfile
from decimal import ROUND_HALF_UP, Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from load import MarketLock, now_rfc3339, repo_root  # noqa: E402  （锁/时间戳/仓库根复用 load.py）

ROOT_DIR = repo_root()

TDX_RECORD = struct.Struct("<IIIIIfII")
BATCH = 100000
MAX_FILE_BYTES = 64 * 1024 * 1024  # 单个 .day 上限，防异常大文件吃内存
# 成交额上限（元）：×100 成「分」后仍须小于 SQLite INTEGER 上限 9.22e18
AMOUNT_MAX = 9.2e16


def load_stock_prefixes(conn) -> dict[str, set[str]] | None:
    """白名单两位前缀，运行时从 meta_symbol 取 DISTINCT——绝不硬编码。

    返回 {market: {两位前缀}}；meta_symbol 缺表或零行 → None（调用方 exit 2）。
    用两位前缀：bj 89/82 是指数段，一位前缀 4/8 会误放行 899050 等指数。
    """
    has = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta_symbol'"
    ).fetchone()
    if not has:
        return None
    rows = conn.execute(
        "SELECT DISTINCT market, substr(code, 1, 2) FROM meta_symbol"
    ).fetchall()
    if not rows:
        return None
    prefixes: dict[str, set[str]] = {}
    for market, p in rows:
        if p and len(p) == 2:
            prefixes.setdefault(market, set()).add(p)
    return prefixes or None


def is_stock(market: str, code: str, prefixes: dict[str, set[str]]) -> bool:
    """是否正股：code[:2] 必须落在 meta_symbol 该市场的 DISTINCT 两位前缀集合里。"""
    if len(code) != 6 or not code.isdigit():
        return False
    return code[:2] in prefixes.get(market, set())


def ymd_to_text(ymd: int) -> str:
    """20261210 -> '2026-12-10'。"""
    return f"{ymd // 10000:04d}-{ymd // 100 % 100:02d}-{ymd % 100:02d}"


def iter_day_files(zf: zipfile.ZipFile):
    """遍历 zip 内 {sh,sz,bj}/lday/*.day，产出 (market, code, 成员名)。"""
    for name in zf.namelist():
        p = name.replace("\\", "/")
        parts = p.split("/")
        if len(parts) != 3 or parts[1] != "lday" or not parts[2].endswith(".day"):
            continue
        market = parts[0]
        if market not in ("sh", "sz", "bj"):
            continue
        fn = parts[2]
        stem = fn[:-4]
        if len(stem) == 8 and stem[:2] in ("sh", "sz", "bj"):
            if stem[:2] != market:   # 目录与前缀不一致（如 sh/ 下出现 sz000001.day）→ 跳过
                continue
            stem = stem[2:]
        if len(stem) != 6 or not stem.isdigit():
            continue
        yield market, stem, name


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--start", default=None, help="起始日 YYYY-MM-DD（含）")
    ap.add_argument("--end", default=None, help="截止日 YYYY-MM-DD（含）")
    ap.add_argument("--as-of", dest="as_of", default=None, help="包日期 YYYY-MM-DD，写 as_of 列")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = ap.parse_args()

    if not os.path.isfile(args.zip):
        print(f"环境不足：压缩包不存在 {args.zip}", file=sys.stderr)
        return 2
    if not os.path.isfile(args.db):
        print(f"环境不足：库不存在 {args.db}（先跑 migrate.py）", file=sys.stderr)
        return 2

    try:
        start = dt.date.fromisoformat(args.start) if args.start else None
        end = dt.date.fromisoformat(args.end) if args.end else None
        as_of = dt.date.fromisoformat(args.as_of).isoformat() if args.as_of else None
    except ValueError as e:
        print(f"参数错误：--start/--end/--as-of 不是合法日期（{e}）", file=sys.stderr)
        return 2
    if start and end and start > end:
        print(f"参数错误：--start（{start}）晚于 --end（{end}）", file=sys.stderr)
        return 2

    if args.dry_run:
        return _run(args, start, end, as_of)
    # 写库必须持 locks/market.lock（设计 §7.5：每个 market.db writer 都要持锁）
    try:
        with MarketLock(ROOT_DIR, owner="backfill_tdx.py",
                        timeout=float(os.environ.get("LOCK_TIMEOUT_S", "30.0"))):
            return _run(args, start, end, as_of)
    except RuntimeError as e:
        print(f"环境不足：{e}", file=sys.stderr)
        return 2


def _run(args, start, end, as_of) -> int:
    if args.dry_run:
        # 只读打开：不产生 -wal/-shm、不持写锁，也不给误改库留机会
        # 路径按 POSIX 绝对路径显式 safe='/' 编码（本项目只部署在 macOS/Linux）
        path = os.path.abspath(args.db).replace(os.sep, "/")
        uri = "file:%s?mode=ro" % urllib.parse.quote(path, safe="/")
        conn = sqlite3.connect(uri, uri=True)
        # 双保险：即使某个分支漏判 args.dry_run，写操作也会直接 OperationalError
        conn.execute("PRAGMA query_only=1")
    else:
        conn = sqlite3.connect(args.db)
        conn.execute("PRAGMA busy_timeout=30000")
    has = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_kline'"
    ).fetchone()
    if not has:
        conn.close()
        print("环境不足：daily_kline 表不存在（迁移未应用）", file=sys.stderr)
        return 2

    # 正股白名单必须运行时从 meta_symbol 取，取不到/空 → exit 2，不得退化为全放行
    stock_prefixes = load_stock_prefixes(conn)
    if stock_prefixes is None:
        conn.close()
        print("环境不足：meta_symbol 无数据（白名单两位前缀须从 meta_symbol 取），"
              "先跑 seed_meta", file=sys.stderr)
        return 2

    ingested_at = now_rfc3339()

    sql = (
        "INSERT INTO daily_kline "
        "(market, code, date, open, high, low, close, volume, amount_cents,"
        " src, provider, as_of, ingested_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,'tdx','tdx',?,?) "
        # 只吞 (market,code,date) 主键冲突；NOT NULL / CHECK 违规仍然报错，
        # 与 load.py / apply.py 同口径（门禁裁定：禁用 INSERT OR IGNORE）
        "ON CONFLICT(market, code, date) DO NOTHING"
    )

    n_files_total = n_files_kept = n_planned = n_zero = n_bad = 0
    n_rejected = 0  # 被 is_stock 白名单拒收的文件数（per-market 见 rejected_market）
    inserted = 0  # ON CONFLICT DO NOTHING 后真实新增行数（conn.total_changes 差值）
    per_market: dict[str, int] = {}
    rejected_market: dict[str, int] = {}
    min_d: dict[str, str] = {}
    max_d: dict[str, str] = {}
    codes: set[tuple[str, str]] = set()
    batch: list[tuple] = []

    def flush(rows) -> bool:
        """写一批；返回 False 表示被约束拒绝（当前批已回滚，调用方应退出 1）。"""
        nonlocal inserted
        if args.dry_run:
            return True  # 只读连接（mode=ro + query_only）下绝不写库
        before = conn.total_changes
        try:
            conn.executemany(sql, rows)
        except sqlite3.Error as e:
            conn.rollback()
            print(
                f"数据异常：批次写入失败（{e}），已回滚该批；"
                "此前已提交批次保留，修正后重跑即可（幂等）",
                file=sys.stderr,
            )
            return False
        inserted += conn.total_changes - before
        conn.commit()
        return True

    # S6：先扫一遍包内出现的 market，逐个校验 meta_symbol 有非空两位前缀白名单；
    # 缺失则该市场全部文件会被 is_stock 拒绝，必须 fail（不得靠其它市场有 bar 报成功）。
    markets_seen: set[str] = set()
    with zipfile.ZipFile(args.zip) as zf_scan:
        for market, _code, _member in iter_day_files(zf_scan):
            markets_seen.add(market)
    missing_markets = sorted(m for m in markets_seen if not stock_prefixes.get(m))
    if missing_markets:
        conn.close()
        print(
            f"环境不足：包内出现 {missing_markets} 市场，但 meta_symbol 无对应两位前缀白名单；"
            f"这些市场的文件会被全部拒绝（先补 seed_meta 或检查包内容）",
            file=sys.stderr,
        )
        return 2

    with zipfile.ZipFile(args.zip) as zf:
        for market, code, member in iter_day_files(zf):
            n_files_total += 1
            if not is_stock(market, code, stock_prefixes):
                n_rejected += 1
                rejected_market[market] = rejected_market.get(market, 0) + 1
                continue
            # 体积预检用 ZipInfo（不解压），被拒文件不计入「命中正股文件数」
            info = zf.getinfo(member)
            if info.file_size > MAX_FILE_BYTES:
                n_bad += 1
                print(
                    f"  警告：{member} 体积 {info.file_size:,} 字节超上限"
                    f"（{MAX_FILE_BYTES:,}），已跳过",
                    file=sys.stderr,
                )
                continue
            n_files_kept += 1
            per_market.setdefault(market, 0)
            per_market[market] += 1
            codes.add((market, code))
            data = zf.read(member)
            rest = len(data) % 32
            if rest:
                n_bad += 1
                print(
                    f"  警告：{member} 尾部残记录 {rest} 字节（非 32 整数倍），已忽略",
                    file=sys.stderr,
                )
            view = memoryview(data)[: len(data) // 32 * 32]
            for d, o, h, low, c, amt, vol, _res in TDX_RECORD.iter_unpack(view):
                if not d:
                    continue
                try:
                    day = dt.date(d // 10000, d // 100 % 100, d % 100)
                except ValueError:
                    n_bad += 1
                    continue
                if start and day < start:
                    continue
                if end and day > end:
                    continue
                if not (o or h or low or c):
                    # 全 0 视为停牌占位；但量或额非 0 说明是坏数据，不能当停牌静默吞掉
                    if amt or vol:
                        n_bad += 1
                    else:
                        n_zero += 1
                    continue
                if min(o, h, low, c) <= 0:
                    n_bad += 1
                    continue
                if h < max(o, c) or low > min(o, c):
                    n_bad += 1
                    continue
                # vol 由无符号 'I' 解包（上限 2^32-1），既不会为负也不会溢出 SQLite INTEGER；
                # amt 是 float32，需挡掉 inf/NaN 与「×100 后超出 INTEGER」的超大值
                if not math.isfinite(amt) or amt < 0 or amt > AMOUNT_MAX:
                    n_bad += 1
                    continue
                ds = ymd_to_text(d)
                amount_cents = int(
                    (Decimal(str(amt)) * 100).to_integral_value(rounding=ROUND_HALF_UP)
                )
                batch.append(
                    (
                        market, code, ds,
                        o / 100, h / 100, low / 100, c / 100,
                        vol, amount_cents,
                        as_of, ingested_at,
                    )
                )
                if len(batch) >= BATCH:
                    if not flush(batch):
                        conn.close()
                        return 1
                    n_planned += len(batch)
                    batch.clear()
                cur_min, cur_max = min_d.get(market), max_d.get(market)
                if cur_min is None or ds < cur_min:
                    min_d[market] = ds
                if cur_max is None or ds > cur_max:
                    max_d[market] = ds
            if n_files_kept % 500 == 0:
                print(
                    f"  进度：正股文件 {n_files_kept}（总文件 {n_files_total}）"
                    f" 命中 bar {n_planned + len(batch):,}",
                    flush=True,
                )

    if batch:
        if not flush(batch):
            conn.close()
            return 1
        n_planned += len(batch)
        batch.clear()

    total_in_db = conn.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
    conn.close()

    print("=" * 66)
    print(f"压缩包文件总数        : {n_files_total:,}")
    print(f"命中正股文件数        : {n_files_kept:,}")
    print(f"白名单拒收文件数      : {n_rejected:,}")
    print(f"涉及品种数            : {len(codes):,}")
    for m in sorted(per_market):
        print(
            f"  {m}: {per_market[m]:,} 个正股文件 | 日期 "
            f"{min_d.get(m) or '-'} ~ {max_d.get(m) or '-'}"
        )
    for m in sorted(rejected_market):
        print(f"  {m}: 白名单拒收 {rejected_market[m]:,} 个文件")
    print(f"命中有效 bar          : {n_planned:,}（{'dry-run 未写库' if args.dry_run else '含幂等重放，未去重'}）")
    print(f"停牌占位(OHLC=0)跳过  : {n_zero:,}")
    print(f"契约拒收(OHLC矛盾等)  : {n_bad:,}")
    if args.dry_run:
        print(f"[dry-run] 库内现有行数: {total_in_db:,}（未变）")
    else:
        print(f"实际新增行            : {inserted:,}")
        print(f"幂等忽略行            : {n_planned - inserted:,}")
        print(f"库内 daily_kline 总行数: {total_in_db:,}")
    print("=" * 66)

    # 退出码看「本轮是否命中有效 bar」：全命中重复行（离线重放）属幂等成功，返回 0；
    # 一条有效 bar 都没有才是数据异常（与「实际新增行」分开统计，见上方 inserted）。
    if n_planned == 0:
        print(
            "数据异常：本次零行入库（未命中任何有效 bar，检查日期范围与包内容）",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
