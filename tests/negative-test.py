#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M7 负例回归（设计 §9 T17-T20）：sign 篡改 / 版本高拒 / 并发锁 / 半包。

每条都真跑 scripts/verify.py / scripts/apply.py 子进程，断言精确退出码 + 关键文案：

  T17 sign 篡改（verify exit 1，签名/校验类错误）：
      a. 改 manifest.sign → sign 失配拒收
      b. 改 payload（kline 字节）→ sha256 不符拒收
      c. 改数据 + 同步改 manifest.files 对应 sha（不动 sign）→ sign 失配拒收
         （证明 sign 覆盖整个 manifest 含 files，确实被消费，非摆设）
  T18 版本高拒（verify exit 2，未审成 + 版本不匹配文案）：
      schema_version 高于本地支持（重签后仍被拒，版本判据独立于 sign）
  T19 并发锁（apply exit 2，锁超时且零部分写入）：
      locks/market.lock 被占 → apply 锁超时 exit 2，表行数与写前一致、sync_applied 空
  T20 半包（verify exit 2，未审成，不得进入 apply）：
      a. 删 manifest.files 列出的分片 → 缺文件 exit 2
      b. 删 checksums.txt → 缺 checksums.txt exit 2

不硬编码主机路径；临时目录走 tempfile；fixture 复用 verify-test 同构
（migrate + seed fixtures + staged → pack → inbox）。
退出码：0 全过；1 任一失败；2 环境不足（Python < 3.14 且无 python3.14）。
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

RC_OK, RC_FAIL = 0, 1
_fails = []

# zstd 硬前提：与 verify-test 同机制，低版本从 PATH 找 python3.14 重执行自身，
# 找不到 → rc=2 环境不足（禁静默 SKIP）。
if sys.version_info < (3, 14):
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：negative-test 需 Python ≥3.14（stdlib compression.zstd），"
          "PATH 中无 python3.14（run_core 可用 PYTHON_BIN 指定）")
    sys.exit(2)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "scripts"))
from pack import SCHEMA_VERSION, canonical_no_sign, sha256_file  # noqa: E402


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
SYMS = [("sh", "600000", "main", 0), ("sh", "600001", "main", 0)]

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


def clean_rows(n=200):
    """n 行干净数据：prev_close=10，close=10.1（+1%，主板限内），品种唯一。"""
    rows = []
    for i in range(n):
        m, c = MAIN_POOL[i % len(MAIN_POOL)]
        rows.append(kline_row(m, c, 10.1))
    return rows


def setup_case(rows, seed=True):
    """tmp 仓库 + fixtures + staged → pack → 拷 inbox。返回 tmp。"""
    tmp = tempfile.mkdtemp(prefix="negtest-")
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
    rc, out = run_script(tmp, "pack.py")
    assert rc == 0, f"pack 失败: {out}"
    os.makedirs(os.path.join(tmp, "inbox"), exist_ok=True)
    shutil.copytree(os.path.join(tmp, "outbox", "pkg", DATE),
                    os.path.join(tmp, "inbox", DATE))
    return tmp


def db_query(tmp, sql, params=()):
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def resign(manifest):
    """按 pack.py 同算法重签（canonical_no_sign 去 sign 后 sha256）。"""
    manifest["sign"] = hashlib.sha256(
        canonical_no_sign(manifest).encode("utf-8")).hexdigest()
    return manifest


