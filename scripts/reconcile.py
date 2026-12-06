#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reconcile.py — C8 日对账（设计 §7.1/§7.4，openclaw M1-5 派单）。

三种模式：
  --mode export  [--source db|pkg]：导出对账结果 JSON（对端/本端各自的
    「三项聚合」），db = 本地只读库（v_daily_kline），pkg = 包内
    kline.ndjson.zst 解压后逐行计算（配 manifest 交叉核对 cnt/sum）。
  --mode daily   --remote-json <file>：本地库三项 vs 对端文件逐项比对。
  --mode noop    ：非交易日防误报——确认无包无变更即 OK（§6 末条）。

三项判据（§7.1，不增不减）：
  cnt               行数（COUNT）
  sum_amount_cents  整数求和（P0-3 分存储，整数差=0 才算平，禁 REAL）
  rowhash_all       ORDER BY market,code 逐行 SHA1(market|code|date|open|high|
                    low|close|volume|amount_cents) 后聚合（再 SHA1 拼接串）

  三项逐项相等才 OK；任一不等 → exit 1，出工单 tickets/REC-<date>-<seq>.md
  （首个差异 market/code + 两端 hash + 两端计数），**不自动修**（§7.1/R9）。

数值格式约定（两端一致的前提）：浮点用 repr()（最短往返表示），整数原样；
行串分隔符 "|"；行哈希 sha1().hexdigest()；聚合 = sha1(各行哈希串拼接)。

环境契约（设计 §2.7）：REPO_ROOT（缺省脚本定位仓库根）；MARKET_DB（缺省
<repo>/data/market.db，只读连接 mode=ro + query_only=1，§7.5）；
PKG_DIR（包目录，缺省 <repo>/inbox/<date>，与 verify.py 一致）。
退出码：0 平/OK；1 差额/失败；2 环境/配置不足。
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys

try:
    from compression import zstd
except ImportError:
    zstd = None  # 仅 --source pkg 需要；db/noop/daily 模式不依赖

_CST = datetime.timezone(datetime.timedelta(hours=8))

AGG_KEYS = ("cnt", "sum_amount_cents", "rowhash_all")


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def now_rfc3339():
    return datetime.datetime.now(_CST).isoformat(timespec="seconds")


def row_string(market, code, date, o, h, lo, c, volume, amount_cents):
    """§7.1 行哈希源串：market|code|date|open|high|low|close|volume|amount_cents。
    浮点 repr()（最短往返），整数原样——两端同脚本同格式，判等的唯一约定。"""
    return "|".join([str(market), str(code), str(date), repr(o), repr(h),
                     repr(lo), repr(c), str(volume), str(amount_cents)])


def row_hash(parts):
    return hashlib.sha1(row_string(*parts).encode("utf-8")).hexdigest()


def agg_rowhash_all(row_hashes):
    """聚合：sha1(按序拼接的全部行哈希)。"""
    return hashlib.sha1("".join(row_hashes).encode("utf-8")).hexdigest()


def read_only_conn(db_path):
    """§7.5 只读连接：mode=ro + query_only=1，与写锁不互斥。"""
    uri = "file:" + db_path + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only=1")
    return conn


def aggregates_from_db(db_path, date):
    """本地侧：v_daily_kline WHERE date=D（显式列，禁 SELECT *，§2.6-9）。"""
    conn = read_only_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT market, code, date, open, high, low, close, volume, "
            "amount_cents FROM v_daily_kline WHERE date = ? "
            "ORDER BY market, code", (date,)).fetchall()
    finally:
        conn.close()
    return build_aggregates(rows, date)


def build_aggregates(rows, date):
    """rows: [(market,code,date,o,h,l,c,v,amount_cents)]（已按 market,code 序）。"""
    row_hashes = []
    sum_amount = 0
    row_detail = []
    for r in rows:
        rh = row_hash(r)
        row_hashes.append(rh)
        sum_amount += int(r[8])
        row_detail.append([r[0], r[1], rh])
    return {"date": date, "cnt": len(rows), "sum_amount_cents": sum_amount,
            "rowhash_all": agg_rowhash_all(row_hashes), "rows": row_detail}


