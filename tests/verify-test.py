#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify.py / apply.py 回归（M1-4，openclaw 派单判据：T04/T05/T06/T14 + apply 幂等）。

覆盖（设计 §4 三关 + §3.4 事务边界）：
  1 环境前置：缺包目录 → verify exit 2（§9.1 未审成）；缺库 → exit 2
  2 verify pass（fixtures：meta_symbol/trade_calendar/prev_close 注入库）：
    run/<D>/verify.json status=pass，schema_hash 同版本自检
  3 T04 篡改 manifest → sign 失配拒收，verify_fail/<D>/verify.json 落盘
  4 篡改包文件 → sha256 不符拒收；重签 manifest 改求和 → 整数差≠0 拒收（P0-3）
  5 T05 OHLC 违规（R-3a）→ 整包拒收（1/200 不触发云端 check1 阻断，本地关拦）
  6 T14 板别×ST 四档边界（R-3b，M4）：main 9.9% 放行 / main 11.1% 拒收 /
    ST(gem) 19% 放行 / ST(gem) 21% 拒收（gem 含 ST ±20%）/ ST(main) 4.9% 放行 /
    ST(main) 6% 拒收（main ST ±5%）/ ST(bse) 29% 放行 / ST(bse) 31% 拒收（bse 含 ST ±30%）
  7 R-3d 包内重复 (market,code,date) → 拒收
  8 meta 缺失 → degraded 记录不静默放行（openclaw 派单要求）
  9 apply ×3 幂等：行数/内容不变、sync_applied 恰 1 行、后两次跳过
 10 apply 前置 verify 不过 → 拒收不动库
 11 T06 apply 异常 → ROLLBACK 回应用前状态（kline 不落、sync_applied 空）
 12 因子整段替换（M2-1）：包带 factor → apply 应用 + 替换（M1 拒绝桩已替换；
    替换细节/原子性/抽检在 tests/factor-swap-test.py）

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

# zstd 硬前提：与 pack-test 同机制，低版本从 PATH 找 python3.14 重执行自身，
# 找不到 → rc=2 环境不足（openclaw 06:58 裁定，禁静默 SKIP）。
if sys.version_info < (3, 14):
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：verify-test 需 Python ≥3.14（stdlib compression.zstd），"
          "PATH 中无 python3.14（run_core 可用 PYTHON_BIN 指定）")
    sys.exit(2)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))
from pack import canonical_no_sign  # noqa: E402  （重签用，与 verify 同算法）


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PY = sys.executable  # 已保证 ≥3.14
DATE = "2026-12-04"
PREV = "2026-12-03"   # 上一交易日（fixtures 播 prev_close）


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


# fixtures 品种（market, code, board, is_st）——板别/ST 判定只认 meta_symbol（M4）
# 覆盖四档全组合：main(0/1)、gem(0/1)、star(0)、bse(0/1)
SYMS = [("sh", "600000", "main", 0), ("sh", "600001", "main", 0),
        ("sh", "600002", "main", 1),
        ("sz", "300001", "gem", 0), ("sz", "300002", "gem", 1),
        ("sh", "688001", "star", 0), ("sh", "688002", "star", 0),
        ("bj", "430001", "bse", 0), ("bj", "430002", "bse", 1)]

# 干净数据用的 main 板品种池（唯一 code，防 R-3d 误触）
MAIN_POOL = [("sh", f"{600100 + i:06d}") for i in range(250)]


def seed_fixtures(tmp):
    """trade_calendar + meta_symbol + prev_close（v_daily_kline 经 daily_kline）。"""
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    try:
        cur = conn.cursor()
        cur.executemany("INSERT OR REPLACE INTO trade_calendar "
                        "(date, is_trading_day, exchange) VALUES (?, ?, ?)",
                        [(PREV, 1, "sh"), (DATE, 1, "sh")])
        cur.executemany("INSERT OR REPLACE INTO meta_symbol "
                        "(market, code, name, board, is_st, list_date) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(m, c, f"FIXTURE-{c}", b, st, "2020-01-01")
                         for m, c, b, st in SYMS]
                        + [(m, c, f"POOL-{c}", "main", 0, "2020-01-01")
                           for m, c in MAIN_POOL])
        # prev_close = 10.0（R-3b 基准）
        cur.executemany(
            "INSERT OR REPLACE INTO daily_kline "
            "(market, code, date, open, high, low, close, volume, amount_cents, "
            " src, provider, as_of, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            [(m, c, PREV, 10.0, 10.1, 9.9, 10.0, 500, 50000, "tx", "tx",
              None, "2026-12-03T18:00:00+08:00") for m, c, _, _ in SYMS]
            + [(m, c, PREV, 10.0, 10.1, 9.9, 10.0, 500, 50000, "tx", "tx",
                None, "2026-12-03T18:00:00+08:00") for m, c in MAIN_POOL])
        conn.commit()
    finally:
        conn.close()


