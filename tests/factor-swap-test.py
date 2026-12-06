#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""apply.py 因子整段替换回归（M2-1，openclaw 派单验收判据 T07/T08 + 一致率 + 抽检）。

覆盖（设计 §5.1–§5.5）：
  1 首次替换：factor_version 缺失 → 整段替换（factor 全量 + last_exdate + adj_price 重算）
  2 幂等：同版本包重放 → 跳过替换（§5.1 判定一致），kline 幂等
  3 版本变化触发替换：exdate 前滚 → factor 整段换新、adj_price 按新因子重算
  4 T07 原子性：替换中途注入异常（包内重复 exdate → INSERT PK 冲突）→ ROLLBACK
    后 factor/factor_version/adj_price 与替换前**逐行相同**（不是行数相同）
  5 §5.4 熔断：连续失败 3 次 → 第 4 次停自动应用；成功后计数清零
  6 T08 只读侧禁写：mode=ro + query_only 连接 UPDATE factor_version 被拒
  7 因子集合一致率 100%：本地 factor_version 与包 versions 集合完全一致
  8 抽 100 只复权价一致（M1-2 同源口径：同式重算精确比对，容差 1e-9 兜底）
  9 stream 模式：FACTOR_RECALC_MODE=stream 与 memory 结果逐值相同（§5.5）
 10 事务顺序：替换在 kline 主事务之前（factor 成功 + kline 失败 → 重放安全）
 11 reconcile 差 0 不破坏（因子替换不影响 v_daily_kline 三项判据）

不硬编码主机路径；临时目录走 tempfile。退出码：0 全过；1 任一失败。
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

RC_OK, RC_FAIL = 0, 1
_fails = []

# zstd 硬前提：与 verify-test 同机制（openclaw 06:58 裁定，禁静默 SKIP）
if sys.version_info < (3, 14):
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：factor-swap-test 需 Python ≥3.14（stdlib compression.zstd），"
          "PATH 中无 python3.14（run_core 可用 PYTHON_BIN 指定）")
    sys.exit(2)


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PY = sys.executable  # 已保证 ≥3.14
DATE = "2026-12-04"
PREV = "2026-12-03"

POOL = [("sh", f"{600100 + i:06d}") for i in range(100)]  # 100 只抽检品种


def base_env(tmp, extra=None):
    env = {"REPO_ROOT": tmp, "MARKET_DB": os.path.join(tmp, "data", "market.db"),
           "CLOUD_OWNER_APPID": "test-app-1044603",
           "PATH": os.environ.get("PATH", "")}
    if extra:
        env.update(extra)
    return env


def run_script(tmp, script, extra=None):
    p = subprocess.run([PY, os.path.join(repo_root(), "scripts", script),
                        "--date", DATE], capture_output=True, text=True,
                       env=base_env(tmp, extra))
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def kline_row(market, code, close=10.1, date=DATE, open_=10.0, low=9.8,
              high=None, volume=1000, amount_cents=100000):
    return {"market": market, "code": code, "date": date, "open": open_,
            "high": high if high is not None else max(open_, close),
            "low": low, "close": close, "volume": volume,
            "amount_cents": amount_cents, "src": "tx", "provider": "tx"}


def factor_row(market, code, exdate, hfq, qfq):
    return {"market": market, "code": code, "exdate": exdate,
            "hfq": hfq, "qfq": qfq, "version": exdate}


