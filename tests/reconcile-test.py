#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reconcile.py / run_day.py 回归（M1-5，openclaw 派单验收判据）。

覆盖：
  1 环境前置：daily 缺 --remote-json → exit 1；缺库 → exit 2
  2 export db：三项聚合（cnt/sum_amount_cents/rowhash_all）与独立重算一致
  3 同数据自比：pkg export → daily vs db（apply 后）→ 差额=0 exit 0
  4 构造差异-行哈希：remote 一行 hash 改动 → exit 1 + 工单含首个差异 market/code
  5 构造差异-对端缺行：remote 删一行 → exit 1 + 工单（对端缺行）
  6 构造差异-求和：sum_amount_cents 差 1 分 → exit 1 + 工单（P0-3 整数差=0）
  7 工单落盘格式：tickets/REC-<date>-<seq>.md，type=daily，action 禁自动修
  8 noop：非交易日无包无行 → OK；有包 → FAIL；有当日行 → FAIL
  9 run_day 全链：C5→C8 四步 stage.json 齐 + 全 OK + exit 0
 10 run_day C6 失败即停：c6 fail 落盘，c7/c8 不执行（不带病跑）
 11 run_day 非交易日：仅跑 noop（日历 is_trading_day=0）
 12 run_day 日历缺该日：calendar_missing 按非交易日处理（禁系统本地时间）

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
    print("环境不足：reconcile-test 需 Python ≥3.14（stdlib compression.zstd），"
          "PATH 中无 python3.14（run_core 可用 PYTHON_BIN 指定）")
    sys.exit(2)


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PY = sys.executable  # 已保证 ≥3.14
DATE = "2026-12-04"        # 交易日
PREV = "2026-12-03"
NONTRADE = "2026-12-06"    # 周日（日历 is_trading_day=0）
MISSING = "2026-12-20"     # 日历缺该日


def base_env(tmp, extra=None):
    env = {"REPO_ROOT": tmp, "MARKET_DB": os.path.join(tmp, "data", "market.db"),
           "CLOUD_OWNER_APPID": "test-app-1044603",
           "PATH": os.environ.get("PATH", "")}
    if extra:
        env.update(extra)
    return env


def run_py(args, tmp):
    p = subprocess.run([PY] + args, capture_output=True, text=True,
                       env=base_env(tmp))
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def rec(tmp, *a):
    return run_py([os.path.join(repo_root(), "scripts", "reconcile.py")] + list(a), tmp)


def runday(tmp, date=DATE):
    return run_py([os.path.join(repo_root(), "scripts", "run_day.py"),
                   "--date", date, "--stage", "local"], tmp)


POOL = [("sh", f"{600100 + i:06d}") for i in range(12)]


def kline_row(market, code, close=10.1, open_=10.0, low=9.8, high=None,
              volume=1000, amount_cents=100000):
    return {"market": market, "code": code, "date": DATE, "open": open_,
            "high": high if high is not None else max(open_, close),
            "low": low, "close": close, "volume": volume,
            "amount_cents": amount_cents, "src": "tx", "provider": "tx"}


def clean_rows(n=6):
    return [kline_row(m, c) for m, c in POOL[:n]]