def main():
    print("== T17 sign 篡改（verify exit 1）==")
    # a. 改 manifest.sign → sign 失配
    tmp = setup_case(clean_rows(10))
    mp = os.path.join(tmp, "inbox", DATE, "manifest.json")
    m = read_json(mp)
    m["sign"] = "0" * 64
    write_json(mp, m)
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "sign 校验失败" in out,
          "T17a 改 manifest.sign → exit 1 + sign 校验失败")
    shutil.rmtree(tmp, ignore_errors=True)

    # b. 改 payload（kline 字节）→ sha256 不符
    tmp = setup_case(clean_rows(10))
    zp = os.path.join(tmp, "inbox", DATE, "kline.ndjson.zst")
    with open(zp, "ab") as f:
        f.write(b"\x00tamper")
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "sha256 不符" in out,
          "T17b 改 payload → exit 1 + sha256 不符")
    shutil.rmtree(tmp, ignore_errors=True)

    # c. 改数据 + 同步改 manifest.files 对应 sha（不动 sign）→ sign 失配
    tmp = setup_case(clean_rows(10))
    zp = os.path.join(tmp, "inbox", DATE, "kline.ndjson.zst")
    with open(zp, "ab") as f:
        f.write(b"\x00tamper")
    mp = os.path.join(tmp, "inbox", DATE, "manifest.json")
    m = read_json(mp)
    m["files"]["kline.ndjson.zst"] = sha256_file(zp)  # 同步改对应 sha
    write_json(mp, m)  # 不重签 → sign 仍覆盖旧 files → 失配
    rc, out = run_script(tmp, "verify.py")
    check(rc == 1 and "sign 校验失败" in out,
          "T17c 改数据+同步改 manifest.files sha（不动 sign）→ exit 1 + sign 失配"
          "（sign 有消费者）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== T18 版本高拒（verify exit 2）==")
    tmp = setup_case(clean_rows(10))
    mp = os.path.join(tmp, "inbox", DATE, "manifest.json")
    m = read_json(mp)
    m["schema_version"] = SCHEMA_VERSION + 1
    write_json(mp, resign(m))  # 重签，确保版本判据独立于 sign 命中
    rc, out = run_script(tmp, "verify.py")
    check(rc == 2 and "版本不匹配" in out,
          "T18 schema_version 高于本地 → exit 2 + 版本不匹配")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== T19 并发锁（apply exit 2，零部分写入）==")
    tmp = setup_case(clean_rows(10))
    rc, vout = run_script(tmp, "verify.py")
    check(rc == 0, "T19 前置：合法包 verify exit 0")
    before = db_query(tmp, "SELECT COUNT(*) FROM daily_kline")[0][0]
    before_sa = db_query(tmp, "SELECT COUNT(*) FROM sync_applied")[0][0]
    holder = subprocess.Popen(
        [PY, "-c",
         "import sys, time; sys.path.insert(0, %r)\n"
         "from load import MarketLock\n"
         "with MarketLock(%r, timeout=5, owner='holder'):\n"
         "    print('held', flush=True)\n"
         "    time.sleep(60)\n" % (os.path.join(repo_root(), "scripts"), tmp)],
        stdout=subprocess.PIPE, text=True, env=base_env(tmp))
    try:
        holder.stdout.readline()  # 等 holder 真正拿到锁
        rc, out = run_script(tmp, "apply.py", extra={"LOCK_TIMEOUT_S": "2"})
        check(rc == 2 and "market.lock 超时" in out,
              "T19 锁被占 → apply exit 2 + 锁超时")
        after = db_query(tmp, "SELECT COUNT(*) FROM daily_kline")[0][0]
        after_sa = db_query(tmp, "SELECT COUNT(*) FROM sync_applied")[0][0]
        check(after == before, "T19 表行数与写前一致（零部分写入）")
        check(before_sa == 0 and after_sa == 0,
              "T19 sync_applied 空（未写应用标记）")
    finally:
        holder.kill()
        holder.wait()
    shutil.rmtree(tmp, ignore_errors=True)

    print("== T20 半包（verify exit 2，不进入 apply）==")
    # a. 删 manifest.files 列出的分片 → 缺文件
    tmp = setup_case(clean_rows(10))
    os.remove(os.path.join(tmp, "inbox", DATE, "kline.ndjson.zst"))
    rc, out = run_script(tmp, "verify.py")
    check(rc == 2 and "缺文件" in out, "T20a 删分片 → verify exit 2 + 缺文件")
    rc2, out2 = run_script(tmp, "apply.py")
    check(rc2 == 1 and "verify 未通过" in out2,
          "T20a apply 前置 verify 不过 → 拒收（不得进入应用）")
    shutil.rmtree(tmp, ignore_errors=True)

    # b. 删 checksums.txt → 缺 checksums.txt
    tmp = setup_case(clean_rows(10))
    os.remove(os.path.join(tmp, "inbox", DATE, "checksums.txt"))
    rc, out = run_script(tmp, "verify.py")
    check(rc == 2 and "缺 checksums.txt" in out,
          "T20b 删 checksums.txt → verify exit 2")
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
