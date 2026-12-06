#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""recompute.py adj_price 局部重算回归（M2-3，派单 13-派单-M2-3-豆包.md）。

覆盖（--since 语义 = 因子变更生效日，openclaw 2026-12-07 裁定 + T07 扩展）：
  1 校验负例：--since 非法格式/不在 trade_calendar（无行、非交易日）→ exit 2；
    无因子变更且未指定 --codes → exit 2；--codes 条目非法 → exit 2
  2 基础重算：--since D --codes → rc=0，recompute.json 字段
    （since/codes/hfq_rows/qfq_rows/qfq_full_recalc=true/duration_ms）
  3 hfq 语义（锚定最早）：date < D 行 close_hfq **逐值不变**；
    date >= D 行 close_hfq = close × D 起有效因子
  4 qfq 语义（锚定最新）：该 code 全段 close_qfq 整段重算
    （含 date < D 行 = close × 最新锚 qfq）
  5 幂等：同 --since 同 --codes 重跑 → adj_price 全表**逐行相同**
  6 缺省 code 集：--since D 不带 --codes → 只重算 factor.exdate=D 的 code
    （另一 code 完全不动，禁全库重灌 §5.5）
  7 T07 断电负例：RECOMPUTE_CRASH_AT=before_commit（os._exit(9) 等价注入）
    → adj_price 全表与重算前**逐行相同**（无半段）
  8 T07 磁盘满负例：RECOMPUTE_IOFAIL_AT=before_commit（OSError 注入）
    → rc=1 回滚，adj_price 与 factor_version 不变，recompute.json status=fail
  9 T07 组合负例：因子替换成功（factor 新）但重算失败 → 因子不回退、
    adj_price 保持旧值、recompute.json factor_price_inconsistent=true + 告警
 10 §5.4 熔断复用：连续失败 3 次 → 第 4 次拒跑；成功后计数清零
     （与 apply.py 共用 run/factor_swap_state.json）

