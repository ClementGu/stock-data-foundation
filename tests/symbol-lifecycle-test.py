#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""symbol_registry 回归（#49 设计书 §4/§6）。

覆盖：
  T1 分类正确：listed/suspended/delisted/unknown × stock/bond/index（窗口内→listed；超窗口+在市→suspended；
     0008 已写 300114→302132：alias old→renamed、alias new 继承 bar→suspended）
  T2 v_universe_listed 只含 listed 正股（suspended 不进），排除非 stock
  T3 幂等：连跑两次行数不变、字段一致
  T4 清理：上一轮存在但本轮已不存在的品种会被删除（临时表保留集）
  T5 负例：缺 daily_kline → exit 2（环境不足，不静默建空表）
  T6 负例：无 bar 且无 meta 的品种不产生行（不会凭空造品种）
  T7 负例：daily_kline 为空 → exit 1，且绝不清理既有 registry 行
  T8 v_symbol_canon 多跳 alias 递归归一（a→b→c）；renamed 也作行输出（v6）+ head 唯一
  T9 事务性：写库失败整体回滚（不留半套 registry）
  T10 alias 成环 → 阻断重建；视图只保证可查询、行数有界（不承诺归一正确）
  T11 日历不足 → 有 bar 记 unknown（不进 universe）且必须告警；零 bar 仍 unknown
  T12 alias old 端无 meta 无 bar → 仍保留 renamed（防删 bar 后映射丢失）
  T13 dry-run 只读，不写 registry
  T14 单跳 300114→302132：canon 折叠（旧码→新码）+ head 全局 0 重复
  T15 保留集锁住（300114/899050 重建后仍在）+ daily_kline 全文零 DELETE
  T16 alias new 端目标无 bar/meta → 仍留一行 unknown（0008 防断链，E）
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATE = os.path.join(REPO, "scripts", "migrate.py")
BUILD = os.path.join(REPO, "scripts", "build_registry.py")

ok = True


def chk(name, cond, detail=""):
    global ok
    ok = ok and bool(cond)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else ""))


def new_db():
    d = tempfile.mkdtemp(prefix="reg-")
    db = os.path.join(d, "market.db")
    subprocess.run([sys.executable, MIGRATE, "--db", db], check=True, capture_output=True)
    return d, db


def seed(db):
    c = sqlite3.connect(db)
    mk = lambda m, code, name, board: c.execute(
        "INSERT INTO meta_symbol(market,code,name,board,is_st,list_date)"
        " VALUES(?,?,?,?,0,'2010-01-01')", (m, code, name, board))
    mk("sh", "600000", "浦发银行", "main")
    mk("sz", "302132", "中航成飞", "gem")
    mk("sz", "300114", "中航电测", "gem")
    mk("sz", "301234", "零bar测试", "gem")
    mk("bj", "920305", "北交退市", "bse")

    def bar(m, code, d, px=10.0):
        c.execute(
            "INSERT INTO daily_kline(market,code,date,open,high,low,close,volume,"
            "amount_cents,src,provider,as_of,ingested_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,'tdx','tdx','2026-12-10','2026-12-10T22:00:00+08:00')",
            (m, code, d, px, px, px, px, 1000, 100000))

    for d in ("2026-12-08", "2026-12-09", "2026-12-10"):
        bar("sh", "600000", d)
    bar("sz", "300114", "2025-02-14")
    bar("bj", "920305", "2024-01-02")
    bar("bj", "899050", "2026-12-10", 821.2)
    bar("bj", "821014", "2026-11-18", 10110.2)
    bar("sh", "600001", "2019-05-06")
    bar("sh", "600002", "2026-11-30")
    for i in range(20):
        c.execute("INSERT INTO trade_calendar(date,is_trading_day,exchange)"
                  " VALUES(?,1,'sh')", ("2026-11-%02d" % (10 + i),))
    c.commit()
    c.close()