def aggregates_from_pkg(pkg_dir, date):
    """对端侧（M1）：包内 kline.ndjson.zst 解压逐行计算 + manifest 交叉核对。"""
    if zstd is None:
        print("环境不足：--source pkg 需 Python ≥3.14（stdlib compression.zstd），"
              "请用 python3.14 调用（run_core 可用 PYTHON_BIN 指定）")
        sys.exit(2)
    kpath = os.path.join(pkg_dir, "kline.ndjson.zst")
    if not os.path.isfile(kpath):
        print(f"FAIL 包缺 kline.ndjson.zst: {pkg_dir}")
        sys.exit(1)
    with open(kpath, "rb") as f:
        payload = zstd.decompress(f.read())
    rows = []
    for line in payload.decode("utf-8").splitlines():
        line = line.strip()
        if line:
            r = json.loads(line)
            rows.append((r["market"], r["code"], r["date"], r["open"], r["high"],
                         r["low"], r["close"], r["volume"], r["amount_cents"]))
    rows.sort(key=lambda x: (x[0], x[1]))
    agg = build_aggregates(rows, date)
    # manifest 交叉核对（云端 pack 时算的 cnt/sum，不一致说明包被篡改/损坏）
    mpath = os.path.join(pkg_dir, "manifest.json")
    if os.path.isfile(mpath):
        with open(mpath, encoding="utf-8") as f:
            mf = json.load(f)
        k = mf.get("kline") or {}
        if agg["cnt"] != k.get("rows") or agg["sum_amount_cents"] != k.get("sum_amount_cents"):
            print(f"FAIL 包内行/额与 manifest 不符（cnt {agg['cnt']} vs {k.get('rows')}，"
                  f"sum {agg['sum_amount_cents']} vs {k.get('sum_amount_cents')}）"
                  f"→ 包损坏/篡改，拒绝对账")
            sys.exit(1)
    return agg


def write_ticket(root, date, metric, cloud_value, local_value, delta, sample):
    """§7.4 工单：tickets/REC-<date>-<seq>.md，不自动修（R9）。"""
    tdir = os.path.join(root, "tickets")
    os.makedirs(tdir, exist_ok=True)
    seq = 1
    while os.path.isfile(os.path.join(tdir, f"REC-{date}-{seq:03d}.md")):
        seq += 1
    path = os.path.join(tdir, f"REC-{date}-{seq:03d}.md")
    ticket = {
        "ticket": f"REC-{date}-{seq:03d}", "type": "daily", "mode": "daily",
        "metric": metric, "sample_rule_ver": "full-rowhash-1",
        "cloud_value": cloud_value, "local_value": local_value, "delta": delta,
        "sample": sample,
        "action": "人工核查（禁止自动改）",
        "owner": "豆包(云端) / 本地执行者", "created_at": now_rfc3339(),
    }
    with open(path, "w", encoding="utf-8") as f:
        f.write("# C8 日对账工单\n```yaml\n")
        for k, v in ticket.items():
            f.write(f"{k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v}\n")
        f.write("```\n")
    return path