def setup_case(rows):
    """tmp 仓库 + calendar/meta/prev_close + 打包拷 inbox（仿 verify-test）。"""
    tmp = tempfile.mkdtemp(prefix="rec-test-")
    os.makedirs(os.path.join(tmp, "data"))
    subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"),
                    "--db", os.path.join(tmp, "data", "market.db")],
                   capture_output=True, text=True, env=base_env(tmp), check=True)
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    try:
        cur = conn.cursor()
        cur.executemany("INSERT OR REPLACE INTO trade_calendar "
                        "(date, is_trading_day, exchange) VALUES (?, ?, ?)",
                        [(PREV, 1, "sh"), (DATE, 1, "sh"), (NONTRADE, 0, "sh")])
        cur.executemany("INSERT OR REPLACE INTO meta_symbol "
                        "(market, code, name, board, is_st, list_date) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(m, c, f"R-{c}", "main", 0, "2020-01-01") for m, c in POOL])
        cur.executemany(
            "INSERT OR REPLACE INTO daily_kline "
            "(market, code, date, open, high, low, close, volume, amount_cents, "
            " src, provider, as_of, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            [(m, c, PREV, 10.0, 10.1, 9.9, 10.0, 500, 50000, "tx", "tx", None,
              "2026-12-03T18:00:00+08:00") for m, c in POOL])
        conn.commit()
    finally:
        conn.close()
    staged = os.path.join(tmp, "staged", DATE)
    os.makedirs(staged)
    with open(os.path.join(staged, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    rc, out = run_py([os.path.join(repo_root(), "scripts", "pack.py"),
                      "--date", DATE], tmp)
    assert rc == 0, f"pack 失败: {out}"
    os.makedirs(os.path.join(tmp, "inbox"), exist_ok=True)
    shutil.copytree(os.path.join(tmp, "outbox", "pkg", DATE),
                    os.path.join(tmp, "inbox", DATE))
    return tmp


def apply_pkg(tmp):
    rc, out = run_py([os.path.join(repo_root(), "scripts", "apply.py"),
                      "--date", DATE], tmp)
    assert rc == 0, f"apply 失败: {out}"


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def export_db(tmp, out):
    return rec(tmp, "--date", DATE, "--mode", "export", "--source", "db",
               "--out", out)


def export_pkg(tmp, out):
    return rec(tmp, "--date", DATE, "--mode", "export", "--source", "pkg",
               "--out", out)


def daily(tmp, remote):
    return rec(tmp, "--date", DATE, "--mode", "daily", "--remote-json", remote)


def main():
    print("== 1 环境前置 ==")
    tmp = tempfile.mkdtemp(prefix="rec-test-")
    os.makedirs(os.path.join(tmp, "data"))
    subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"),
                    "--db", os.path.join(tmp, "data", "market.db")],
                   capture_output=True, text=True, env=base_env(tmp), check=True)
    rc, out = rec(tmp, "--date", DATE, "--mode", "daily", "--remote-json", "/nonexistent.json")
    check(rc == 1 and "remote-json" in out, "daily 缺 remote 文件 → exit 1")
    rc, out = rec(tmp, "--date", DATE, "--mode", "daily")
    check(rc == 1 and "remote-json" in out, "daily 未提供 --remote-json → exit 1")
    rc, out = rec(tmp, "--date", "20261204", "--mode", "noop")
    check(rc == 1, "日期格式非法 → exit 1")
    # 缺目标库：另起空 tmp（不带 data/market.db）
    tmp_nd = tempfile.mkdtemp(prefix="rec-test-")
    rc, out = rec(tmp_nd, "--date", DATE, "--mode", "noop")
    check(rc == 2 and "环境不足" in out, "缺目标库 → exit 2")
    shutil.rmtree(tmp_nd, ignore_errors=True)
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 2 export db 三项聚合（与独立重算一致）==")
    tmp = setup_case(clean_rows(6))
    apply_pkg(tmp)
    out_json = os.path.join(tmp, "r", "db.json")
    rc, out = export_db(tmp, out_json)
    check(rc == 0, "export db exit=0")
    agg = read_json(out_json)
    # 独立重算（不经 reconcile 代码路径）
    conn = sqlite3.connect("file:" + os.path.join(tmp, "data", "market.db") + "?mode=ro",
                           uri=True)
    rows = conn.execute("SELECT market, code, date, open, high, low, close, "
                        "volume, amount_cents FROM v_daily_kline WHERE date = ? "
                        "ORDER BY market, code", (DATE,)).fetchall()
    conn.close()
    check(agg["cnt"] == len(rows) == 6, "cnt=6（COUNT）")
    check(agg["sum_amount_cents"] == 6 * 100000, "sum_amount_cents 整数求和")
    check(agg["rowhash_all"] and len(agg["rows"]) == 6, "rows 行级哈希齐")
    import hashlib
    r0 = rows[0]
    rh = hashlib.sha1("|".join([str(r0[0]), str(r0[1]), str(r0[2]), repr(r0[3]),
                                repr(r0[4]), repr(r0[5]), repr(r0[6]), str(r0[7]),
                                str(r0[8])]).encode()).hexdigest()
    check(agg["rows"][0][2] == rh, "行哈希算法与设计 §7.1 逐行一致（首行独立验证）")
    # 行序稳定（ORDER BY market,code）
    check([r[:2] for r in agg["rows"]] == sorted([r[:2] for r in agg["rows"]]),
          "rows 按 market,code 排序")

    print("== 3 同数据自比 → 差额=0 ==")
    pkg_json = os.path.join(tmp, "r", "pkg.json")
    rc, out = export_pkg(tmp, pkg_json)
    check(rc == 0 and "cnt=6" in out, "export pkg exit=0（manifest 交叉核对过）")
    pkg_agg = read_json(pkg_json)
    check(pkg_agg["cnt"] == agg["cnt"] and
          pkg_agg["sum_amount_cents"] == agg["sum_amount_cents"] and
          pkg_agg["rowhash_all"] == agg["rowhash_all"],
          "包导出与库导出三项全等（同数据自比）")
    rc, out = daily(tmp, pkg_json)
    check(rc == 0 and "差额=0" in out, "daily 同数据自比 → exit 0 差额=0")
    good_tmp = tmp  # §7 复用

    print("== 4 构造差异-行哈希（首个差异定位）==")
    tmp = setup_case(clean_rows(6))
    apply_pkg(tmp)
    pkg_json = os.path.join(tmp, "r", "pkg.json")
    export_pkg(tmp, pkg_json)
    tam = read_json(pkg_json)
    tam["rows"][2][2] = "deadbeef"  # 第 3 行哈希改动（模拟对端该行数据不同）
    # 对端会用自己的行集合重算聚合：rowhash_all 须同步重算，三项判据才检得出
    tam["rowhash_all"] = hashlib.sha1(
        "".join(r[2] for r in tam["rows"]).encode()).hexdigest()
    tp = os.path.join(tmp, "r", "tampered.json")
    with open(tp, "w", encoding="utf-8") as f:
        json.dump(tam, f)
    rc, out = daily(tmp, tp)
    check(rc == 1 and "rowhash_all" in out and "不等" in out,
          "行哈希改动 → rowhash_all 不等 → exit 1")
    tickets = sorted(os.listdir(os.path.join(tmp, "tickets")))
    check(len(tickets) == 1 and tickets[0] == "REC-2026-12-04-001.md",
          "工单 REC-<date>-001 落盘")
    tic = open(os.path.join(tmp, "tickets", tickets[0]), encoding="utf-8").read()
    target_row = tam["rows"][2]  # export 前 rows 已按 market,code 序
    check(f"{target_row[0]}{target_row[1]}" in out, "输出含首个差异 market/code")
    check(target_row[0] in tic and target_row[1] in tic and "deadbeef" in tic,
          "工单含首个差异行 + 两端 hash")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 5 构造差异-对端缺行 ==")
    tmp = setup_case(clean_rows(6))
    apply_pkg(tmp)
    pkg_json = os.path.join(tmp, "r", "pkg.json")
    export_pkg(tmp, pkg_json)
    tam = read_json(pkg_json)
    gone = tam["rows"].pop()  # 对端删最后一行（cnt/sum 不改 → rowhash 检出）
    tam["rowhash_all"] = hashlib.sha1(
        "".join(r[2] for r in tam["rows"]).encode()).hexdigest()
    tp = os.path.join(tmp, "r", "tampered.json")
    with open(tp, "w", encoding="utf-8") as f:
        json.dump(tam, f)
    rc, out = daily(tmp, tp)
    check(rc == 1 and "对端缺行" in out and f"{gone[0]}{gone[1]}" in out,
          "对端缺行 → exit 1 + 首个差异定位")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 6 构造差异-求和（P0-3 整数差）==")
    tmp = setup_case(clean_rows(6))
    apply_pkg(tmp)
    pkg_json = os.path.join(tmp, "r", "pkg.json")
    export_pkg(tmp, pkg_json)
    tam = read_json(pkg_json)
    tam["sum_amount_cents"] += 1  # 差 1 分
    tp = os.path.join(tmp, "r", "tampered.json")
    with open(tp, "w", encoding="utf-8") as f:
        json.dump(tam, f)
    rc, out = daily(tmp, tp)
    check(rc == 1 and "sum_amount_cents" in out and "不等" in out,
          "sum 差 1 分 → exit 1（整数差=0 才平）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 7 工单格式（§7.4）==")
    # 复用 good_tmp（对账已过，无工单）——先确认无残留工单，再造一个检查格式
    check(not os.path.isdir(os.path.join(good_tmp, "tickets")) or
          not os.listdir(os.path.join(good_tmp, "tickets")),
          "对账通过 → 不出工单")
    tp = os.path.join(good_tmp, "r", "tampered.json")
    tam = read_json(os.path.join(good_tmp, "r", "pkg.json"))  # good_tmp 的包导出
    tam["cnt"] += 1
    with open(tp, "w", encoding="utf-8") as f:
        json.dump(tam, f)
    daily(good_tmp, tp)
    tdir = os.path.join(good_tmp, "tickets")
    tname = sorted(os.listdir(tdir))[-1]
    tic = open(os.path.join(tdir, tname), encoding="utf-8").read()
    check("type: daily" in tic and "mode: daily" in tic, "工单 type/mode=daily")
    check("metric: cnt" in tic, "工单 metric 记差异项")
    check("action: 人工核查（禁止自动改）" in tic, "工单 action 禁自动修（R9）")
    check(tname.startswith("REC-2026-12-04-") and tname.endswith(".md"),
          "工单命名 REC-<date>-<seq>.md")
    # 再造一次 → 序号递增
    tam["cnt"] += 1
    with open(tp, "w", encoding="utf-8") as f:
        json.dump(tam, f)
    daily(good_tmp, tp)
    names = sorted(os.listdir(tdir))
    check(len(names) == 2 and names[1] > names[0], "重复差异 → seq 递增不覆盖")
    shutil.rmtree(good_tmp, ignore_errors=True)

    print("== 8 noop 防误报（非交易日）==")
    tmp = setup_case(clean_rows(6))
    rc, out = rec(tmp, "--date", NONTRADE, "--mode", "noop")
    check(rc == 0 and "OK noop" in out, "非交易日无包无行 → noop OK")
    # 有包 → FAIL（非交易日不应有包）
    rc, out = rec(tmp, "--date", NONTRADE, "--mode", "noop",
                  )  # NONTRADE 无包，先造：把 DATE 的包复制过去
    pkg_n = os.path.join(tmp, "inbox", NONTRADE)
    os.makedirs(pkg_n, exist_ok=True)
    for fn in ("manifest.json", "kline.ndjson.zst"):
        shutil.copy(os.path.join(tmp, "inbox", DATE, fn), os.path.join(pkg_n, fn))
    rc, out = rec(tmp, "--date", NONTRADE, "--mode", "noop")
    check(rc == 1 and "却有包" in out, "非交易日有包 → noop FAIL")
    shutil.rmtree(pkg_n, ignore_errors=True)
    # 有当日行 → FAIL（当日行=当日 DATE，需要造 DATE 的行但不造包）
    tmp2 = setup_case(clean_rows(6))
    apply_pkg(tmp2)
    os.remove(os.path.join(tmp2, "inbox", DATE, "manifest.json"))  # 拆包
    rc, out = rec(tmp2, "--date", DATE, "--mode", "noop")
    check(rc == 1 and "当日行" in out, "库内有当日行 → noop FAIL")
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(tmp2, ignore_errors=True)

    print("== 9 run_day 全链 C5→C8 ==")
    tmp = setup_case(clean_rows(6))
    rc, out = runday(tmp)
    check(rc == 0 and "四步全 OK" in out, "run_day exit=0（%s）"
          % (out.strip().splitlines()[-1] if out.strip() else ""))
    run_dir = os.path.join(tmp, "run", DATE)
    stages = ["c5_transfer.json", "c6_verify.json", "c7_apply.json",
              "c8_reconcile.json"]
    for s in stages:
        check(os.path.isfile(os.path.join(run_dir, s)), f"{s} 落盘")
    for s in stages:
        sj = read_json(os.path.join(run_dir, s))
        check(sj.get("status") == "ok" and "duration_ms" in sj,
              f"{s} status=ok 且含 duration_ms")
    c7 = read_json(os.path.join(run_dir, "c7_apply.json"))
    check(c7.get("rows") == 6, "c7 rows=6")
    c8 = read_json(os.path.join(run_dir, "c8_reconcile.json"))
    check(c8.get("verify") == "差额=0", "c8 verify=差额=0")
    # openclaw 硬约束②：stage.json 记 mode=inbox_check（与将来 relay_pull 区分）
    c5 = read_json(os.path.join(run_dir, "c5_transfer.json"))
    check(c5.get("mode") == "inbox_check",
          "c5 stage.json 记 mode=inbox_check（openclaw 硬约束②）")
    n = sqlite3.connect(os.path.join(tmp, "data", "market.db")).execute(
        "SELECT COUNT(*) FROM daily_kline WHERE date = ?", (DATE,)).fetchone()[0]
    check(n == 6, "全链后库内当日 6 行（C7 实际应用）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 10a run_day C5 缺包失败（openclaw 硬约束①）==")
    tmp = setup_case(clean_rows(6))
    os.remove(os.path.join(tmp, "inbox", DATE, "manifest.json"))  # 缺包
    rc, out = runday(tmp)
    check(rc == 1 and "c5_transfer" in out and "即停" in out,
          "C5 缺包 → exit 1 即停（不静默跳过）")
    sj = read_json(os.path.join(tmp, "run", DATE, "c5_transfer.json"))
    check(sj.get("status") == "fail" and sj.get("mode") == "inbox_check",
          "c5 stage.json status=fail + mode=inbox_check")
    check(not os.path.isfile(os.path.join(tmp, "run", DATE, "c6_verify.json")),
          "C5 失败 → C6 不执行")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 10 run_day C6 失败即停 ==")
    tmp = setup_case(clean_rows(6))
    with open(os.path.join(tmp, "inbox", DATE, "kline.ndjson.zst"), "ab") as f:
        f.write(b"\x00tamper")  # C6 校验必挂
    rc, out = runday(tmp)
    check(rc == 1 and "c6_verify" in out and "即停" in out, "C6 失败 → exit 1 即停")
    run_dir = os.path.join(tmp, "run", DATE)
    check(read_json(os.path.join(run_dir, "c5_transfer.json")).get("status") == "ok",
          "c5 已写且 ok")
    check(read_json(os.path.join(run_dir, "c6_verify.json")).get("status") == "fail",
          "c6 fail 落盘")
    check(not os.path.isfile(os.path.join(run_dir, "c7_apply.json")) and
          not os.path.isfile(os.path.join(run_dir, "c8_reconcile.json")),
          "c7/c8 未执行（不带病跑）")
    n = sqlite3.connect(os.path.join(tmp, "data", "market.db")).execute(
        "SELECT COUNT(*) FROM daily_kline WHERE date = ?", (DATE,)).fetchone()[0]
    check(n == 0, "库零污染（当日未落行）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 11 run_day 非交易日仅跑 noop ==")
    tmp = setup_case(clean_rows(6))  # NONTRADE 无包无行
    rc, out = runday(tmp, NONTRADE)
    check(rc == 0 and "noop" in out, "非交易日 → 仅 noop exit 0")
    check(os.path.isfile(os.path.join(tmp, "run", NONTRADE, "c8_noop.json")),
          "c8_noop.json 落盘")
    sj = read_json(os.path.join(tmp, "run", NONTRADE, "c8_noop.json"))
    check(sj.get("status") == "ok" and "is_trading_day=0" in sj.get("detail", ""),
          "noop stage status=ok 且注明日历判定")
    for s in ("c5_transfer.json", "c6_verify.json", "c7_apply.json",
              "c8_reconcile.json"):
        check(not os.path.isfile(os.path.join(tmp, "run", NONTRADE, s)),
              f"非交易日不跑 {s}")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 12 run_day 日历缺该日（禁系统时间）==")
    tmp = setup_case(clean_rows(6))
    rc, out = runday(tmp, MISSING)
    check(rc == 0 and "calendar_missing" in out,
          "日历缺该日 → 按非交易日 noop 处理（不查系统本地时间）")
    sj = read_json(os.path.join(tmp, "run", MISSING, "c8_noop.json"))
    check("calendar_missing" in sj.get("detail", ""), "stage 注明 calendar_missing")
    shutil.rmtree(tmp, ignore_errors=True)

    if _fails:
        print("结果：FAIL %d 项" % len(_fails))
        for f in _fails:
            print("  - " + f)
        return RC_FAIL
    print("结果：全过")
    return RC_OK


if __name__ == "__main__":
    sys.exit(main())