def kline_row(market, code, close, date=DATE, open_=10.0, low=9.8,
              high=None, volume=1000, amount_cents=100000):
    return {"market": market, "code": code, "date": date,
            "open": open_, "high": high if high is not None else max(open_, close),
            "low": low, "close": close, "volume": volume,
            "amount_cents": amount_cents, "src": "tx", "provider": "tx"}


def setup_case(rows, seed=True, restatement=None):
    """tmp 仓库 + fixtures + staged → pack → 拷 inbox。返回 (tmp, rows)。"""
    tmp = tempfile.mkdtemp(prefix="verifytest-")
    db_dir = os.path.join(tmp, "data")
    os.makedirs(db_dir)
    subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"),
                    "--db", os.path.join(db_dir, "market.db")],
                   capture_output=True, text=True, env=base_env(tmp), check=True)
    if seed:
        seed_fixtures(tmp)
    staged = os.path.join(tmp, "staged", DATE)
    os.makedirs(staged)
    with open(os.path.join(staged, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    if restatement is not None:
        with open(os.path.join(staged, "restatement.ndjson"), "w", encoding="utf-8") as f:
            for r in restatement:
                f.write(json.dumps(r) + "\n")
    rc, out = run_script(tmp, "pack.py")
    assert rc == 0, f"pack 失败: {out}"
    os.makedirs(os.path.join(tmp, "inbox"), exist_ok=True)
    shutil.copytree(os.path.join(tmp, "outbox", "pkg", DATE),
                    os.path.join(tmp, "inbox", DATE))
    return tmp, rows


def clean_rows(n=200):
    """n 行干净数据：prev_close=10，close=10.1（+1%，主板限内），品种唯一。"""
    rows = []
    for i in range(n):
        m, c = MAIN_POOL[i % len(MAIN_POOL)]
        rows.append(kline_row(m, c, 10.1))
    return rows


def db_query(tmp, sql, params=()):
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    print("== 1 环境前置 ==")
    tmp = tempfile.mkdtemp(prefix="verifytest-")
    os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
    rc, out = run_script(tmp, "verify.py", extra={"MARKET_DB": os.path.join(tmp, "data", "nope.db")})
    check(rc == 2 and "环境不足" in out, "缺目标库 → exit 2")
    subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"),
                    "--db", os.path.join(tmp, "data", "market.db")],
                   capture_output=True, text=True, env=base_env(tmp), check=True)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 2 and "包目录不存在" in out and "未审成" in out,
          "缺包目录 → verify exit 2（§9.1 未审成，openclaw 12-10 裁定对齐）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 2 verify pass（fixtures 注入：calendar/meta/prev_close）==")
    tmp, rows = setup_case(clean_rows())
    rc, out = run_script(tmp, "verify.py")
    check(rc == 0, "verify exit=0（实跑末行：%s）" % out.strip().splitlines()[-1])
    vj = read_json(os.path.join(tmp, "run", DATE, "verify.json"))
    check(vj.get("status") == "pass" and vj.get("pass") is True, "run/<D>/verify.json status=pass")
    check(vj["check2"]["notes"].get("schema_hash_check") == "same_version",
          "schema_hash 同版本自检（P0-2 不跨版本比）")
    check(vj["check3"]["pass"] is True and not vj["check3"]["failures"],
          "R-3a/b/c/d 全过（200 行 fixtures 品种）")
    good_tmp = tmp  # §9/§10 复用

    print("== 3 T04 篡改 manifest 拒收 ==")
    tmp, _ = setup_case(clean_rows())
    mp = os.path.join(tmp, "inbox", DATE, "manifest.json")
    m = read_json(mp)
    m["kline"]["rows"] = 999  # 篡改
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "sign 校验失败" in out, "篡改 manifest → sign 失配 → exit 1")
    vj = read_json(os.path.join(tmp, "verify_fail", DATE, "verify.json"))
    check(vj.get("status") == "fail" and "sign" in "".join(vj["check2"]["failures"]),
          "verify_fail/<D>/verify.json 落盘审计")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 4 篡改包文件 / 重签改求和 拒收 ==")
    tmp, _ = setup_case(clean_rows())
    zp = os.path.join(tmp, "inbox", DATE, "kline.ndjson.zst")
    with open(zp, "ab") as f:
        f.write(b"\x00tamper")
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "sha256 不符" in out, "篡改 kline.ndjson.zst → sha 不符 → exit 1")
    shutil.rmtree(tmp, ignore_errors=True)

    tmp, _ = setup_case(clean_rows())
    mp = os.path.join(tmp, "inbox", DATE, "manifest.json")
    m = read_json(mp)
    m["kline"]["sum_amount_cents"] += 1  # 模拟云端 bug：求和错但重签
    import hashlib
    m["sign"] = hashlib.sha256(canonical_no_sign(m).encode("utf-8")).hexdigest()
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "SUM(amount_cents)" in out,
          "重签后求和整数差≠0 → 拒收（P0-3 同源差=0 判据）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 5 T05 OHLC 违规拒收（R-3a）==")
    rows = clean_rows()
    rows[0] = kline_row("sh", "600000", 10.5, high=10.2)  # high < max(open,close)
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3a" in out and "OHLC" in out,
          "1/200 OHLC 违规（云端不阻断）→ 本地第3关拒收")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 6 T14 板别×ST 边界（R-3b，四档交叉，板别只认 meta_symbol）==")
    # 放行侧（prev_close=10）：main +9.9% / gem +19% / star +19% /
    # ST(gem) +19%（ST 不再覆盖 gem ±20%）/ ST(main) +4.9%（main ST ±5%）/
    # bse +29% / ST(bse) +29%（bse 含 ST ±30%）
    rows = [kline_row("sh", "600000", 10.99, high=11.0),
            kline_row("sz", "300001", 11.90, high=11.95),
            kline_row("sh", "688001", 11.90, high=11.95),
            kline_row("sz", "300002", 11.90, high=11.95),
            kline_row("sh", "600002", 10.49, high=10.5),
            kline_row("bj", "430001", 12.90, high=12.95),
            kline_row("bj", "430002", 12.90, high=12.95)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 0, "板别边界放行侧（main 9.9/gem 19/star 19/ST(gem) 19/"
          "ST(main) 4.9/bse 29/ST(bse) 29）→ pass")
    shutil.rmtree(tmp, ignore_errors=True)
    # 拒收侧 1：main +11.1% > ±10%
    rows = [kline_row("sh", "600000", 11.11, high=11.15)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=main" in out, "main +11.1% → 拒收")
    shutil.rmtree(tmp, ignore_errors=True)
    # 拒收侧 2：ST(gem) +21% > gem ±20%（ST 不收窄 gem，仍按板别 20%）
    rows = [kline_row("sz", "300002", 12.10, high=12.15)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=gem" in out and "is_st=1" in out,
          "ST(gem) +21% → 拒收（gem 含 ST ±20%）")
    shutil.rmtree(tmp, ignore_errors=True)
    # 拒收侧 2b：ST(main) +6% > main ST ±5%（只有 main 的 ST 收窄到 5%）
    rows = [kline_row("sh", "600002", 10.60, high=10.65)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=main" in out and "is_st=1" in out,
          "ST(main) +6% → 拒收（main ST ±5%）")
    shutil.rmtree(tmp, ignore_errors=True)
    # 拒收侧 2c：bse +31% > ±30%（含 ST，同板别限幅）。
    # 高开构造（open=12.9、low=12.7）：日内涨跌 ~1.6%、振幅 ~3.5%，均低于
    # pack 第 1 关 AMP 50% / CHANGE 30% 阈值——纯测第 3 关 R-3b，不被 C4 阻断。
    rows = [kline_row("bj", "430002", 13.10, open_=12.9, low=12.7, high=13.15)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=bse" in out and "is_st=1" in out,
          "ST(bse) +31% → 拒收（bse 含 ST ±30%）")
    shutil.rmtree(tmp, ignore_errors=True)
    # 拒收侧 3：gem 非 ST +21% > ±20%
    rows = [kline_row("sz", "300001", 12.10, high=12.15)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=gem" in out, "gem 非 ST +21% → 拒收")
    shutil.rmtree(tmp, ignore_errors=True)
    # 精确边界：main ±10%（prev_close=10）→ 跌停 9.0 / 涨停 11.0 含边界放行
    rows = [kline_row("sh", "600000", 9.0, low=8.9),
            kline_row("sh", "600001", 11.0)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 0, "main 跌停 9.0 / 涨停 11.0（±10% 含边界）→ pass")
    shutil.rmtree(tmp, ignore_errors=True)
    # 拒收侧：main 跌停破界 8.99 < 9.0
    rows = [kline_row("sh", "600000", 8.99, low=8.8)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=main" in out, "main 跌停破界 8.99 < 9.0 → 拒收")
    shutil.rmtree(tmp, ignore_errors=True)
    # 拒收侧：main 涨停破界 11.01 > 11.0
    rows = [kline_row("sh", "600001", 11.01, high=11.05)]
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=main" in out, "main 涨停破界 11.01 > 11.0 → 拒收")
    shutil.rmtree(tmp, ignore_errors=True)
    # 取整边界（低价股 prev=1.35，非整分）：真实涨停 1.49 / 跌停 1.22（0.01 ROUND_HALF_UP），
    # 未取整乘积为 1.485 / 1.215，无半厘容差会把合法收盘误判越界、整包拒收。
    def _set_prev(t, close):
        conn = sqlite3.connect(os.path.join(t, "data", "market.db"))
        try:
            conn.execute("UPDATE daily_kline SET close = ? WHERE market = 'sh' "
                         "AND code = '600000' AND date = ?", (close, PREV))
            conn.commit()
        finally:
            conn.close()

    rows = [kline_row("sh", "600000", 1.49, open_=1.45, low=1.45, high=1.50)]
    tmp, _ = setup_case(rows)
    _set_prev(tmp, 1.35)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 0, "prev=1.35 涨停取整 1.49（raw 1.485）→ pass（半厘容差）")
    shutil.rmtree(tmp, ignore_errors=True)
    rows = [kline_row("sh", "600000", 1.50, open_=1.45, low=1.45, high=1.51)]
    tmp, _ = setup_case(rows)
    _set_prev(tmp, 1.35)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=main" in out,
          "prev=1.35 涨停破界 1.50 > 1.49 → 拒收（容差不放行越界）")
    shutil.rmtree(tmp, ignore_errors=True)
    rows = [kline_row("sh", "600000", 1.22, open_=1.25, low=1.20, high=1.25)]
    tmp, _ = setup_case(rows)
    _set_prev(tmp, 1.35)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 0, "prev=1.35 跌停取整 1.22（raw 1.215）→ pass（半厘容差）")
    shutil.rmtree(tmp, ignore_errors=True)
    rows = [kline_row("sh", "600000", 1.21, open_=1.25, low=1.20, high=1.25)]
    tmp, _ = setup_case(rows)
    _set_prev(tmp, 1.35)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "board=main" in out,
          "prev=1.35 跌停破界 1.21 < 1.22 → 拒收")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 7 R-3d 包内重复拒收 ==")
    rows = clean_rows(10)
    rows.append(dict(rows[0]))  # 与第 0 行重复 (market,code,date)
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "R-3d" in out and "重复" in out, "包内重复 (market,code,date) → 拒收")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 8 meta 缺失 → degraded 记录（不静默放行）==")
    rows = clean_rows(10)
    rows.append(kline_row("sz", "399999", 10.1))  # meta_symbol 无此品种
    tmp, _ = setup_case(rows)
    rc, out = run_script(tmp, "verify.py")
    vj = read_json(os.path.join(tmp, "run", DATE, "verify.json"))
    dg = vj["check3"]["degraded"]
    check(rc == 0 and any(d.get("reason") == "meta_missing" and
                          d.get("id") == ["sz", "399999"] for d in dg),
          "meta 缺失 → pass 但 verify.json 记 meta_missing（降级不误杀、不静默）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 9 apply ×3 幂等（行数/内容不变）==")
    rc, out = run_script(good_tmp, "apply.py")
    check(rc == 0 and "inserted=200" in out, "apply#1 exit=0 inserted=200")
    n1 = db_query(good_tmp, "SELECT COUNT(*), SUM(close), SUM(volume) "
                             "FROM daily_kline WHERE date = ? AND market IS NOT NULL",
                  (DATE,))[0]
    for i in (2, 3):
        rc, out = run_script(good_tmp, "apply.py")
        check(rc == 0 and "幂等跳过" in out, f"apply#{i} 幂等跳过（sync_applied 判定）")
    n3 = db_query(good_tmp, "SELECT COUNT(*), SUM(close), SUM(volume) "
                             "FROM daily_kline WHERE date = ? AND market IS NOT NULL",
                  (DATE,))[0]
    check(n1 == n3 == (200, 2020.0, 200 * 1000),
          "×3 后行数/收盘和/量和 完全不变（T01 语义）")
    sa = db_query(good_tmp, "SELECT COUNT(*) FROM sync_applied")[0][0]
    check(sa == 1, "sync_applied 恰 1 行（manifest_sha 主键防重）")

    print("== 10 apply 前置 verify 不过 → 拒收不动库 ==")
    before = db_query(good_tmp, "SELECT COUNT(*) FROM daily_kline")[0][0]
    mp = os.path.join(good_tmp, "inbox", DATE, "manifest.json")
    m = read_json(mp)
    m["kline"]["rows"] = 7
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
    rc, out = run_script(good_tmp, "apply.py")
    after = db_query(good_tmp, "SELECT COUNT(*) FROM daily_kline")[0][0]
    check(rc == 1 and "verify 未通过" in out and before == after,
          "verify 不过 → apply 拒收、库零改动")
    m["kline"]["rows"] = 200  # 还原
    import hashlib
    m["sign"] = hashlib.sha256(canonical_no_sign(m).encode("utf-8")).hexdigest()
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
    shutil.rmtree(good_tmp, ignore_errors=True)

    print("== 11 T06 apply 异常 ROLLBACK ==")
    bad_rstat = [{"market": "sh", "code": "600000", "date": PREV, "field": "bogus",
                  "old_value": 9.9, "new_value": 9.5, "reason": "test",
                  "approved_by": "t14-case"}]  # field 违反 CHECK → 事务内异常
    tmp, _ = setup_case(clean_rows(20), restatement=bad_rstat)
    rc, vout = run_script(tmp, "verify.py")
    check(rc == 0, "坏 restatement 过 verify（check2 只对行数，应用期约束兜底）")
    rc, out = run_script(tmp, "apply.py")
    check(rc == 1 and "ROLLBACK" in out, "apply 异常 → exit 1 + ROLLBACK 告警")
    n = db_query(tmp, "SELECT COUNT(*) FROM daily_kline WHERE date = ?", (DATE,))[0][0]
    sa = db_query(tmp, "SELECT COUNT(*) FROM sync_applied")[0][0]
    check(n == 0 and sa == 0, "kline 零落库、sync_applied 空（回到应用前状态）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 12 因子整段替换（M2-1 已实现，M1 拒绝桩已替换）==")
    tmp, _ = setup_case(clean_rows(20))
    fac = os.path.join(tmp, "staged", DATE, "factor.ndjson")
    with open(fac, "w", encoding="utf-8") as f:
        f.write(json.dumps({"market": "sh", "code": "600000", "exdate": DATE,
                            "hfq": 1.0, "qfq": 1.0, "version": DATE}) + "\n")
    rc, _ = run_script(tmp, "pack.py")
    check(rc == 0, "带 factor 重新出包")
    shutil.rmtree(os.path.join(tmp, "inbox", DATE))
    shutil.copytree(os.path.join(tmp, "outbox", "pkg", DATE),
                    os.path.join(tmp, "inbox", DATE))
    rc, out = run_script(tmp, "verify.py")
    check(rc == 0, "带 factor 包 verify 过（R-3e 版本连续无回退）")
    rc, out = run_script(tmp, "apply.py")
    # M2-1：原「留桩拒绝」断言随桩替换同步更新为应用+替换（PR 注明）；
    # 替换细节/原子性/抽检在 tests/factor-swap-test.py 全覆盖
    check(rc == 0 and "因子整段替换 1/1" in out,
          "包带 factor → apply 应用 + 因子整段替换（独立事务，非部分应用）")
    fv = db_query(tmp, "SELECT last_exdate FROM factor_version "
                        "WHERE market='sh' AND code='600000'")[0][0]
    check(fv == DATE, "factor_version.last_exdate=包版本（一致即同步）")
    sa = db_query(tmp, "SELECT COUNT(*) FROM sync_applied")[0][0]
    check(sa == 1, "因子包应用 → sync_applied 恰 1 行")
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