def mode_export(args, root, db_path):
    """导出对账 JSON（stdout 或 --out）。--source db|pkg。"""
    date = args.date
    if args.source == "pkg":
        pkg_dir = os.environ.get("PKG_DIR", os.path.join(root, "inbox", date))
        if not os.path.isdir(pkg_dir):
            print(f"FAIL 包目录不存在: {pkg_dir}（可用 PKG_DIR 指定）")
            return 1
        agg = aggregates_from_pkg(pkg_dir, date)
    else:
        agg = aggregates_from_db(db_path, date)
    payload = json.dumps(agg, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(payload + "\n")
        print(f"OK export source={args.source} date={date} cnt={agg['cnt']} "
              f"sum_amount_cents={agg['sum_amount_cents']} "
              f"rowhash_all={agg['rowhash_all'][:12]}… out={args.out}")
    else:
        print(payload)
    return 0


def first_diff(local_rows, remote_rows):
    """行级首个差异：返回 (market, code, local_hash, remote_hash, 差异类型)。"""
    remote_map = {tuple(r[:2]): r[2] for r in (remote_rows or [])}
    for m, c, lh in local_rows:
        rh = remote_map.get((m, c))
        if rh is None:
            return {"market": m, "code": c, "local_hash": lh, "remote_hash": None,
                    "diff": "对端缺行"}
        if rh != lh:
            return {"market": m, "code": c, "local_hash": lh, "remote_hash": rh,
                    "diff": "行哈希不等"}
    local_keys = {tuple(r[:2]) for r in local_rows}
    for m, c, rh in (remote_rows or []):
        if (m, c) not in local_keys:
            return {"market": m, "code": c, "local_hash": None, "remote_hash": rh,
                    "diff": "本地缺行"}
    return None


def mode_daily(args, root, db_path):
    """本地三项 vs 对端文件逐项比对；任一不等 exit 1 + 工单（不自动修）。"""
    date = args.date
    if not args.remote_json or not os.path.isfile(args.remote_json):
        print(f"FAIL --remote-json 未提供或文件不存在: {args.remote_json}")
        return 1
    with open(args.remote_json, encoding="utf-8") as f:
        remote = json.load(f)
    local = aggregates_from_db(db_path, date)

    print(f"▸ C8 日对账 date={date}")
    all_ok = True
    for key in AGG_KEYS:
        lv, rv = local[key], remote.get(key)
        ok = lv == rv
        all_ok = all_ok and ok
        print(f"  {'=' if ok else '!'} {key}: local={str(lv)[:40]} "
              f"remote={str(rv)[:40]}{' 相等' if ok else ' 不等'}")
        if not ok:
            sample = first_diff(local["rows"], remote.get("rows"))
            delta = (local["cnt"] - remote.get("cnt", 0)) if key == "cnt" else None
            tpath = write_ticket(root, date, key, rv, lv, delta, sample)
            print(f"  差异工单: {tpath}")
            if sample:
                print(f"  首个差异: {sample['market']}{sample['code']} "
                      f"({sample['diff']}; local={str(sample['local_hash'])[:12]}… "
                      f"remote={str(sample['remote_hash'])[:12]}…)")
    if not all_ok:
        print("FAIL 差额≠0 → 出工单，不自动修（§7.1/R9）")
        return 1
    print(f"OK 日对账差额=0（cnt/sum_amount_cents/rowhash_all 三项逐项相等）")
    return 0


def mode_noop(args, root, db_path):
    """非交易日防误报（§6 末条）：确认无包无变更即 OK。"""
    date = args.date
    pkg_dir = os.environ.get("PKG_DIR", os.path.join(root, "inbox", date))
    has_pkg = os.path.isfile(os.path.join(pkg_dir, "manifest.json"))
    local = aggregates_from_db(db_path, date)
    problems = []
    if has_pkg:
        problems.append(f"非交易日却有包: {pkg_dir}/manifest.json 存在")
    if local["cnt"] != 0:
        problems.append(f"非交易日库内却有当日行: cnt={local['cnt']}")
    if problems:
        for p in problems:
            print("!" + p)
        print("FAIL noop 发现异常（非交易日应无包无变更）")
        return 1
    print(f"OK noop date={date}：无包、无当日行（非交易日防误报，§6 末条）")
    return 0


def main():
    p = argparse.ArgumentParser(description="C8 日对账（三项判据 + noop 防误报）")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    p.add_argument("--mode", required=True, choices=["export", "daily", "noop"],
                   help="export=导出对账 JSON；daily=与对端比对；noop=非交易日")
    p.add_argument("--source", choices=["db", "pkg"], default="db",
                   help="export 模式数据源：db=本地只读库（缺省）；pkg=包")
    p.add_argument("--remote-json", default=None,
                   help="daily 模式对端结果文件（云端/包导出，不写死主机）")
    p.add_argument("--out", default=None, help="export 输出文件（缺省 stdout）")
    args = p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    root = repo_root()
    db_path = os.environ.get("MARKET_DB", os.path.join(root, "data", "market.db"))
    need_db = args.mode in ("daily", "noop") or (
        args.mode == "export" and args.source == "db")
    if need_db and not os.path.isfile(db_path):
        print(f"环境不足：目标库不存在: {db_path}")
        return 2
    if args.mode == "export":
        return mode_export(args, root, db_path)
    if args.mode == "daily":
        return mode_daily(args, root, db_path)
    return mode_noop(args, root, db_path)


if __name__ == "__main__":
    sys.exit(main())
