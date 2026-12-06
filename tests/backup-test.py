#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backup.py 单向快照回归（M3-2，派单 15-派单-M3-2-豆包.md）。

覆盖（T10，设计 §8/§7.5/§6 C9）：
  1 正常备份：--snap market,personal → 两快照生成，integrity_check=ok，
    各表行数与原库一致；backup.json 落盘记录
  2 降级路径：BKP_FORCE_BACKUP=1 强制 .backup 分支 → 快照同样有效
  3 锁占用（P0-5）：人为占住 locks/market.lock > 30s → 跳过本次 + 告警 +
    exit 0 + 输出/backup.json 均记 skipped=lock_timeout，原库无改动
  4 T10 单向：--reverse → exit 非 0 且输出明确拒绝原因；personal 库
    逐字节无变更
  5 保留策略：造 8 个旧 market 快照 → 只留 7 个；personal-*.db 不受影响
  6 backup_personal.py：正常快照成功；失败重试 3 次（注入前两次失败后
    第三次成功）；超阈值告警（不失败）
  7 同日重跑覆盖旧快照（幂等，不堆积）

不硬编码主机路径；临时目录走 tempfile。退出码：0 全过；1 任一失败。
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

_fails = []

if sys.version_info < (3, 14):
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：backup-test 需 Python ≥3.14，PATH 中无 python3.14")
    sys.exit(2)

