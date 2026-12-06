#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""personal.db 分库 + 行情只读连接回归（M3-1，派单 14-派单-M3-1-豆包.md）。

覆盖（T09，设计 §2.3/§3.4/§7.5）：
  1 分库迁移：空目录 migrate --scope market / --scope personal 建出两个独立库；
    market 含行情表、personal 含四表（watchlist/trade_record/backtest_result/note）；
    重复执行幂等（已记录 seq 跳过）
  2 物理分离：market 库无 personal 表、personal 库无行情表（绝不 ATTACH 混写）
  3 T09 负例：只读连接（query_only=ON）写 market → sqlite3 拒绝（SQLITE_READONLY/
    readonly database），子进程退出码非 0，且库逐字节/逐行无变更
  4 只读读不受影响：query_only 连接聚合查询（COUNT/AVG/视图）正常返回
  5 个人库可读写：open_personal 建连写读正常（本地权威），且写 personal 不碰 market

不硬编码主机路径；临时目录走 tempfile。退出码：0 全过；1 任一失败。
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

_fails = []

if sys.version_info < (3, 14):
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：personal-test 需 Python ≥3.14，PATH 中无 python3.14")
    sys.exit(2)

WT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # worktree 根
PY = sys.executable


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def run(script, args, env):
    p = subprocess.run([PY, os.path.join(WT, "scripts", script)] + args,
                       capture_output=True, text=True, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def tables(db):
    conn = sqlite3.connect(db)
    try:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'").fetchall()}
    finally:
        conn.close()


def sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    root = tempfile.mkdtemp(prefix="m31-")
    env = {"REPO_ROOT": root, "PATH": os.environ.get("PATH", "")}
    mkt = os.path.join(root, "data", "market.db")
    per = os.path.join(root, "data", "personal.db")
    os.makedirs(os.path.join(root, "data"), exist_ok=True)

    print("== 1 分库迁移（空目录建两个独立库，幂等）==")
    rc, out = run("migrate.py", ["--db", mkt], env)
    check(rc == 0, f"migrate --scope market（默认）rc=0: {out.strip()[-80:]}")
    check(tables(mkt) >= {"daily_kline", "meta_symbol", "factor", "adj_price",
                          "restatement", "trade_calendar"},
          f"market 库含行情表: {sorted(tables(mkt))}")
    rc, out = run("migrate.py", ["--db", per, "--scope", "personal"], env)
    check(rc == 0 and "0003_personal.sql" in out,
          f"migrate --scope personal rc=0 且只跑 0003: {out.strip()[-80:]}")
    ptab = tables(per)
    check({"watchlist", "trade_record", "backtest_result", "note"} <= ptab,
          f"personal 库含四表: {sorted(ptab)}")
    h_mkt, h_per = sha256_file(mkt), sha256_file(per)
    rc1, _ = run("migrate.py", ["--db", mkt], env)
    rc2, _ = run("migrate.py", ["--db", per, "--scope", "personal"], env)
    check(rc1 == 0 and rc2 == 0, "重复执行 rc=0")
    check("本轮应用 0 个迁移" in run("migrate.py", ["--db", mkt], env)[1],
          "market 重复执行 → 0 个待应用（幂等）")
    check("本轮应用 0 个迁移" in run("migrate.py", ["--db", per, "--scope", "personal"],
                                     env)[1], "personal 重复执行 → 0 个待应用（幂等）")
    check(sha256_file(mkt) == h_mkt and sha256_file(per) == h_per,
          "幂等重跑两库文件逐字节不变")

    print("== 2 物理分离（不 ATTACH 混写）==")
    check(not ({"watchlist", "trade_record", "backtest_result", "note"} & tables(mkt)),
          "market 库无 personal 表")
    check(not ({"daily_kline", "factor", "adj_price"} & tables(per)),
          "personal 库无行情表")
    check(mkt != per and os.path.isfile(mkt) and os.path.isfile(per),
          "两库为独立文件")

    print("== 3 T09 负例（只读连接写 market 被拒）==")
    # 给 market 库造两行数据，写前后快照对比
    conn = sqlite3.connect(mkt)
    conn.executemany(
        "INSERT OR REPLACE INTO trade_calendar(date, is_trading_day, exchange) "
        "VALUES (?, ?, ?)",
        [("2026-12-03", 1, "sh"), ("2026-12-04", 1, "sh")])
    conn.execute(
        "INSERT OR REPLACE INTO daily_kline(market, code, date, open, high, low, "
        "close, volume, amount_cents, src, provider, as_of, ingested_at) "
        "VALUES ('sh', '600000', '2026-12-04', 10, 10.5, 9.8, 10.2, 100, 10000, "
        "'tx', 'tx', NULL, '2026-12-05T18:00:00+08:00')")
    conn.execute(
        "INSERT OR REPLACE INTO daily_kline(market, code, date, open, high, low, "
        "close, volume, amount_cents, src, provider, as_of, ingested_at) "
        "VALUES ('sh', '600001', '2026-12-04', 20, 20.5, 19.8, 20.2, 200, 20000, "
        "'tx', 'tx', NULL, '2026-12-05T18:00:00+08:00')")
    conn.commit()
    conn.close()
    before_sha = sha256_file(mkt)
    before_rows = None
    conn = sqlite3.connect(mkt)
    before_rows = conn.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
    conn.close()

    # T09：个人侧逻辑跨库写行情 → 子进程非 0、库无变更
    code = ("import sys; sys.path.insert(0, %r); import db, sqlite3\n"
            "conn = db.open_market_readonly()\n"
            "try:\n"
            "    conn.execute(\"INSERT INTO daily_kline(market, code, date, close) "
            "VALUES ('sh', '600999', '2026-12-04', 99.9)\")\n"
            "    conn.commit()\n"
            "    print('BUG 写居然成功了')\n"
            "    sys.exit(0)\n"
            "except sqlite3.OperationalError as e:\n"
            "    print('rejected:', e)\n"
            "    sys.exit(3)\n"
            ) % os.path.join(WT, "scripts")
    p = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                       env={"REPO_ROOT": root, "MARKET_DB": mkt,
                            "PATH": os.environ.get("PATH", "")})
    check(p.returncode == 3 and "rejected:" in (p.stdout or ""),
          f"只读连接写 market 被拒（SQLITE_READONLY/query_only），exit 非 0: "
          f"{(p.stdout or '').strip()[:100]}")
    after_sha = sha256_file(mkt)
    conn = sqlite3.connect(mkt)
    after_rows = conn.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
    bad = conn.execute(
        "SELECT COUNT(*) FROM daily_kline WHERE code='600999'").fetchone()[0]
    conn.close()
    check(after_sha == before_sha and after_rows == before_rows and bad == 0,
          "写被拒后 market 库逐字节无变更、行数不变、无 600999 残留")
    # UPDATE/DELETE 同样被拒
    code2 = ("import sys; sys.path.insert(0, %r); import db, sqlite3\n"
             "conn = db.open_market_readonly()\n"
             "for sql in (\"UPDATE daily_kline SET close=0 WHERE code='600000'\", "
             "\"DELETE FROM daily_kline WHERE code='600000'\", "
             "\"DROP TABLE daily_kline\"):\n"
             "    try:\n"
             "        conn.execute(sql)\n"
             "        print('BUG', sql); sys.exit(0)\n"
             "    except sqlite3.OperationalError:\n"
             "        pass\n"
             "print('all rejected')\n"
             ) % os.path.join(WT, "scripts")
    p = subprocess.run([PY, "-c", code2], capture_output=True, text=True,
                       env={"REPO_ROOT": root, "MARKET_DB": mkt,
                            "PATH": os.environ.get("PATH", "")})
    check(p.returncode == 0 and "all rejected" in (p.stdout or ""),
          "UPDATE/DELETE/DROP 同样全被拒")
    check(sha256_file(mkt) == before_sha, "连试三种写后库仍逐字节无变更")

    print("== 4 只读读不受影响（聚合/视图）==")
    conn = sqlite3.connect(mkt)
    n_tables = len(tables(mkt))
    conn.close()
    code3 = ("import sys; sys.path.insert(0, %r); import db\n"
             "conn = db.open_market_readonly()\n"
             "n, avgc = conn.execute(\"SELECT COUNT(*), AVG(close) FROM "
             "daily_kline\").fetchone()\n"
             "v = conn.execute(\"SELECT COUNT(*) FROM v_daily_kline\").fetchone()[0]\n"
             "c = conn.execute(\"SELECT COUNT(*) FROM trade_calendar\").fetchone()[0]\n"
             "print(n, v, c)\n"
             ) % os.path.join(WT, "scripts")
    p = subprocess.run([PY, "-c", code3], capture_output=True, text=True,
                       env={"REPO_ROOT": root, "MARKET_DB": mkt,
                            "PATH": os.environ.get("PATH", "")})
    check(p.returncode == 0 and p.stdout.strip() == "2 2 2",
          f"query_only 下 COUNT/AVG/视图读正常: {p.stdout.strip()!r}")

    print("== 5 个人库可读写（本地权威），写 personal 不碰 market ==")
    conn = sqlite3.connect(mkt)
    mkt_sha = sha256_file(mkt)
    conn.close()
    code4 = ("import sys; sys.path.insert(0, %r); import db\n"
             "per = db.open_personal()\n"
             "per.execute(\"INSERT OR REPLACE INTO watchlist(id, market, code, "
             "added_at, note) VALUES (1, 'sh', '600000', '2026-12-07', 'T09用')\")\n"
             "per.execute(\"INSERT OR REPLACE INTO trade_record(id, market, code, "
             "side, price, qty, trade_date, account, note) VALUES "
             "(1, 'sh', '600000', 'buy', 10.2, 100, '2026-12-04', 'A', NULL)\")\n"
             "per.commit()\n"
             "n = per.execute(\"SELECT COUNT(*) FROM watchlist\").fetchone()[0]\n"
             "mkt = db.open_market_readonly()\n"
             "m = mkt.execute(\"SELECT COUNT(*) FROM daily_kline\").fetchone()[0]\n"
             "print(n, m)\n"
             ) % os.path.join(WT, "scripts")
    env4 = {"REPO_ROOT": root, "PERSONAL_DB": per, "MARKET_DB": mkt,
            "PATH": os.environ.get("PATH", "")}
    p = subprocess.run([PY, "-c", code4], capture_output=True, text=True, env=env4)
    check(p.returncode == 0 and p.stdout.strip() == "1 2",
          f"open_personal 可读写 + 只读行情可用: {p.stdout.strip()!r}")
    check(sha256_file(mkt) == mkt_sha, "写 personal 期间 market 库未被动过")
    conn = sqlite3.connect(per)
    w = conn.execute("SELECT market, code FROM watchlist").fetchall()
    t = conn.execute("SELECT side, account FROM trade_record").fetchall()
    conn.close()
    check(w == [("sh", "600000")] and t == [("buy", "A")],
          f"personal 数据落库正确: {w} {t}")

    print(f"\n{'ALL PASS' if not _fails else 'FAIL: ' + '; '.join(_fails)} "
          f"({len(_fails)} 失败)")
    return 0 if not _fails else 1


if __name__ == "__main__":
    sys.exit(main())