def run_build(db, *extra):
    p = subprocess.run([sys.executable, BUILD, "--db", db, *extra],
                       capture_output=True, text=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def registry(db):
    c = sqlite3.connect(db)
    rows = {r[0] + "." + r[1]: r for r in c.execute(
        "SELECT market,code,status,kind,last_seen,provenance FROM symbol_registry")}
    c.close()
    return rows


# ── T1/T2/T3：分类 + universe + 幂等 ──
d1, db1 = new_db()
seed(db1)
rc, out = run_build(db1)
chk("T1 首次构建 exit 0", rc == 0, "rc=%d" % rc)
reg = registry(db1)
chk("T1 在市正股 listed/stock", reg.get("sh.600000", [None] * 6)[2:4] == ("listed", "stock"), str(reg.get("sh.600000")))
chk("T1 alias new 端继承 old 端 bar → suspended（302132）",
    reg.get("sz.302132", [None] * 6)[2:4] == ("suspended", "stock")
    and reg.get("sz.302132", [None] * 6)[4] == "2025-02-14", str(reg.get("sz.302132")))
chk("T1 零 bar 未裁定 unknown（301234）", reg.get("sz.301234", [None] * 6)[2:4] == ("unknown", "stock"), str(reg.get("sz.301234")))
chk("T1 超窗口停更+在市 → suspended", reg.get("bj.920305", [None] * 6)[2:4] == ("suspended", "stock"), str(reg.get("bj.920305")))
chk("T1 无 meta 退市股仍登记 tdx", reg.get("sh.600001", [None] * 6)[2:4] == ("delisted", "stock")
    and reg.get("sh.600001")[5] == "tdx", str(reg.get("sh.600001")))
chk("T1 指数 kinds=index", reg.get("bj.899050", [None] * 6)[3] == "index", str(reg.get("bj.899050")))
chk("T1 债券 kinds=bond", reg.get("bj.821014", [None] * 6)[3] == "bond", str(reg.get("bj.821014")))
chk("T1 窗口内停牌记 listed（不判 suspended）", reg.get("sh.600002", [None] * 6)[2] == "listed", str(reg.get("sh.600002")))
chk("T1 alias old 端 → renamed（300114）", reg.get("sz.300114", [None] * 6)[2] == "renamed", str(reg.get("sz.300114")))

c = sqlite3.connect(db1)
uni = sorted(c.execute("SELECT market,code,kind FROM v_universe_listed").fetchall())
c.close()
chk("T2 universe = listed 正股（suspended 不进），排除指数/债券/退市",
    uni == [("sh", "600000", "stock"), ("sh", "600002", "stock")], str(uni))
uni_codes = {(m, c) for m, c, _ in uni}
chk("T2 renamed/suspended 不进 universe（300114/302132/920305）",
    ("sz", "300114") not in uni_codes and ("sz", "302132") not in uni_codes
    and ("bj", "920305") not in uni_codes, str(uni))

n1 = len(reg)
rc, _ = run_build(db1)
reg2 = registry(db1)
chk("T3 二次跑幂等（行数与状态不变）", rc == 0 and len(reg2) == n1
    and reg2["sh.600000"][2:4] == ("listed", "stock"), "n=%d->%d" % (n1, len(reg2)))

# ── T4：清理已消失的品种 ──
c = sqlite3.connect(db1)
c.execute("INSERT INTO symbol_registry VALUES"
          " ('sz','999999','幽灵','main','listed','stock',NULL,NULL,'tushare','2026-01-01T00:00:00+08:00')")
c.commit()
c.close()
rc4, _ = run_build(db1)
chk("T4 已不存在品种被清理", rc4 == 0 and "sz.999999" not in registry(db1),
    "rc=%d n=%d" % (rc4, len(registry(db1))))

# ── T5：缺表 → exit 2 ──
d5 = tempfile.mkdtemp(prefix="reg5-")
db5 = os.path.join(d5, "market.db")
c = sqlite3.connect(db5)
c.execute("CREATE TABLE meta_symbol(market TEXT, code TEXT, name TEXT, board TEXT, is_st INT, list_date TEXT)")
c.commit()
c.close()
rc, out = run_build(db5)
chk("T5 缺 daily_kline → exit 2", rc == 2 and "环境不足" in out, "rc=%d" % rc)

# ── T6：既不 in meta 也无 bar 的代码不产生行 ──
chk("T6 不凭空造品种", all(k.split(".")[1] != "123456" for k in reg2))

# ── T7：daily_kline 为空 → exit 1，绝不清理既有行 ──
d7, db7 = new_db()
c = sqlite3.connect(db7)
c.execute("INSERT INTO meta_symbol(market,code,name,board,is_st,list_date)"
          " VALUES('sh','600000','浦发银行','main',0,'2010-01-01')")
c.execute("INSERT INTO symbol_registry VALUES"
          " ('sh','600000','浦发银行','main','listed','stock',NULL,'2026-12-10','tushare+tdx','2026-01-01T00:00:00+08:00')")
c.commit()
c.close()
rc, out = run_build(db7)
chk("T7 daily_kline 空 → exit 1", rc == 1 and "daily_kline 为空" in out, "rc=%d" % rc)
chk("T7 空库不清空既有 registry", "sh.600000" in registry(db7), str(len(registry(db7))))

# ── T8：多跳 alias 递归归一 a→b→c ──
c = sqlite3.connect(db1)
for om, oc, nm, nc in (("sz", "300114", "sz", "302132"), ("sz", "302132", "sh", "600000")):
    c.execute("INSERT OR IGNORE INTO symbol_alias(old_market,old_code,new_market,new_code,"
              "effective_from,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?)",
              (om, oc, nm, nc, "2025-02-17", "code_change", "exchange",
               "2026-12-12T10:00:00+08:00"))
c.commit()
c.close()
run_build(db1)
c = sqlite3.connect(db1)
canon = dict(((m, k), (cm, ck)) for m, k, cm, ck in c.execute(
    "SELECT market,code,canon_market,canon_code FROM v_symbol_canon"))
c.close()
chk("T8 两跳归一 300114→600000", canon.get(("sz", "300114")) == ("sh", "600000"), str(canon.get(("sz", "300114"))))
chk("T8 中间跳 renamed 且进 canon（v6 删 status<>renamed）",
    ("sz", "302132") in canon and canon.get(("sz", "302132")) == ("sh", "600000")
    and registry(db1)["sz.302132"][2] == "renamed",
    str(canon.get(("sz", "302132"))))
chk("T8 无 alias 品种 canon=自身", canon.get(("sh", "600000")) == ("sh", "600000"), str(canon.get(("sh", "600000"))))

c = sqlite3.connect(db1)
dup8 = c.execute("SELECT canon_market, canon_code FROM v_symbol_canon_head"
                 " GROUP BY canon_market, canon_code HAVING COUNT(*) > 1").fetchall()
head8 = {(m, k) for m, k in c.execute("SELECT market, code FROM v_symbol_canon_head")}
c.close()
chk("T8 head 按 canon_code 唯一（0 重复）", dup8 == [], str(dup8))
chk("T8 head 折叠链只留末端（300114/302132 不重复出现）",
    ("sz", "300114") not in head8 and ("sz", "302132") not in head8
    and ("sh", "600000") in head8, str(sorted(head8)))

# ── T9：写库失败整体回滚 ──
d9, db9 = new_db()
seed(db9)
run_build(db9)
before = registry(db9)
c = sqlite3.connect(db9)
c.execute("CREATE TRIGGER boom BEFORE INSERT ON symbol_registry"
          " BEGIN SELECT RAISE(ABORT, 'boom'); END")
c.commit()
c.close()
rc, out = run_build(db9, )
chk("T9 写入被拒 → exit 1", rc == 1 and "已回滚" in out, "rc=%d" % rc)
chk("T9 回滚后 registry 与失败前一致", registry(db9) == before, "n=%d" % len(registry(db9)))

# ── T10：alias 成环 → 阻断重建；视图不死循环且 canon 确定 ──
d10, db10 = new_db()
seed(db10)
rc, _ = run_build(db10)          # 先无 alias 建一次，registry 落地
chk("T10 成环前基线构建成功", rc == 0, "rc=%d" % rc)
c = sqlite3.connect(db10)
for om, oc, nm, nc in (("sz", "300114", "sz", "302132"),
                       ("sz", "302132", "sh", "600000"),
                       ("sh", "600000", "sz", "300114")):
    c.execute("INSERT OR IGNORE INTO symbol_alias(old_market,old_code,new_market,new_code,"
              "effective_from,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?)",
              (om, oc, nm, nc, "2025-02-17", "other", "test", "2026-12-12T10:00:00+08:00"))
c.commit()
c.close()
rc, out = run_build(db10)
chk("T10 alias 成环 → exit 1 且标注环", rc == 1 and "环" in out, "rc=%d" % rc)
p10 = subprocess.run([sys.executable, "-c",
    "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);"
    "r=c.execute('SELECT market,code,canon_market,canon_code FROM v_symbol_canon').fetchall();"
    "print(len(r))", db10], capture_output=True, text=True, timeout=30)
n_rows = int((p10.stdout or "0").strip() or 0)
chk("T10 成环时视图不死循环且行数有限", p10.returncode == 0 and 0 < n_rows < 200,
    "rc=%d rows=%d" % (p10.returncode, n_rows))
# 环是坏数据，视图不承诺归一结果正确；只验证「可查询、不报错、行数有界」，不固化具体 canon 值

# ── T11：日历不足 → 有 bar 记 unknown（不进 universe）且告警；零 bar 仍 unknown ──
d11, db11 = new_db()
c = sqlite3.connect(db11)
c.execute("INSERT INTO meta_symbol(market,code,name,board,is_st,list_date)"
          " VALUES('sz','302132','中航成飞','gem',0,'2010-01-01')")
c.execute("INSERT INTO daily_kline(market,code,date,open,high,low,close,volume,"
          "amount_cents,src,provider,as_of,ingested_at)"
          " VALUES('sh','600000','2026-12-10',10,10,10,10,1000,100000,"
          "'tdx','tdx','2026-12-10','2026-12-10T22:00:00+08:00')")
c.execute("INSERT INTO daily_kline(market,code,date,open,high,low,close,volume,"
          "amount_cents,src,provider,as_of,ingested_at)"
          " VALUES('sh','600001','2026-11-01',10,10,10,10,1000,100000,"
          "'tdx','tdx','2026-12-10','2026-12-10T22:00:00+08:00')")
c.commit()
c.close()
rc, out = run_build(db11)
r11 = registry(db11)
chk("T11 日历不足 → 有 bar 记 unknown（不冒充在市停牌）", rc == 0
    and r11.get("sh.600001", [None] * 6)[2] == "unknown", str(r11.get("sh.600001")))
c11 = sqlite3.connect(db11)
uni11 = c11.execute("SELECT market,code FROM v_universe_listed").fetchall()
c11.close()
chk("T11 日历不足时 universe 只剩当日有 bar 的品种",
    uni11 == [("sh", "600000")], str(uni11))
chk("T11 零 bar 有 meta 仍 unknown（不伪装在市）",
    r11.get("sz.302132", [None] * 6)[2] == "unknown", str(r11.get("sz.302132")))
chk("T11 告警必须出现", "停牌窗口无法判定" in out, out[-120:].replace("\n", " "))

# ── T12：alias old 端无 meta 无 bar → 仍保留一行 renamed（防 PR-B 删 bar 后丢映射）──
d12, db12 = new_db()
seed(db12)
c = sqlite3.connect(db12)
c.execute("INSERT OR IGNORE INTO symbol_alias(old_market,old_code,new_market,new_code,"
          "effective_from,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?)",
          ("sz", "300999", "sh", "600000", "2025-02-17", "code_change", "test",
           "2026-12-14T10:00:00+08:00"))
c.commit()
c.close()
rc, _ = run_build(db12)
r12 = registry(db12)
chk("T12 old 端无 bar 无 meta 仍保留 renamed", rc == 0
    and r12.get("sz.300999", [None] * 6)[2] == "renamed"
    and r12.get("sz.300999", [None] * 6)[5] == "alias", str(r12.get("sz.300999")))
chk("T12 new 端正常 listed", r12.get("sh.600000", [None] * 6)[2] == "listed", str(r12.get("sh.600000")))

# ── T13：dry-run 只读，不写 registry ──
d13, db13 = new_db()
seed(db13)
run_build(db13)
n13 = len(registry(db13))
rc, out = run_build(db13, "--dry-run")
chk("T13 dry-run 返回 0 且提示未写库", rc == 0 and "[dry-run] 未写库" in out, "rc=%d" % rc)
chk("T13 dry-run 不改变 registry", len(registry(db13)) == n13, "n=%d" % len(registry(db13)))

# ── T14：单跳 300114→302132（真实映射），canon 折叠 + head 唯一（openclaw 裁定）──
d14, db14 = new_db()
seed(db14)
c = sqlite3.connect(db14)
c.execute("INSERT OR IGNORE INTO symbol_alias(old_market,old_code,new_market,new_code,"
          "effective_from,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?)",
          ("sz", "300114", "sz", "302132", "2025-02-17", "code_change", "exchange",
           "2026-12-12T10:00:00+08:00"))
c.commit()
c.close()
rc, out = run_build(db14)
chk("T14 单跳重建 exit 0", rc == 0, "rc=%d" % rc)
r14 = registry(db14)
chk("T14 old 端 300114 → renamed", r14.get("sz.300114", [None] * 6)[2] == "renamed", str(r14.get("sz.300114")))
chk("T14 new 端 302132 继承 old 端 bar → suspended",
    r14.get("sz.302132", [None] * 6)[2] == "suspended"
    and r14.get("sz.302132", [None] * 6)[4] == "2025-02-14", str(r14.get("sz.302132")))
c = sqlite3.connect(db14)
q_old = c.execute("SELECT canon_market, canon_code FROM v_symbol_canon"
                  " WHERE market='sz' AND code='300114'").fetchall()
q_new = c.execute("SELECT canon_market, canon_code FROM v_symbol_canon"
                  " WHERE market='sz' AND code='302132'").fetchall()
dup14 = c.execute("SELECT canon_market, canon_code FROM v_symbol_canon_head"
                  " GROUP BY canon_market, canon_code HAVING COUNT(*) > 1").fetchall()
c.close()
chk("T14 查 300114 → 1 行 canon=302132", q_old == [("sz", "302132")], str(q_old))
chk("T14 查 302132 → 1 行 canon=302132", q_new == [("sz", "302132")], str(q_new))
chk("T14 head 全局 0 重复", dup14 == [], str(dup14))

# ── T15：保留集锁住（300114/899050 重建后仍在）+ daily_kline 零 DELETE ──
d15, db15 = new_db()
seed(db15)
c = sqlite3.connect(db15)
c.execute("INSERT OR IGNORE INTO symbol_alias(old_market,old_code,new_market,new_code,"
          "effective_from,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?)",
          ("sz", "300114", "sz", "302132", "2025-02-17", "code_change", "exchange",
           "2026-12-12T10:00:00+08:00"))
c.commit()
kline_before = c.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
c.close()
rc, _ = run_build(db15)
c = sqlite3.connect(db15)
kline_after = c.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
c.close()
r15 = registry(db15)
chk("T15 重建后 300114 仍在 registry（renamed，锁保留集）",
    r15.get("sz.300114", [None] * 6)[2] == "renamed", str(r15.get("sz.300114")))
chk("T15 重建后 899050 仍在 registry（347 差集指数代表）",
    "bj.899050" in r15, str(sorted(r15.keys())))
chk("T15 daily_kline 全文零 DELETE（build 前后行数不变）",
    kline_before == kline_after, "%d->%d" % (kline_before, kline_after))

# ── T16：alias new 端目标无 bar/meta → 仍留一行 unknown（E：0008 防断链）──
d16, db16 = new_db()
c = sqlite3.connect(db16)
c.execute("INSERT INTO daily_kline(market,code,date,open,high,low,close,volume,"
          "amount_cents,src,provider,as_of,ingested_at)"
          " VALUES('sh','600000','2026-12-10',10,10,10,10,1000,100000,"
          "'tdx','tdx','2026-12-10','2026-12-10T22:00:00+08:00')")
for i in range(20):
    c.execute("INSERT INTO trade_calendar(date,is_trading_day,exchange)"
              " VALUES(?,1,'sh')", ("2026-11-%02d" % (10 + i),))
c.execute("INSERT OR IGNORE INTO symbol_alias(old_market,old_code,new_market,new_code,"
          "effective_from,reason,source,created_at) VALUES(?,?,?,?,?,?,?,?)",
          ("sz", "300114", "sz", "302132", "2025-02-17", "code_change", "test",
           "2026-12-14T10:00:00+08:00"))
c.commit()
c.close()
rc, out = run_build(db16)
r16 = registry(db16)
chk("T16 alias 目标无 bar/meta → build rc=0", rc == 0,
    "rc=%d %s" % (rc, out[-120:].replace("\n", " ")))
chk("T16 302132 行存在且 unknown（fail-closed，不进 universe）",
    r16.get("sz.302132", [None] * 6)[2] == "unknown", str(r16.get("sz.302132")))
chk("T16 300114 old 端仍 renamed",
    r16.get("sz.300114", [None] * 6)[2] == "renamed", str(r16.get("sz.300114")))

for d in (d1, d5, d7, d9, d10, d11, d12, d13, d14, d15, d16):
    shutil.rmtree(d, ignore_errors=True)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAIL")
sys.exit(0 if ok else 1)
