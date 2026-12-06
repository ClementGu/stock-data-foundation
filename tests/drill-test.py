#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""drill.py 恢复演练回归（M3-3，设计 §8）。

覆盖：
  1 正常演练：快照 → 恢复副本 integrity=ok、行数/聚合差 0、passed=true、drill.json 落盘；
  2 副本被破坏（删一行）→ passed=false、row_count_delta≠0、exit 1、源库不受影响；
  3 演练拒绝覆盖源库（--out 指向源库同路径）→ exit 2；
  4 找不到快照 → exit 2。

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


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PY = sys.executable
DATE = "2026-12-04"
PREV = "2026-12-03"


def env_for(tmp, extra=None):
    env = {"REPO_ROOT": tmp, "MARKET_DB": os.path.join(tmp, "data", "market.db"),
           "PERSONAL_DB": os.path.join(tmp, "data", "personal.db"),
           "PATH": os.environ.get("PATH", "")}
    if extra:
        env.update(extra)
    return env


def run(tmp, script, extra=None, args=None):
    cmd = [PY, os.path.join(repo_root(), "scripts", script)] + (args or [])
    p = subprocess.run(cmd, capture_output=True, text=True, env=env_for(tmp, extra))
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def setup(tmp):
    db_dir = os.path.join(tmp, "data")
    os.makedirs(db_dir, exist_ok=True)
    p = subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"),
                        "--db", os.path.join(db_dir, "market.db")],
                       capture_output=True, text=True, env=env_for(tmp))
    assert p.returncode == 0, p.stdout + p.stderr
    conn = sqlite3.connect(os.path.join(db_dir, "market.db"))
    try:
        conn.executemany("INSERT OR REPLACE INTO trade_calendar "
                         "(date, is_trading_day, exchange) VALUES (?, ?, ?)",
                         [(PREV, 1, "sh"), (DATE, 1, "sh")])
        conn.executemany("INSERT OR REPLACE INTO daily_kline "
                         "(market, code, date, open, high, low, close, volume, "
                         " amount_cents, src, provider, as_of, ingested_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         [("sh", "6000%02d" % i, DATE, 10.0, 10.2, 9.8, 10.1,
                           100, 101000 + i, "tx", "tx", None,
                           "2026-12-04T18:00:00+08:00") for i in range(5)])
        conn.commit()
    finally:
        conn.close()


def main():
    print("== 1 正常演练 ==")
    tmp = tempfile.mkdtemp(prefix="drilltest-")
    setup(tmp)
    rc, out = run(tmp, "backup.py", extra={"BACKUP_DIR": os.path.join(tmp, "backup")},
                  args=["--snap", "market"])
    check(rc == 0, "前置：快照生成 exit 0（%s）" % out.strip().splitlines()[-1])
    rc, out = run(tmp, "drill.py", extra={"BACKUP_DIR": os.path.join(tmp, "backup")}, args=["--date", DATE])
    check(rc == 0, "正常演练 exit 0")
    dj = os.path.join(tmp, "run", DATE, "drill.json")
    check(os.path.isfile(dj), "drill.json 已落盘")
    d = json.load(open(dj, encoding="utf-8")) if os.path.isfile(dj) else {}
    check(d.get("integrity") == "ok", "integrity=ok")
    check(d.get("row_count_delta") == 0, "row_count_delta=0")
    check(d.get("key_agg_delta") == 0, "key_agg_delta=0")
    check(d.get("passed") is True, "passed=true")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 2 副本被破坏 → 演练失败 ==")
    tmp = tempfile.mkdtemp(prefix="drilltest-")
    setup(tmp)
    bdir = os.path.join(tmp, "backup")
    rc, _ = run(tmp, "backup.py", extra={"BACKUP_DIR": bdir}, args=["--snap", "market"])
    assert rc == 0
    import glob
    snaps = sorted(glob.glob(os.path.join(bdir, "market-*.db")))
    check(bool(snaps), "快照文件存在")
    snap = snaps[-1]
    conn = sqlite3.connect(snap)
    conn.execute("DELETE FROM daily_kline WHERE code = '600000'")
    conn.commit()
    conn.close()
    rc, out = run(tmp, "drill.py", extra={"BACKUP_DIR": bdir}, args=["--date", DATE])
    check(rc == 1, "破坏副本 → exit 1")
    d = json.load(open(os.path.join(tmp, "run", DATE, "drill.json"), encoding="utf-8"))
    check(d.get("passed") is False, "passed=false")
    check(d.get("row_count_delta") == 1, "row_count_delta=1")
    src_rows = sqlite3.connect(os.path.join(tmp, "data", "market.db")).execute(
        "SELECT COUNT(*) FROM daily_kline").fetchone()[0]
    check(src_rows == 5, "源库未被演练改动（仍 5 行）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 3 拒绝覆盖源库（--restore-to 指向业务库）==")
    tmp = tempfile.mkdtemp(prefix="drilltest-")
    setup(tmp)
    bdir = os.path.join(tmp, "backup")
    run(tmp, "backup.py", extra={"BACKUP_DIR": bdir}, args=["--snap", "market"])
    src = os.path.join(tmp, "data", "market.db")
    before = open(src, "rb").read()
    rc, out = run(tmp, "drill.py", extra={"BACKUP_DIR": bdir},
                  args=["--restore-to", src])
    check(rc == 2, "恢复目标==源库 → exit 2（真走到拒绝分支）")
    check("拒绝" in out, "输出含拒绝文案")
    check(open(src, "rb").read() == before, "源库逐字节未被覆盖")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 3b 历史快照 --compare none（只看可恢复性）==")
    tmp = tempfile.mkdtemp(prefix="drilltest-")
    setup(tmp)
    bdir = os.path.join(tmp, "backup")
    run(tmp, "backup.py", extra={"BACKUP_DIR": bdir}, args=["--snap", "market"])
    # 业务库前进一行，模拟"历史快照 vs 当前库"必然有差
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    conn.execute("INSERT OR REPLACE INTO daily_kline "
                 "(market, code, date, open, high, low, close, volume, amount_cents, "
                 " src, provider, as_of, ingested_at) VALUES "
                 "('sh','600099',?,10.0,10.2,9.8,10.1,100,101099,'tx','tx',NULL,"
                 "'2026-12-04T18:00:00+08:00')", (DATE,))
    conn.commit()
    conn.close()
    rc, out = run(tmp, "drill.py", extra={"BACKUP_DIR": bdir},
                  args=["--date", DATE, "--compare", "none"])
    check(rc == 0, "--compare none：行数有差仍 exit 0（integrity 决定）")
    d = json.load(open(os.path.join(tmp, "run", DATE, "drill.json"), encoding="utf-8"))
    check(d.get("integrity") == "ok" and d.get("compare") == "none", "drill.json 记 compare=none")
    check(d.get("row_count_delta") == 1, "delta 仅作信息记录（1）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 4 找不到快照 ==")
    tmp = tempfile.mkdtemp(prefix="drilltest-")
    setup(tmp)
    rc, out = run(tmp, "drill.py", extra={"BACKUP_DIR": os.path.join(tmp, "nope")})
    check(rc == 2, "无快照 → exit 2")
    shutil.rmtree(tmp, ignore_errors=True)

    if _fails:
        print("结果：FAIL %d 项" % len(_fails))
        for f in _fails:
            print("  - " + f)
        return 1
    print("结果：全过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