不硬编码主机路径；临时目录走 tempfile。退出码：0 全过；1 任一失败。
"""
import json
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
    print("环境不足：recompute-test 需 Python ≥3.14，PATH 中无 python3.14")
    sys.exit(2)


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PY = sys.executable  # 已保证 ≥3.14

DAYS = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
D = "2026-12-03"          # 因子变更生效日（--since）
PREV = "2026-11-30"
NONTRADE = "2026-12-06"   # 周日（日历 is_trading_day=0）
ABSENT = "2026-12-20"     # 日历缺该日

# 两只品种：A 显式指定重算；B 同 D 有因子变更（测缺省 code 集）
A = ("sh", "600100")
B = ("sz", "000100")

# 因子两版：v1（exdate=PREV）→ v2（exdate=D，D 起生效）
FACTORS_A = [(PREV, 2.0, 0.50), (D, 3.0, 0.40)]
FACTORS_B = [(D, 1.5, 0.80)]


def base_env(root, extra=None):
    env = {"REPO_ROOT": root, "MARKET_DB": os.path.join(root, "data", "market.db"),
           "PATH": os.environ.get("PATH", "")}
    env.pop("RECOMPUTE_CRASH_AT", None)
    env.pop("RECOMPUTE_IOFAIL_AT", None)
    if extra:
        env.update(extra)
    return env


def run_rec(root, args, extra=None):
    p = subprocess.run([PY, os.path.join(repo_root(), "scripts", "recompute.py")] + args,
                       capture_output=True, text=True, env=base_env(root, extra))
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def kline_close(i):
    return 10.0 + i


def build_root():
    """临时仓库：migrate + 日历 + meta + daily_kline（两 code × 5 日）+
    factor（两版）+ factor_version + 初始 adj_price（按 v1 因子算好的旧值）。"""
    root = tempfile.mkdtemp(prefix="m23-")
    os.makedirs(os.path.join(root, "data"))
    subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"),
                    "--db", os.path.join(root, "data", "market.db")],
                   capture_output=True, text=True, env=base_env(root), check=True)
    conn = sqlite3.connect(os.path.join(root, "data", "market.db"))
    try:
        cur = conn.cursor()
        cur.executemany("INSERT OR REPLACE INTO trade_calendar "
                        "(date, is_trading_day, exchange) VALUES (?, ?, ?)",
                        [(d, 1, "sh") for d in DAYS] + [(NONTRADE, 0, "sh")])
        for m, c in (A, B):
            cur.execute("INSERT OR REPLACE INTO meta_symbol "
                        "(market, code, name, board, is_st, list_date) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (m, c, f"T-{c}", "main", 0,
                                                       "2020-01-01"))
        # daily_kline：两 code × 5 日，close=10+i（i 为日序）
        for m, c in (A, B):
            for i, d in enumerate(DAYS):
                close = kline_close(i)
                cur.execute(
                    "INSERT OR REPLACE INTO daily_kline "
                    "(market, code, date, open, high, low, close, volume, "
                    "amount_cents, src, provider, as_of, ingested_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (m, c, d, close, close, close, close, 1000, 100000,
                     "tx", "tx", None, "2026-12-05T18:00:00+08:00"))
        # factor 两版 + factor_version（last_exdate=D，即云端已替换到 v2）
        for m, c, factors in ((A[0], A[1], FACTORS_A), (B[0], B[1], FACTORS_B)):
            for ex, hfq, qfq in factors:
                cur.execute("INSERT OR REPLACE INTO factor "
                            "(market, code, exdate, hfq, qfq) VALUES (?, ?, ?, ?, ?)",
                            (m, c, ex, hfq, qfq))
            cur.execute("INSERT OR REPLACE INTO factor_version "
                        "(market, code, last_exdate, updated_at) VALUES (?, ?, ?, ?)",
                        (m, c, factors[-1][0], "2026-12-05T18:00:00+08:00"))
        # 初始 adj_price（旧值）：全部行都按 v1 语义预填——A 的 D 前有效因子=2.0，
        # D 起（若按 v1 无 D 版因子）也用 2.0；B 无 v1 → 全 1.0。
        # 即「因子已替换成 v2，但 adj_price 还是替换前算的」的组合态。
        for m, c, factors in ((A[0], A[1], FACTORS_A), (B[0], B[1], FACTORS_B)):
            v1 = [f for f in factors if f[0] < D]
            for i, d in enumerate(DAYS):
                hfq, qfq = 1.0, 1.0
                for ex, h, q in v1:
                    if ex <= d:
                        hfq, qfq = h, q
                cur.execute(
                    "INSERT OR REPLACE INTO adj_price "
                    "(market, code, date, close_hfq, close_qfq) VALUES (?, ?, ?, ?, ?)",
                    (m, c, d, kline_close(i) * hfq, kline_close(i) * qfq))
        conn.commit()
    finally:
        conn.close()
    return root


def dump_adj(root, market=None, code=None):
    """adj_price 全表（或单 code）逐行 dump，供前后比对（T07 逐行回滚）。"""
    conn = sqlite3.connect(os.path.join(root, "data", "market.db"))
    try:
        sql = "SELECT market, code, date, close_hfq, close_qfq FROM adj_price"
        if market is not None:
            sql += f" WHERE market='{market}' AND code='{code}'"
        return conn.execute(sql + " ORDER BY market, code, date").fetchall()
    finally:
        conn.close()


def eff(factors, d):
    hfq, qfq = 1.0, 1.0
    for ex, h, q in factors:
        if ex <= d:
            hfq, qfq = h, q
    return hfq, qfq


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    print("== 1 校验负例（exit 2）==")
    root = build_root()
    rc, out = run_rec(root, ["--since", "20261203", "--codes", f"{A[0]}.{A[1]}"])
    check(rc == 2 and "YYYY-MM-DD" in out, "非法日期格式 → exit 2")
    rc, out = run_rec(root, ["--since", ABSENT])
    check(rc == 2 and "trade_calendar" in out and "无该日历行" in out,
          "日历缺该日 → exit 2（无该日历行）")
    rc, out = run_rec(root, ["--since", NONTRADE])
    check(rc == 2 and "非交易日" in out, "非交易日 → exit 2")
    rc, out = run_rec(root, ["--since", "2026-12-01"])
    check(rc == 2 and "无因子变更记录" in out,
          "D 无因子变更且未指定 --codes → exit 2")
    rc, out = run_rec(root, ["--since", D, "--codes", "sh600100"])
    check(rc == 2 and "market.code" in out, "--codes 条目非法（无点分隔）→ exit 2")

    print("== 2 基础重算（--since D --codes A）==")
    rc, out = run_rec(root, ["--since", D, "--codes", f"{A[0]}.{A[1]}"])
    check(rc == 0, f"rc=0: {out.strip()[-100:]}")
    rj = read_json(os.path.join(root, "run", D, "recompute.json"))
    check(rj["status"] == "ok" and rj["since"] == D
          and rj["codes"] == [f"{A[0]}.{A[1]}"],
          "recompute.json since/codes 正确")
    check(rj["hfq_rows"] == 2 and rj["qfq_rows"] == 5,
          "hfq_rows=2（date>=D 2 日）qfq_rows=5（整段 5 日）")
    check(rj["qfq_full_recalc"] is True and isinstance(rj["duration_ms"], int),
          "qfq_full_recalc=true + duration_ms")
    # B 未在 --codes：本次完全不动（禁全库重灌）
    adjB = dump_adj(root, *B)
    check(all(row[3] == kline_close(i) * 1.0 and row[4] == kline_close(i) * 1.0
              for i, row in zip(range(5), adjB)),
          "--codes 未含 B → B 的 adj_price 不动（禁全库重灌 §5.5）")

    print("== 3 hfq 语义（锚定最早：date<D 行 close_hfq 逐值不变）==")
    adjA = dump_adj(root, *A)
    for i, d in enumerate(DAYS):
        hfq_eff, _ = eff(FACTORS_A, d)
        row = [r for r in adjA if r[2] == d][0]
        expect_hfq = kline_close(i) * hfq_eff
        if d < D:
            check(row[3] == expect_hfq,
                  f"{d}（<D）close_hfq={row[3]} 与重算一致且逐值不变"
                  f"（D 前有效因子未变）")
        else:
            check(row[3] == expect_hfq,
                  f"{d}（>=D）close_hfq=close×新因子 {expect_hfq}")

    print("== 4 qfq 语义（锚定最新：全段整段重算，含 date<D）==")
    for i, d in enumerate(DAYS):
        _, qfq_eff = eff(FACTORS_A, d)  # 最新锚：D 前行 qfq 取旧 exdate 版
        row = [r for r in adjA if r[2] == d][0]
        check(row[4] == kline_close(i) * qfq_eff,
              f"{d} close_qfq=close×有效 qfq {qfq_eff}（{kline_close(i)}×{qfq_eff}）")
    # D 前行 qfq 用 v1（0.5）与 v2（0.4）验证确按 exdate<=date 取：D 前仍 0.5
    check([r for r in adjA if r[2] == DAYS[0]][0][4] == kline_close(0) * 0.50,
          "D 前行 qfq 因子取 exdate<=date 最近（0.50 非 0.40）")
    check([r for r in adjA if r[2] == D][0][4] == kline_close(3) * 0.40,
          "D 起行 qfq 因子切到 v2（0.40）")

    print("== 5 幂等（同 --since 同 --codes 重跑逐行相同）==")
    before = dump_adj(root)
    rc, out = run_rec(root, ["--since", D, "--codes", f"{A[0]}.{A[1]}"])
    check(rc == 0, "重跑 rc=0")
    check(dump_adj(root) == before, "adj_price 全表逐行相同（幂等）")

    print("== 6 缺省 code 集（无 --codes → 只重算 factor.exdate=D 的 code）==")
    # B 同 D 有因子变更：跑缺省集应同时刷新 A、B
    rc, out = run_rec(root, ["--since", D])
    check(rc == 0 and "codes=2" in out, f"rc=0 且缺省集=2 code: {out.strip()[-100:]}")
    rj = read_json(os.path.join(root, "run", D, "recompute.json"))
    check(sorted(rj["codes"]) == [f"{A[0]}.{A[1]}", f"{B[0]}.{B[1]}"],
          "缺省集 = factor.exdate=D 的 {A、B}")
    adjB = dump_adj(root, *B)
    # B 的因子只有 v2（exdate=D）：D 前行有效因子=1.0、D 起=0.80（exdate<=date 最近）
    check(all(adjB[i][4] == kline_close(i) * (1.0 if DAYS[i] < D else 0.80)
              for i in range(5)),
          "B close_qfq 按 exdate<=date 取：D 前=close×1.0、D 起=close×0.80")
    check(all(adjB[i][3] == kline_close(i) * (1.0 if i < 3 else 1.5)
              for i in range(5)),
          "B close_hfq：D 前=close×1.0（保持）、D 起=close×1.5")

    print("== 7 T07 断电负例（CRASH 注入 → 逐行回滚，无半段）==")
    root2 = build_root()
    before = dump_adj(root2)
    rc, out = run_rec(root2, ["--since", D], {"RECOMPUTE_CRASH_AT": "before_commit"})
    check(rc == 9, f"注入点 os._exit(9) 生效（rc={rc}）")
    check(dump_adj(root2) == before,
          "断电后 adj_price 与重算前**逐行相同**（未提交事务不落盘）")

    print("== 8 T07 磁盘满负例（IOFAIL 注入 → ROLLBACK + fail 记录）==")
    fv_before = None
    conn = sqlite3.connect(os.path.join(root2, "data", "market.db"))
    try:
        fv_before = conn.execute(
            "SELECT market, code, last_exdate, updated_at FROM factor_version "
            "ORDER BY market, code").fetchall()
    finally:
        conn.close()
    rc, out = run_rec(root2, ["--since", D], {"RECOMPUTE_IOFAIL_AT": "before_commit"})
    check(rc == 1 and "ROLLBACK" in out, "rc=1 + ROLLBACK 提示")
    check(dump_adj(root2) == before, "磁盘满回滚后 adj_price 逐行不变")
    conn = sqlite3.connect(os.path.join(root2, "data", "market.db"))
    try:
        fv_after = conn.execute(
            "SELECT market, code, last_exdate, updated_at FROM factor_version "
            "ORDER BY market, code").fetchall()
    finally:
        conn.close()
    check(fv_after == fv_before, "factor_version 不变")
    rj = read_json(os.path.join(root2, "run", D, "recompute.json"))
    check(rj["status"] == "fail" and "OSError" in rj["error"],
          "recompute.json status=fail + error 记录")

    print("== 9 T07 组合负例（因子替换成功 + 重算失败 → 显式不一致标记）==")
    # root2 现状即「因子已替换成 v2（factor.exdate=D 存在、factor_version=D）
    # 但 adj_price 仍是旧值」→ 重算再失败 → 须有显式标记 + 告警，禁静默
    rc, out = run_rec(root2, ["--since", D], {"RECOMPUTE_IOFAIL_AT": "before_commit"})
    rj = read_json(os.path.join(root2, "run", D, "recompute.json"))
    check(rj.get("factor_price_inconsistent") is True,
          "recompute.json factor_price_inconsistent=true（因子新/价格旧）")
    check("因子新/价格旧" in out and "人工核查" in out, "显式告警文案输出")
    check(dump_adj(root2) == before, "失败后 adj_price 保持旧值（不静默改数）")
    conn = sqlite3.connect(os.path.join(root2, "data", "market.db"))
    try:
        fcnt = conn.execute("SELECT COUNT(*) FROM factor WHERE exdate=?",
                            (D,)).fetchone()[0]
    finally:
        conn.close()
    check(fcnt == 2, "因子不回退（factor 表 v2 仍在：A 1 行 + B 1 行 = 2 行 exdate=D）")

    print("== 10 §5.4 熔断复用（连续失败 3 次 → 拒跑；成功清零）==")
    for i in range(3):
        run_rec(root2, ["--since", D], {"RECOMPUTE_IOFAIL_AT": "before_commit"})
    state = read_json(os.path.join(root2, "run", "factor_swap_state.json"))
    check(state.get("fail_streak") == 3, "连续失败计数 3/3（factor_swap_state 共用）")
    rc, out = run_rec(root2, ["--since", D])
    check(rc == 1 and "停止自动重算" in out and "转人工" in out,
          "第 4 次熔断拒跑 → 告警转人工")
    # 人工核查后清计数（删除状态文件）→ 恢复；成功跑清零
    os.remove(os.path.join(root2, "run", "factor_swap_state.json"))
    rc, out = run_rec(root2, ["--since", D])
    check(rc == 0, "清计数后恢复 rc=0")
    state = read_json(os.path.join(root2, "run", "factor_swap_state.json"))
    check(state.get("fail_streak") == 0, "成功后计数清零")

    print(f"\n{'ALL PASS' if not _fails else 'FAIL: ' + '; '.join(_fails)} "
          f"({len(_fails)} 失败)")
    return 0 if not _fails else 1


if __name__ == "__main__":
    sys.exit(main())