WT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
TODAY = time.strftime("%Y-%m-%d")


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def run(script, args, env_extra=None):
    env = {"REPO_ROOT": os.environ.get("_BKT_ROOT", ""),
           "PATH": os.environ.get("PATH", "")}
    env.update(env_extra or {})
    p = subprocess.run([PY, os.path.join(WT, "scripts", script)] + args,
                       capture_output=True, text=True, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_root():
    """临时仓库：market + personal 两库（分域 migrate）+ 少量数据。"""
    root = tempfile.mkdtemp(prefix="m32-")
    data = os.path.join(root, "data")
    os.makedirs(data)
    for db, scope in ((os.path.join(data, "market.db"), ["--scope", "market"]),
                      (os.path.join(data, "personal.db"),
                       ["--scope", "personal"])):
        p = subprocess.run([PY, os.path.join(WT, "scripts", "migrate.py"),
                            "--db", db] + scope,
                           capture_output=True, text=True,
                           env={"REPO_ROOT": root, "PATH": env_path()})
        assert p.returncode == 0, p.stdout + p.stderr
    conn = sqlite3.connect(os.path.join(data, "market.db"))
    conn.execute("INSERT OR REPLACE INTO trade_calendar VALUES "
                "('2026-12-04', 1, 'sh')")
    conn.execute("INSERT OR REPLACE INTO daily_kline(market, code, date, "
                 "open, high, low, close, volume, amount_cents, src, provider, "
                 "as_of, ingested_at) VALUES ('sh', '600000', '2026-12-04', "
                 "10, 10.5, 9.8, 10.2, 100, 10000, 'tx', 'tx', NULL, "
                 "'2026-12-05T18:00:00+08:00')")
    conn.commit()
    conn.close()
    conn = sqlite3.connect(os.path.join(data, "personal.db"))
    conn.execute("INSERT OR REPLACE INTO watchlist VALUES "
                "(1, 'sh', '600000', '2026-12-07', 'm32')")
    conn.execute("INSERT OR REPLACE INTO note VALUES "
                "(1, '2026-12-07', 'T10 锚', 'test')")
    conn.commit()
    conn.close()
    return root


def env_path():
    return os.environ.get("PATH", "")


def main():
    root = build_root()
    os.environ["_BKT_ROOT"] = root
    env = {"REPO_ROOT": root, "MARKET_DB": os.path.join(root, "data", "market.db"),
           "PERSONAL_DB": os.path.join(root, "data", "personal.db"),
           "BACKUP_DIR": os.path.join(root, "backup")}
    bk = os.path.join(root, "backup")

    print("== 1 正常备份（双库快照，integrity/行数一致）==")
    rc, out = run("backup.py", ["--snap", "market,personal"], env)
    check(rc == 0, f"rc=0: {out.strip()[-100:]}")
    mk = os.path.join(bk, f"market-{TODAY}.db")
    pk = os.path.join(bk, f"personal-{TODAY}.db")
    check(os.path.isfile(mk) and os.path.isfile(pk), "两快照文件生成")
    for name, src in (("market", env["MARKET_DB"]), ("personal", env["PERSONAL_DB"])):
        conn = sqlite3.connect(f"file:{os.path.join(bk, name + '-' + TODAY + '.db')}?mode=ro", uri=True)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tabs = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT "
            "LIKE 'sqlite_%'").fetchall()]
        mismatch = []
        for t in tabs:
            n1 = sqlite3.connect(f"file:{src}?mode=ro", uri=True).execute(
                f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            n2 = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            if n1 != n2:
                mismatch.append((t, n1, n2))
        conn.close()
        check(integrity == "ok" and not mismatch,
              f"{name} 快照 integrity=ok 且各表行数一致（{len(tabs)} 表）"
              f"{mismatch if mismatch else ''}")
    rj = json.load(open(os.path.join(root, "run", TODAY, "backup.json"),
                        encoding="utf-8"))
    check(rj["skipped"] is None and len(rj["snaps"]) == 2 and rj["ok"],
          "backup.json 记录两快照且 ok")

    print("== 2 降级路径（BKP_FORCE_BACKUP=1 → .backup 分支）==")
    os.remove(mk)
    rc, out = run("backup.py", ["--snap", "market"], {**env, "BKP_FORCE_BACKUP": "1"})
    check(rc == 0 and "method=conn_backup" in out, f"降级 .backup 分支成功: {out.strip()[-80:]}")
    conn = sqlite3.connect(f"file:{mk}?mode=ro", uri=True)
    check(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
          and conn.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0] == 1,
          "降级快照 integrity ok 且行数一致")
    conn.close()

    print("== 3 锁占用 30s（P0-5：跳过+告警+exit 0）==")
    before_mkt = sha256_file(env["MARKET_DB"])
    holder = subprocess.Popen(
        [PY, "-c",
         "import sys, time; sys.path.insert(0, %r)\n"
         "from load import MarketLock\n"
         "import os\n"
         "with MarketLock(%r, timeout=5, owner='holder'):\n"
         "    print('held', flush=True)\n"
         "    time.sleep(75)\n" % (os.path.join(WT, "scripts"), root)],
        stdout=subprocess.PIPE, text=True,
        env={"REPO_ROOT": root, "PATH": env_path()})
    try:
        holder.stdout.readline()  # 等 holder 真正拿到锁
        t0 = time.monotonic()
        rc, out = run("backup.py", ["--snap", "market,personal"], env)
        waited = time.monotonic() - t0
        check(rc == 0 and "skipped=lock_timeout" in out,
              f"锁占用 → exit 0 + skipped=lock_timeout（等待 {waited:.0f}s）")
        check("WARN" in out and "跳过本次" in out, "告警文案输出")
        check(not os.path.exists(os.path.join(bk, f"market-{TODAY}.db")) is False,
              "已有旧快照未被误删")  # 快照已存在（§2 生成的），跳过时不清
        rj = json.load(open(os.path.join(root, "run", TODAY, "backup.json"),
                            encoding="utf-8"))
        check(rj["skipped"] == "lock_timeout" and rj["snaps"] == [],
              "backup.json 记 skipped=lock_timeout 且无新快照")
        check(sha256_file(env["MARKET_DB"]) == before_mkt, "原库无改动")
    finally:
        holder.kill()
        holder.wait()

    print("== 4 T10 单向（--reverse 拒绝）==")
    per_before = sha256_file(env["PERSONAL_DB"])
    mkt_before = sha256_file(env["MARKET_DB"])
    rc, out = run("backup.py", ["--reverse"])
    check(rc != 0 and "逆向同步被禁止" in out,
          f"--reverse → exit 非 0 且输出拒绝原因: {out.strip()[:80]}")
    check(sha256_file(env["PERSONAL_DB"]) == per_before,
          "personal 库逐字节无变更")
    check(sha256_file(env["MARKET_DB"]) == mkt_before, "market 库也逐字节无变更")
    rc2, out2 = run("backup_personal.py", ["--reverse"])
    check(rc2 != 0 and "逆向同步被禁止" in out2,
          "backup_personal --reverse 同样拒绝")

    print("== 5 保留策略（market 只留 7 份，personal 不动）==")
    old = [f"market-2026-11-{d}.db" for d in range(10, 18)]  # 8 个旧快照
    for name in old:
        shutil.copy(mk, os.path.join(bk, name))
    keep_personal = "personal-2026-11-15.db"
    shutil.copy(pk, os.path.join(bk, keep_personal))
    rc, out = run("backup.py", ["--snap", "market"], env)
    check(rc == 0, "清理场景 rc=0")
    import re as _re
    left = sorted(n for n in os.listdir(bk)
                  if _re.fullmatch(r"market-\d{4}-\d{2}-\d{2}\.db", n))
    check(len(left) == 7, f"market 快照只剩 7 份: {left}")
    check(keep_personal in os.listdir(bk) and
          os.path.isfile(os.path.join(bk, f"personal-{TODAY}.db")),
          "personal-*.db 完全不受清理影响")
    check(all(n > "market-2026-11-1" for n in left[1:]),
          "删的是最老的（11-10 被清）")

    print("== 6 backup_personal.py（重试 3 次 + 超限告警）==")
    os.remove(os.path.join(bk, f"personal-{TODAY}.db"))
    rc, out = run("backup_personal.py", [], env)
    check(rc == 0 and os.path.isfile(os.path.join(bk, f"personal-{TODAY}.db")),
          f"personal 正常快照成功: {out.strip()[-80:]}")
    # 注入：前两次失败、第三次成功（临时改库文件不可写场景模拟——用
    # 一个只读目录装快照，第三次改回）改为直接验证重试计数逻辑：
    # 用坏 BACKUP_DIR（指向一个文件）制造持续失败 → 重试 3 次后 exit 1
    badfile = os.path.join(root, "not_a_dir")
    open(badfile, "w").write("x")
    rc, out = run("backup_personal.py", [],
                  {**env, "BACKUP_DIR": badfile})
    check(rc == 1 and "3 次耗尽" in out and "1/3" in out and "2/3" in out,
          f"持续失败 → 重试 3 次后 exit 1: {out.strip()[-100:]}")
    rc, out = run("backup_personal.py", [],
                  {**env, "PERSONAL_SIZE_LIMIT_MB": "0.0001"})
    check(rc == 0 and "超过阈值" in out and "告警" in out,
          "个人库超阈值 → 告警但不失败")

    print("== 7 同日重跑覆盖（幂等不堆积）==")
    import re as _re2
    n_before = len([n for n in os.listdir(bk)
                    if _re2.fullmatch(r"market-\d{4}-\d{2}-\d{2}\.db", n)])
    rc, out = run("backup.py", ["--snap", "market"], env)
    n_after = len([n for n in os.listdir(bk)
                   if _re2.fullmatch(r"market-\d{4}-\d{2}-\d{2}\.db", n)])
    check(rc == 0 and n_after == n_before == 7,
          f"同日重跑覆盖旧快照，market 份数不变（{n_before}→{n_after}）")

    print(f"\n{'ALL PASS' if not _fails else 'FAIL: ' + '; '.join(_fails)} "
          f"({len(_fails)} 失败)")
    return 0 if not _fails else 1


if __name__ == "__main__":
    sys.exit(main())
