#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""migrate.py 回归：历史跟 DB 走 + 重放安全 + 漂移/损坏 fail-closed + 派生表约束。

覆盖（M1-4 前置，含 0002_derived / 0005_sync_applied / 0006_symbol_lifecycle /
      0007_symbol_status_audit / 0008_symbol_alias_seed）：
  1 新库 → 应用 0001/0002/0004/0005/0006/0007/0008（共 7 个）：daily_kline 表 + v_daily_kline 视图 +
    factor/factor_version/adj_price/trade_calendar/meta_symbol/sync_applied +
    symbol_registry/symbol_alias/symbol_tag/source_coverage/symbol_status_audit 全建出，
    symbol_alias 落 300114→302132 种子（0008），_schema_history=[1,2,4,5,6,7,8]
  2 meta_symbol：board CHECK(main/gem/star/bse) 生效（非法值拒）+ is_st 默认 0（§4 R-3b/M4）
  3 trade_calendar：is_trading_day IN(0,1) 与 exchange IN(sh/sz/bj) CHECK 生效
  4 sync_applied：同 manifest_sha 重复 INSERT OR REPLACE → 仍 1 行（§3.4 幂等）
  5 同库重跑 → 应用 0 个、_schema_history 仍 [1,2,4,5,6,7,8]、exit=0（用例 2-4 仅写数据不改 schema）
  6 迁移外改库（加表）→ 再跑 exit≠0（漂移检测）
  7 篡改 _schema_history 最大 seq 记录 → 再跑 exit≠0（损坏检测）
  7.5 symbol_status_audit reason CHECK 两源（authoritative_halt/stale_ge_20d）生效
