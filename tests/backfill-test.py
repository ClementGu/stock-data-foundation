#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backfill-test.py — backfill_tdx.py 前缀白名单 + 路径契约回归（#47）。

用 migrate.py 在临时目录建库，不依赖生产库；构造 hsjday.zip 内嵌 .day 记录。

覆盖：
  1 两位前缀白名单运行时从 meta_symbol 取 DISTINCT——bj 899050/899601（指数）被拒
  2 bj 920xxx（真北交所正股）、sh 600000 / sz 000001 / sz 300750 / sh 688981 通过
  3 meta_symbol 空表 → exit 2（不得退化为全放行）
  4 is_stock 空串/短码不抛异常
  5 ROOT_DIR 走 REPO_ROOT 契约（本测试用 env 指定后仍能定位 locks 目录）
"""
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "scripts", "backfill_tdx.py")
MIGRATE = os.path.join(REPO, "scripts", "migrate.py")
REC = struct.Struct("<IIIIIfII")

ok = True


def chk(name, cond, detail=""):
    global ok
    ok = ok and bool(cond)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else ""))


def new_db():
    d = tempfile.mkdtemp(prefix="tdx-")
    db = os.path.join(d, "market.db")
    subprocess.run([sys.executable, MIGRATE, "--db", db], check=True, capture_output=True)
    return d, db


def seed_prefixes(db, rows):
    """向 meta_symbol 灌入正股行，让 DISTINCT 两位前缀覆盖目标集合。"""
    c = sqlite3.connect(db)
    for m, code in rows:
        c.execute("INSERT INTO meta_symbol(market,code,name,board,is_st,list_date)"
                  " VALUES(?,?,?,?,0,'2010-01-01')", (m, code, code, "main"))
    c.commit()
    c.close()


def rec(d=20261210, px=1000):
    return REC.pack(d, px, px + 100, px - 100, px, 1234.56, 1000, 0)


def make_zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for member, payload in files.items():
            zf.writestr(member, payload)


def run(zip_path, db_path, *extra, env=None):
    e = dict(os.environ)
    # 默认把锁隔离到 db 同目录（写模式持 locks/market.lock），不碰仓库 locks/
    e.setdefault("REPO_ROOT", os.path.dirname(os.path.abspath(db_path)))
    if env:
        e.update(env)
    p = subprocess.run([sys.executable, SCRIPT, "--zip", zip_path, "--db", db_path, *extra],
                       capture_output=True, text=True, env=e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def rows_by_code(db):
    c = sqlite3.connect(db)
    out = {r[0] + "." + r[1]: r for r in c.execute(
        "SELECT market, code FROM daily_kline")}
    c.close()
    return out


# ── 场景 1：两位前缀白名单，指数被拒、正股通过 ──
d1, db1 = new_db()
seed_prefixes(db1, [("sh", "600000"), ("sh", "688981"),
                    ("sz", "000001"), ("sz", "300750"),
                    ("bj", "920009")])
zip1 = os.path.join(d1, "h.zip")
make_zip(zip1, {
    "sh/lday/sh600000.day": rec(),
    "sz/lday/sz000001.day": rec(),
    "sz/lday/sz300750.day": rec(),
    "sh/lday/sh688981.day": rec(),
    "bj/lday/bj899050.day": rec(),   # 指数，必须拒
    "bj/lday/bj899601.day": rec(),   # 指数，必须拒
    "bj/lday/bj920009.day": rec(),   # 真北交所正股，必须过
})
rc, out = run(zip1, db1)
got = rows_by_code(db1)
chk("1 正股 sh/sz 全部入库", rc == 0 and all(k in got for k in
    ("sh.600000", "sz.000001", "sz.300750", "sh.688981")),
    f"rc={rc} 入库={sorted(got)}")
chk("1 bj 899050/899601 指数被拒（不在库）",
    "bj.899050" not in got and "bj.899601" not in got, str(got.get("bj.899050")))
chk("1 bj 920009 正股入库", "bj.920009" in got, str(got.get("bj.920009")))

# ── 场景 2：meta_symbol 空表 → exit 2，不退化为全放行 ──
d2, db2 = new_db()
zip2 = os.path.join(d2, "h.zip")
make_zip(zip2, {"sh/lday/sh600000.day": rec()})
rc, out = run(zip2, db2)
chk("2 meta_symbol 空 → exit 2 且不写库", rc == 2 and "meta_symbol" in out,
    f"rc={rc}")

# ── 场景 3：is_stock 空串/短码不抛异常（新签名需传 prefixes）──
sys.path.insert(0, os.path.join(REPO, "scripts"))
import backfill_tdx  # noqa: E402
pfx = {"bj": {"92"}, "sh": {"60", "68"}, "sz": {"00", "30"}}
try:
    r1 = backfill_tdx.is_stock("bj", "", pfx)
    r2 = backfill_tdx.is_stock("sh", "60000", pfx)
    r3 = backfill_tdx.is_stock("bj", "899050", pfx)      # 89 不在 bj 前缀
    r4 = backfill_tdx.is_stock("bj", "920009", pfx)      # 92 在
    ok3 = (r1 is False and r2 is False and r3 is False and r4 is True)
    detail = f"空={r1} 5位={r2} 指数={r3} 正股={r4}"
except Exception as e:  # noqa: BLE001
    ok3, detail = False, f"{type(e).__name__}: {e}"
chk("3 is_stock 空串/短码/指数/正股判定正确且不抛异常", ok3, detail)

# ── 场景 4：ROOT_DIR 走 REPO_ROOT 契约（锁路径跟随 env）──
d4, db4 = new_db()
seed_prefixes(db4, [("sh", "600000")])
zip4 = os.path.join(d4, "h.zip")
make_zip(zip4, {"sh/lday/sh600000.day": rec()})
fake_root = os.path.join(d4, "fake-root")
rc, out = run(zip4, db4, env={"REPO_ROOT": fake_root})
lock_fake = os.path.exists(os.path.join(fake_root, "locks", "market.lock"))
lock_default = os.path.exists(os.path.join(d4, "locks", "market.lock"))
chk("4 REPO_ROOT 使锁路径跟随（fake-root 有锁、默认目录无锁）",
    rc == 0 and lock_fake and not lock_default,
    f"rc={rc} fake锁={lock_fake} 默认锁={lock_default}")

# ── 场景 5（已知边界，非预期行为）：白名单信任 meta_symbol——若 meta 被污染混入
# 89 前缀，899050 会被放行；真正防线在 meta 写入端（seed_meta 只从 stock_basic L 写）。
# 本用例只记录此限制，不代表「899050 应当入库」。
d5, db5 = new_db()
seed_prefixes(db5, [("bj", "899001"), ("sh", "600000")])  # 模拟 meta 混入 89 前缀
zip5 = os.path.join(d5, "h.zip")
make_zip(zip5, {"bj/lday/bj899050.day": rec()})
rc, out = run(zip5, db5)
got5 = rows_by_code(db5)
chk("5 [已知边界] meta 被污染混入 89 前缀时 899050 被放行（防线在 meta 写入端）",
    rc == 0 and "bj.899050" in got5, f"rc={rc} 入库={sorted(got5)}")

# ── 场景 6：meta_symbol 缺表 → exit 2 ──
d6, db6 = new_db()
c = sqlite3.connect(db6)
c.execute("DROP TABLE IF EXISTS meta_symbol")
c.commit(); c.close()
zip6 = os.path.join(d6, "h.zip")
make_zip(zip6, {"sh/lday/sh600000.day": rec()})
rc, out = run(zip6, db6)
chk("6 meta_symbol 缺表 → exit 2", rc == 2 and "meta_symbol" in out, f"rc={rc}")

# ── 场景 7：只灌 bj 前缀 + zip 含 sh/sz/bj → sh/sz 缺前缀 → exit 2 且 0 行入库 ──
d7, db7 = new_db()
seed_prefixes(db7, [("bj", "920009")])  # 只灌 bj，sh/sz 无前缀白名单
zip7 = os.path.join(d7, "h.zip")
make_zip(zip7, {
    "sh/lday/sh600000.day": rec(),
    "sh/lday/sh688981.day": rec(),
    "sz/lday/sz000001.day": rec(),
    "bj/lday/bj920009.day": rec(),
})
rc, out = run(zip7, db7)
n7 = sqlite3.connect(db7).execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
chk("7 缺 sh/sz 前缀 → exit 2 且 0 行入库（不靠 bj 有 bar 报成功）",
    rc == 2 and n7 == 0 and "sh" in out and "sz" in out, f"rc={rc} 入库={n7}")

for d in (d1, d2, d4, d5, d6, d7):
    shutil.rmtree(d, ignore_errors=True)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAIL")
sys.exit(0 if ok else 1)
