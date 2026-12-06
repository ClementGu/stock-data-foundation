#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""恢复演练（M3-3，WBS 第 50 行，设计 §8）。

  python3 scripts/drill.py [--backup <file>] [--date <D>] [--out <dir>]
                          [--restore-to <file>] [--compare live|none]

做四件事并把结果落盘：
  1. 把指定快照复制到临时恢复目录（**不覆盖任何业务库**，演练只读快照）；
  2. 对恢复副本跑 `PRAGMA integrity_check`；
  3. 与源库逐表比对行数、并比对关键聚合（v_daily_kline 的 SUM(amount_cents)）；
  4. 写 `run/<D>/drill.json`：
     {drill_date, source_backup, integrity, row_count_delta, key_agg_delta,
      passed, operator_appid, note}

判定：integrity=ok 且 row_count_delta=0 且 key_agg_delta=0 → passed=true（exit 0）；
任一不满足 → passed=false（exit 1），不自动修、不覆盖源库。

**对比基准**：默认 `--compare live`，与**演练时刻**的业务库逐表比行数与关键聚合——
这正是「当天备份后立即演练」的场景（C9 之后接 M3-3）。若演练的是历史快照，
业务库早已前进，行数差属正常，请用 `--compare none`：此时只判定
`integrity_check`（快照自身可恢复性），delta 仅作信息记录、不参与 passed。

环境契约（§2.7）：REPO_ROOT / MARKET_DB / BACKUP_DIR / DRILL_DIR /
DRILL_OPERATOR_APPID（缺省取 CLOUD_OWNER_APPID），不写死路径。
"""
import argparse
import glob
import json
import os
import shutil
import sqlite3
import sys
import tempfile

TABLES = ("daily_kline", "factor", "factor_version", "adj_price",
          "restatement", "trade_calendar", "meta_symbol", "sync_applied")


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def market_db_path():
    return os.environ.get("MARKET_DB",
                          os.path.join(repo_root(), "data", "market.db"))


def backup_dir():
    return os.environ.get("BACKUP_DIR", os.path.join(repo_root(), "backup"))


def latest_market_backup():
    files = sorted(glob.glob(os.path.join(backup_dir(), "market-*.db")))
    return files[-1] if files else None


def read_only(path):
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def table_exists(conn, name):
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') "
                       "AND name = ?", (name,)).fetchone()
    return row is not None


def table_rows(conn):
    out = {}
    for t in TABLES:
        if not table_exists(conn, t):
            continue
        try:
            out[t] = conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        except sqlite3.Error:
            continue
    return out


def key_agg(conn):
    if not table_exists(conn, "v_daily_kline"):
        return 0
    row = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM v_daily_kline").fetchone()
    return int(row[0] or 0)


def integrity(conn):
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.Error as e:
        return "error:%s" % e
    vals = [str(r[0]) for r in rows]
    return "ok" if vals == ["ok"] else "|".join(vals)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backup", default="")
    ap.add_argument("--date", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--restore-to", default="")
    ap.add_argument("--compare", choices=("live", "none"), default="live")
    args = ap.parse_args()

    src_db = market_db_path()
    backup = args.backup or latest_market_backup()
    if not backup or not os.path.isfile(backup):
        print("环境不足：找不到可演练的快照（backup/market-*.db 或 --backup）")
        return 2
    if not os.path.isfile(src_db):
        print("环境不足：源库不存在: %s" % src_db)
        return 2

    date = args.date or os.path.basename(backup).replace("market-", "").replace(".db", "")
    if args.restore_to:
        restored = args.restore_to
        os.makedirs(os.path.dirname(os.path.abspath(restored)) or ".", exist_ok=True)
    else:
        restore_root = (args.out or os.environ.get("DRILL_DIR")
                        or tempfile.mkdtemp(prefix="drill-"))
        os.makedirs(restore_root, exist_ok=True)
        restored = os.path.join(restore_root, "restored-%s.db" % date)
    # 硬闸门：恢复目标绝不能是业务库本身（演练不得覆盖源库）
    if os.path.abspath(restored) == os.path.abspath(src_db):
        print("拒绝：恢复目标与源库相同（演练不得覆盖业务库，--restore-to 指向了 MARKET_DB）")
        return 2
    shutil.copyfile(backup, restored)
    print("▸ 恢复副本: %s → %s" % (os.path.basename(backup), restored))

    rc_conn, bus_conn = read_only(restored), read_only(src_db)
    try:
        itg = integrity(rc_conn)
        rows_rc, rows_bus = table_rows(rc_conn), table_rows(bus_conn)
        delta = 0
        diffs = []
        for t in sorted(set(rows_rc) | set(rows_bus)):
            d = int(rows_rc.get(t, 0)) - int(rows_bus.get(t, 0))
            if d:
                delta += abs(d)
                diffs.append({"table": t, "restored": rows_rc.get(t, 0),
                              "source": rows_bus.get(t, 0)})
        agg_rc, agg_bus = key_agg(rc_conn), key_agg(bus_conn)
        agg_delta = agg_rc - agg_bus
    finally:
        rc_conn.close()
        bus_conn.close()

    if args.compare == "none":
        # 历史快照：业务库已前进，delta 只作信息；判定只看快照可恢复性
        passed = (itg == "ok")
    else:
        passed = (itg == "ok" and delta == 0 and agg_delta == 0)
    result = {
        "drill_date": date,
        "source_backup": os.path.basename(backup),
        "compare": args.compare,
        "integrity": itg,
        "row_count_delta": delta,
        "key_agg_delta": agg_delta,
        "passed": passed,
        "operator_appid": os.environ.get("DRILL_OPERATOR_APPID")
                          or os.environ.get("CLOUD_OWNER_APPID", ""),
        "note": "" if passed else "行数/聚合不一致: %s" % json.dumps(diffs, ensure_ascii=False),
    }

    out_dir = os.path.join(repo_root(), "run", date)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "drill.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("▸ integrity=%s row_count_delta=%d key_agg_delta=%d passed=%s"
          % (itg, delta, agg_delta, passed))
    if diffs:
        print("  差异明细: %s" % json.dumps(diffs, ensure_ascii=False))
    print("▸ drill.json → %s" % os.path.join(out_dir, "drill.json"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