def setup_case(pkg_kline_rows, factor_rows, history_rows=None):
    """tmp 仓库 + fixtures + 历史kline直接注入库 + staged(当日kline+factor) → pack → 拷 inbox。
    真实包口径：kline.ndjson 只含当日行；历史行情（前日等）直接在库侧 seed。"""
    tmp = tempfile.mkdtemp(prefix="fswap-test-")
    os.makedirs(os.path.join(tmp, "data"))
    subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"),
                    "--db", os.path.join(tmp, "data", "market.db")],
                   capture_output=True, text=True, env=base_env(tmp), check=True)
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    try:
        cur = conn.cursor()
        cur.executemany("INSERT OR REPLACE INTO trade_calendar "
                        "(date, is_trading_day, exchange) VALUES (?, ?, ?)",
                        [("2026-11-25", 1, "sh"), (PREV, 1, "sh"), (DATE, 1, "sh")])
        cur.executemany("INSERT OR REPLACE INTO meta_symbol "
                        "(market, code, name, board, is_st, list_date) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(m, c, f"F-{c}", "main", 0, "2020-01-01") for m, c in POOL])
        cur.executemany(
            "INSERT OR REPLACE INTO daily_kline "
            "(market, code, date, open, high, low, close, volume, amount_cents, "
            " src, provider, as_of, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            [(m, c, PREV, 10.0, 10.1, 9.9, 10.0, 500, 50000, "tx", "tx", None,
              "2026-12-03T18:00:00+08:00") for m, c in POOL]
            + [(m, c, r["date"], r["open"], r["high"], r["low"], r["close"],
                r["volume"], r["amount_cents"], "tx", "tx", None,
                "2026-12-03T18:00:00+08:00")
               for r in (history_rows or []) for m, c in [(r["market"], r["code"])]])
        conn.commit()
    finally:
        conn.close()
    staged = os.path.join(tmp, "staged", DATE)
    os.makedirs(staged)
    with open(os.path.join(staged, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in pkg_kline_rows:
            f.write(json.dumps(r) + "\n")
    with open(os.path.join(staged, "factor.ndjson"), "w", encoding="utf-8") as f:
        for r in factor_rows:
            f.write(json.dumps(r) + "\n")
    rc, out = run_script(tmp, "pack.py")
    assert rc == 0, f"pack 失败: {out}"
    os.makedirs(os.path.join(tmp, "inbox"), exist_ok=True)
    shutil.rmtree(os.path.join(tmp, "inbox", DATE), ignore_errors=True)
    shutil.copytree(os.path.join(tmp, "outbox", "pkg", DATE),
                    os.path.join(tmp, "inbox", DATE))
    return tmp


def repack(tmp, kline_rows, factor_rows):
    """同 tmp 重打新包（版本变化场景）：覆写 staged → pack → 拷 inbox。"""
    staged = os.path.join(tmp, "staged", DATE)
    with open(os.path.join(staged, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in kline_rows:
            f.write(json.dumps(r) + "\n")
    with open(os.path.join(staged, "factor.ndjson"), "w", encoding="utf-8") as f:
        for r in factor_rows:
            f.write(json.dumps(r) + "\n")
    rc, out = run_script(tmp, "pack.py")
    assert rc == 0, f"repack 失败: {out}"
    shutil.rmtree(os.path.join(tmp, "inbox", DATE), ignore_errors=True)
    shutil.copytree(os.path.join(tmp, "outbox", "pkg", DATE),
                    os.path.join(tmp, "inbox", DATE))


def db_dump(tmp, table):
    """全表逐行 dump（ORDER BY 主键），供 T07 逐行比对。"""
    conn = sqlite3.connect("file:" + os.path.join(tmp, "data", "market.db")
                           + "?mode=ro", uri=True)
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        return cols, sorted(rows, key=lambda r: tuple(str(x) for x in r))
    finally:
        conn.close()


def db_query(tmp, sql, params=()):
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def adj_expected(klines, factors):
    """独立基准重算（与实现同公式，供抽检比对）：有效因子=exdate<=date 最近一条。"""
    out = {}
    for date, close in klines:
        hfq = qfq = 1.0
        for ex, h, q in sorted(factors):
            if ex <= date:
                hfq, qfq = h, q
            else:
                break
        out[date] = (close * hfq, close * qfq)
    return out


def main():
    # 品种数据：100 只 × 每只 3 天 kline；真实包口径——历史两日直接 seed 进库，
    # 包内 kline 只含当日（DATE）行
    history = []
    pkg_rows = []
    for m, c in POOL:
        history.append(kline_row(m, c, 10.1, date="2026-11-25"))
        history.append(kline_row(m, c, 10.5, date=PREV))
        pkg_rows.append(kline_row(m, c, 10.8, date=DATE))
    klines = pkg_rows  # repack 用（包内=当日行）
    factors_v1 = [factor_row(m, c, "2026-06-01", 1.5, 0.9)
                  for m, c in POOL]
    factors_v2 = [factor_row(m, c, "2026-06-01", 1.5, 0.9)
                  for m, c in POOL] + \
                 [factor_row(m, c, "2026-11-20", 1.8, 0.85) for m, c in POOL]

    print("== 1 首次替换（缺失 → 整段替换）==")
    tmp = setup_case(pkg_rows, factors_v1, history)
    rc, out = run_script(tmp, "apply.py")
    check(rc == 0 and "因子整段替换 100/100" in out,
          "首次 apply → 100 code 全替换（%s）"
          % (out.strip().splitlines()[-1] if out.strip() else ""))
    fv = db_query(tmp, "SELECT COUNT(*), MIN(last_exdate), MAX(last_exdate) "
                       "FROM factor_version")[0]
    check(fv == (100, "2026-06-01", "2026-06-01"),
          "factor_version 100 行、last_exdate=2026-06-01（包版本）")
    fc = db_query(tmp, "SELECT COUNT(*) FROM factor")[0][0]
    check(fc == 100, "factor 100 行（整段=每 code 1 因子行）")
    sa = db_query(tmp, "SELECT COUNT(*) FROM sync_applied")[0][0]
    check(sa == 1, "sync_applied 1 行（主事务已过）")

    print("== 2 同版本重放幂等（§5.1 一致即跳过）==")
    rc, out = run_script(tmp, "apply.py")
    check(rc == 0 and "幂等跳过" in out, "同包重放 → sync_applied 幂等跳过")
    repack(tmp, klines, factors_v1)  # 新 manifest、同 factor 版本
    rc, out = run_script(tmp, "apply.py")
    check(rc == 0 and "替换 0/100" not in out and "因子整段替换" not in out,
          "同版本因子 → 判定跳过（不重复替换，kline 幂等应用）")

    print("== 3 版本前滚触发替换 ==")
    repack(tmp, klines, factors_v2)  # +1 除权日 2026-11-20，因子值变化
    rc, out = run_script(tmp, "apply.py")
    check(rc == 0 and "因子整段替换 100/100" in out, "版本前滚 → 100 code 重替换")
    fv2 = db_query(tmp, "SELECT last_exdate FROM factor_version "
                        "WHERE market='sh' AND code='600100'")[0][0]
    check(fv2 == "2026-11-20", "factor_version.last_exdate 前滚到 2026-11-20")
    fc2 = db_query(tmp, "SELECT COUNT(*) FROM factor")[0][0]
    check(fc2 == 200, "factor 200 行（每 code 两段除权历史，整段换新非追加）")

    print("== 7 因子集合一致率 100% ==")
    local = {f"{m}{c}": v for m, c, v in
             db_query(tmp, "SELECT market, code, last_exdate FROM factor_version")}
    pkg_versions = {f"{r['market']}{r['code']}": r["version"] for r in factors_v2}
    check(local == pkg_versions and len(local) == 100,
          "本地 factor_version 与包 versions 集合完全一致（100/100）")

    print("== 8 抽 100 只复权价一致（独立基准重算，M1-2 同源口径）==")
    n_bad = 0
    for m, c in POOL:
        rows = db_query(tmp, "SELECT date, close FROM daily_kline "
                             "WHERE market=? AND code=? ORDER BY date", (m, c))
        got = db_query(tmp, "SELECT date, close_hfq, close_qfq FROM adj_price "
                            "WHERE market=? AND code=? ORDER BY date", (m, c))
        factors = [(ex, h, q) for mk, cd, ex, h, q in
                   db_query(tmp, "SELECT market, code, exdate, hfq, qfq FROM factor "
                                 "WHERE market=? AND code=?", (m, c))]
        exp = adj_expected(rows, factors)
        if len(got) != len(rows):
            n_bad += 1
            continue
        for date, hfq_v, qfq_v in got:
            eh, eq = exp.get(date, (None, None))
            if (abs(hfq_v - eh) > 1e-9 or abs(qfq_v - eq) > 1e-9):
                n_bad += 1
                break
    check(n_bad == 0, "100 只复权价 vs 独立基准全一致（含除权前后两段因子）")

    print("== 9 stream 模式与 memory 逐值相同（§5.5）==")
    tmp_s = setup_case(pkg_rows, factors_v2, history)
    rc, out = run_script(tmp_s, "apply.py", extra={"FACTOR_RECALC_MODE": "stream"})
    check(rc == 0 and "因子整段替换 100/100" in out, "stream 模式 apply 成功")
    a = db_dump(tmp, "adj_price")
    b = db_dump(tmp_s, "adj_price")
    check(a == b, "stream 与 memory 的 adj_price 逐值相同")

    print("== 4 T07 原子性（中途异常 → 逐行回滚）==")
    tmp_t = setup_case(pkg_rows, factors_v1, history)
    rc, out = run_script(tmp_t, "apply.py")
    assert rc == 0
    # 快照替换前三表逐行内容
    before = {t: db_dump(tmp_t, t) for t in ("factor", "factor_version", "adj_price")}
    # 版本前滚 + 同 code 重复 exdate → INSERT PK 冲突（事务中途异常注入）
    bad_factors = [factor_row(m, c, "2026-11-20", 1.8, 0.85) for m, c in POOL]
    bad_factors.append(factor_row("sh", "600100", "2026-11-20", 9.9, 9.9))  # 重复 PK
    repack(tmp_t, klines, bad_factors)
    rc, out = run_script(tmp_t, "apply.py")
    check(rc == 1 and "ROLLBACK" in out and "因子替换异常" in out,
          "替换中途 PK 冲突 → exit 1 + ROLLBACK")
    after = {t: db_dump(tmp_t, t) for t in ("factor", "factor_version", "adj_price")}
    check(before == after,
          "T07 回滚后 factor/factor_version/adj_price 与替换前逐行相同（非行数）")
    check(db_query(tmp_t, "SELECT COUNT(*) FROM sync_applied")[0][0] == 2,
          "主事务已过（新包 sync_applied=2）而因子三表逐行未动（独立事务）")
    # 熔断计数已 +1
    state = json.load(open(os.path.join(tmp_t, "run", "factor_swap_state.json")))
    check(state.get("fail_streak") == 1, "连续失败计数 1/3（§5.4 持久化）")

    print("== 5 §5.4 熔断（3 次 → 停自动）+ 成功清零 ==")
    # 再失败两次 → streak=3 → 第 4 次同版本包直接停
    for _ in range(2):
        repack(tmp_t, klines, bad_factors)
        rc, out = run_script(tmp_t, "apply.py")
        check(rc == 1 and "ROLLBACK" in out, "再失败（计数累积）")
    state = json.load(open(os.path.join(tmp_t, "run", "factor_swap_state.json")))
    check(state.get("fail_streak") == 3, "连续失败计数 3/3")
    rc, out = run_script(tmp_t, "apply.py")
    check(rc == 1 and "停" in out and "人工" in out,
          "第 4 次（≥3）→ 停自动应用转人工告警")
    # §5.4：停自动后恢复须人工介入——核查后清计数文件（人工动作），好包再放行
    os.remove(os.path.join(tmp_t, "run", "factor_swap_state.json"))
    repack(tmp_t, klines, factors_v2)
    rc, out = run_script(tmp_t, "apply.py")
    check(rc == 0 and "因子整段替换 100/100" in out, "人工清零后好包（版本前滚）→ 替换成功")
    state = json.load(open(os.path.join(tmp_t, "run", "factor_swap_state.json")))
    check(state.get("fail_streak") == 0, "成功后计数归零")

    print("== 5b 幂等分支补同步（主事务已过+因子未同步 → 重放补替换）==")
    # 模拟历史状态：上次因子事务失败（sync_applied 已写而 factor_version 停在旧版）
    conn_w = sqlite3.connect(os.path.join(tmp_t, "data", "market.db"))
    conn_w.execute("UPDATE factor_version SET last_exdate='2026-06-01'")
    conn_w.commit()
    conn_w.close()
    rc, out = run_script(tmp_t, "apply.py")  # 同包（sha 已在 sync_applied）
    check(rc == 0 and "因子整段替换 100/100" in out and "幂等跳过" in out,
          "幂等分支发现因子未同步 → 先补替换再跳过（不被 sync_applied 吞掉）")
    fv3 = db_query(tmp_t, "SELECT last_exdate FROM factor_version "
                          "WHERE market='sh' AND code='600100'")[0][0]
    check(fv3 == "2026-11-20", "补同步后 factor_version 恢复包版本")

    print("== 6 T08 只读侧禁写 ==")
    ro = sqlite3.connect("file:" + os.path.join(tmp_t, "data", "market.db")
                          + "?mode=ro", uri=True)
    ro.execute("PRAGMA query_only=ON")
    try:
        ro.execute("UPDATE factor_version SET last_exdate='9999-01-01' "
                   "WHERE market='sh' AND code='600100'")
        rejected = False
    except sqlite3.OperationalError:
        rejected = True
    finally:
        ro.close()
    check(rejected, "T08 只读连接（mode=ro+query_only）UPDATE factor_version 被拒")

    print("== 10 事务顺序（主事务在前：kline 失败因子未动，重放全新走）==")
    # 因子合法 + restatement 违反 CHECK（沿用 verify-test §11 注入方式）
    bad_rstat = [{"market": "sh", "code": "600000", "date": PREV, "field": "bogus",
                  "old_value": 9.9, "new_value": 9.5, "reason": "t07-case",
                  "approved_by": "t07-case"}]
    tmp_o = setup_case(pkg_rows, factors_v1, history)
    staged = os.path.join(tmp_o, "staged", DATE, "restatement.ndjson")
    with open(staged, "w", encoding="utf-8") as f:
        f.write(json.dumps(bad_rstat[0]) + "\n")
    repack(tmp_o, pkg_rows, factors_v1)  # 带坏 restatement 重新出包
    rc, out = run_script(tmp_o, "apply.py")
    check(rc == 1 and "ROLLBACK" in out, "kline 主事务失败（restatement 违约束）")
    fv0 = db_query(tmp_o, "SELECT COUNT(*) FROM factor_version")[0][0]
    check(fv0 == 0, "主事务在前失败 → 因子事务未执行（factor_version=0，重放全新走）")
    sa0 = db_query(tmp_o, "SELECT COUNT(*) FROM sync_applied")[0][0]
    check(sa0 == 0, "主事务失败 → sync_applied 未写")
    # 重放（移除坏 restatement）→ kline 应用 + 因子首次同步
    os.remove(staged)
    repack(tmp_o, pkg_rows, factors_v1)
    rc, out = run_script(tmp_o, "apply.py")
    check(rc == 0 and "因子整段替换 100/100" in out,
          "重放 → kline 正常应用 + 因子首次整段替换（顺序安全）")
    shutil.rmtree(tmp_o, ignore_errors=True)

    print("== 11 reconcile 差 0（对账不破坏）==")
    p = subprocess.run([PY, os.path.join(repo_root(), "scripts", "reconcile.py"),
                        "--date", DATE, "--mode", "export", "--source", "pkg",
                        "--out", os.path.join(tmp, "r", "c8r.json")],
                       capture_output=True, text=True, env=base_env(tmp))
    check(p.returncode == 0, "因子替换后 export pkg 正常（manifest 交叉核对过）")
    p2 = subprocess.run([PY, os.path.join(repo_root(), "scripts", "reconcile.py"),
                         "--date", DATE, "--mode", "daily",
                         "--remote-json", os.path.join(tmp, "r", "c8r.json")],
                        capture_output=True, text=True, env=base_env(tmp))
    check(p2.returncode == 0 and "差额=0" in (p2.stdout + p2.stderr),
          "reconcile daily 仍差 0（因子替换不破坏对账判据）")

    for t in (tmp, tmp_s, tmp_t):
        shutil.rmtree(t, ignore_errors=True)

    if _fails:
        print("结果：FAIL %d 项" % len(_fails))
        for f in _fails:
            print("  - " + f)
        return RC_FAIL
    print("结果：全过")
    return RC_OK


if __name__ == "__main__":
    sys.exit(main())