不硬编码主机路径；临时库走 tempfile。退出码：0 全过；1 任一失败。
"""
import os
import sqlite3
import subprocess
import sys
import tempfile

RC_OK, RC_FAIL = 0, 1
_fails = []


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_migrate(db):
    mig = os.path.join(repo_root(), "scripts", "migrate.py")
    p = subprocess.run([sys.executable, mig, "--db", db],
                       capture_output=True, text=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def new_tmp_db():
    fd, p = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(p)  # 让 migrate 建全新库
    return p


def db_objects(db):
    c = sqlite3.connect(db)
    try:
        kinds = {n: t for (t, n) in c.execute("SELECT type, name FROM sqlite_master").fetchall()}
        seqs = sorted(int(s) for (s,) in c.execute("SELECT seq FROM _schema_history"))
    finally:
        c.close()
    return kinds, seqs


def expect_integrity(conn, sql, params, label):
    """执行一条应被 CHECK/约束拒绝的 INSERT；被拒→通过。"""
    try:
        conn.execute(sql, params)
        conn.rollback()
        check(False, label + "（应被拒却成功了）")
    except sqlite3.IntegrityError:
        check(True, label)


def main():
    if sys.version_info < (3, 9):
        print("环境不足：需 Python>=3.9")
        print("结果：环境不足")
        return 2

    EXPECT = [1, 2, 4, 5, 6, 7, 8]
    DERIVED = ["factor", "factor_version", "adj_price", "trade_calendar", "meta_symbol"]

    print("== 1 新库应用 0001/0002/0004/0005/0006/0007/0008（共 7 个）==")
    db = new_tmp_db()
    rc, out = run_migrate(db)
    check(rc == 0, "首次 migrate exit=0（rc=%d）" % rc)
    check("应用 7 个" in out, "本轮应用 7 个迁移（输出：%s）" % out.strip().splitlines()[-1])
    kinds, seqs = db_objects(db)
    check(kinds.get("daily_kline") == "table", "daily_kline 表已建")
    check(kinds.get("v_daily_kline") == "view", "v_daily_kline 视图已建（0004）")
    check(kinds.get("_schema_history") == "table", "_schema_history 表已建（记录跟 DB 走）")
    for t in DERIVED:
        check(kinds.get(t) == "table", "派生表已建：%s（0002）" % t)
    check(kinds.get("sync_applied") == "table", "sync_applied 表已建（0005）")
    check(kinds.get("idx_sync_applied_date") == "index", "sync_applied date 断点索引已建（0005）")
    check(kinds.get("symbol_registry") == "table", "symbol_registry 表已建（0006）")
    check(kinds.get("v_universe_listed") == "view", "v_universe_listed 视图已建（0006）")
    check(kinds.get("symbol_status_audit") == "table", "symbol_status_audit 表已建（0007）")
    check(kinds.get("idx_status_audit_as_of") == "index", "symbol_status_audit 快照索引已建（0007）")
    check(seqs == EXPECT, "本库已记录 seq=%s（实得 %s）" % (EXPECT, seqs))

    print("== 1.5 symbol_status_audit reason CHECK（0007 两源）==")
    c = sqlite3.connect(db)
    try:
        c.execute("INSERT INTO symbol_status_audit(market,code,status,kind,reason,since,last_checked,as_of) "
                  "VALUES('sz','000001','suspended','stock','stale_ge_20d','2026-11-01','2026-12-10','2026-12-10')")
        c.commit()
        check(True, "合法 reason=stale_ge_20d 入表")
        expect_integrity(c, "INSERT INTO symbol_status_audit(market,code,status,kind,reason,as_of) "
                         "VALUES('sz','000002','suspended','stock','bad_reason','2026-12-10')", (),
                         "非法 reason=bad_reason 被 CHECK 拒")
    finally:
        c.close()

    print("== 1.6 symbol_alias 种子（0008：300114→302132 code_change）==")
    c = sqlite3.connect(db)
    try:
        row = c.execute("SELECT old_market, old_code, new_market, new_code, reason "
                        "FROM symbol_alias WHERE old_market='sz' AND old_code='300114'").fetchone()
        check(row == ("sz", "300114", "sz", "302132", "code_change"),
              "0008 写入 alias sz.300114→sz.302132 reason=code_change（实得 %s）" % (row,))
        n_alias = c.execute("SELECT COUNT(*) FROM symbol_alias").fetchone()[0]
        check(n_alias == 1, "symbol_alias 首次应用后恰 1 行（实得 %d）" % n_alias)
    finally:
        c.close()

    print("== 2 meta_symbol board CHECK + is_st 默认（§4 R-3b/M4）==")
    c = sqlite3.connect(db)
    try:
        c.execute("INSERT INTO meta_symbol(market,code,name,board) VALUES('sh','600000','浦发','main')")
        row = c.execute("SELECT is_st FROM meta_symbol WHERE code='600000'").fetchone()
        check(row is not None and row[0] == 0, "合法 board=main 入表 + is_st 默认 0（实得 %s）" % (row[0] if row else None))
        for b in ("gem", "star", "bse"):
            c.execute("INSERT INTO meta_symbol(market,code,board) VALUES('sz','0000%s','%s')" % (b[:2].ljust(3, '0'), b))
        check(True, "gem/star/bse 均入表（枚举四值可写）")
        expect_integrity(c, "INSERT INTO meta_symbol(market,code,board) VALUES('sh','600099','nasdaq')",
                         (), "非法 board=nasdaq 被 CHECK 拒")
        c.commit()
    except sqlite3.IntegrityError as e:
        check(False, "meta_symbol 合法值不应报错，却抛：%s" % e)
        c.rollback()
    finally:
        c.close()

    print("== 3 trade_calendar CHECK 生效 ==")
    c = sqlite3.connect(db)
    try:
        c.execute("INSERT INTO trade_calendar(date,is_trading_day,exchange) VALUES('2026-12-04',1,'sh')")
        c.commit()
        check(True, "is_trading_day=1 / exchange=sh 入表")
        expect_integrity(c, "INSERT INTO trade_calendar VALUES('2026-12-05',2,'sh')", (), "is_trading_day=2 被 CHECK 拒")
        expect_integrity(c, "INSERT INTO trade_calendar VALUES('2026-12-06',1,'xx')", (), "exchange=xx 被 CHECK 拒")
    except sqlite3.IntegrityError as e:
        check(False, "trade_calendar 合法值不应报错，却抛：%s" % e)
        c.rollback()
    finally:
        c.close()

    print("== 4 sync_applied 幂等（§3.4 同 manifest_sha 跳过）==")
    c = sqlite3.connect(db)
    try:
        c.execute("INSERT OR REPLACE INTO sync_applied VALUES('sha-AAA','2026-12-04','h1','t1')")
        c.execute("INSERT OR REPLACE INTO sync_applied VALUES('sha-AAA','2026-12-04','h2','t2')")
        c.commit()
        n = c.execute("SELECT COUNT(*) FROM sync_applied WHERE manifest_sha='sha-AAA'").fetchone()[0]
        check(n == 1, "同 manifest_sha 重复 OR REPLACE 仍 1 行（实得 %d）" % n)
        cur = c.execute("SELECT schema_hash FROM sync_applied WHERE manifest_sha='sha-AAA'").fetchone()
        check(cur and cur[0] == "h2", "OR REPLACE 覆盖为新值（schema_hash=%s）" % (cur[0] if cur else None))
    finally:
        c.close()

    print("== 5 同库重放（幂等，不重复；2-4 仅写数据未改 schema）==")
    rc2, out2 = run_migrate(db)
    kinds2, seqs2 = db_objects(db)
    check(rc2 == 0, "重放 exit=0（rc=%d）" % rc2)
    check("应用 0 个" in out2, "重放本轮应用 0 个迁移")
    check(seqs2 == EXPECT, "重放后 _schema_history 仍 %s（未重复）" % EXPECT)
    c = sqlite3.connect(db)
    n_alias2 = c.execute("SELECT COUNT(*) FROM symbol_alias").fetchone()[0]
    c.close()
    check(n_alias2 == 1, "重放后 symbol_alias 仍 1 行（0008 幂等不重复，实得 %d）" % n_alias2)

    print("== 6 迁移外改库 → 漂移 fail-closed ==")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE IF NOT EXISTS __probe_drift (x)")
    c.commit()
    c.close()
    rc3, out3 = run_migrate(db)
    check(rc3 != 0, "漂移检测：迁移外加表后 exit≠0（rc=%d）" % rc3)
    check("DRIFT" in out3 or "漂移" in out3 or "损坏" in out3, "输出标注漂移/损坏")
    c = sqlite3.connect(db)
    c.execute("DROP TABLE IF EXISTS __probe_drift")
    c.commit()
    c.close()

    print("== 7 篡改最大 seq 记录 → 损坏 fail-closed ==")
    rc_ok, _ = run_migrate(db)
    check(rc_ok == 0, "复原后无漂移，exit=0（rc=%d）" % rc_ok)
    c = sqlite3.connect(db)
    max_seq = max(EXPECT)  # migrate.py 漂移检测只比对最大 seq 的记录
    c.execute("UPDATE _schema_history SET schema_hash='deadbeef' WHERE seq=?", (max_seq,))
    c.commit()
    c.close()
    rc4, out4 = run_migrate(db)
    check(rc4 != 0, "篡改 seq=%d 记录后 exit≠0（rc=%d）" % (max_seq, rc4))

    try:
        os.remove(db)
    except OSError:
        pass

    if _fails:
        print("结果：FAIL %d 项" % len(_fails))
        for f in _fails:
            print("  - " + f)
        return RC_FAIL
    print("结果：全过")
    return RC_OK


if __name__ == "__main__":
    sys.exit(main())
