#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""migrate.py 回归：历史跟 DB 走 + 重放安全 + 漂移/损坏 fail-closed。

覆盖（对应 openclaw P1）：
  1 新库 → 应用 0001/0004，daily_kline 表与 v_daily_kline 视图都建出，_schema_history={1,4}
  2 同库重跑 → 应用 0 个、_schema_history 仍 2 行、exit=0
  3 迁移外改库（加表）→ 再跑 exit≠0（漂移检测）
  4 篡改 _schema_history 记录 → 再跑 exit≠0（损坏检测）
不硬编码主机路径；临时库走 tempfile。退出码：0 全过；1 任一失败。
"""
import os
import re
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


def main():
    if sys.version_info < (3, 9):
        print("环境不足：需 Python>=3.9")
        print("结果：环境不足")
        return 2

    print("== 1 新库应用 0001/0004 ==")
    db = new_tmp_db()
    rc, out = run_migrate(db)
    check(rc == 0, "首次 migrate exit=0（rc=%d）" % rc)
    check("[1, 4]" in out, "待应用 seq 含 [1,4]（实跑输出：%s）" % out.strip().splitlines()[1] if len(out.strip().splitlines()) > 1 else False)
    kinds, seqs = db_objects(db)
    check(kinds.get("daily_kline") == "table", "daily_kline 表已建")
    check(kinds.get("v_daily_kline") == "view", "v_daily_kline 视图已建")
    check(kinds.get("_schema_history") == "table", "_schema_history 表已建（记录跟 DB 走）")
    check(seqs == [1, 4], "本库已记录 seq=[1,4]（实得 %s）" % seqs)

    print("== 2 同库重放（幂等，不重复）==")
    rc2, out2 = run_migrate(db)
    kinds2, seqs2 = db_objects(db)
    check(rc2 == 0, "重放 exit=0（rc=%d）" % rc2)
    check("应用 0 个" in out2, "重放本轮应用 0 个迁移")
    check(seqs2 == [1, 4], "重放后 _schema_history 仍 [1,4]（未重复）")

    print("== 3 迁移外改库 → 漂移 fail-closed ==")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE IF NOT EXISTS __probe_drift (x)")
    c.commit()
    c.close()
    rc3, out3 = run_migrate(db)
    check(rc3 != 0, "漂移检测：迁移外加表后 exit≠0（rc=%d）" % rc3)
    check("DRIFT" in out3 or "漂移" in out3 or "损坏" in out3, "输出标注漂移/损坏")
    # 复原，避免影响用例4
    c = sqlite3.connect(db)
    c.execute("DROP TABLE IF EXISTS __probe_drift")
    c.commit()
    c.close()

    print("== 4 篡改历史记录 → 损坏 fail-closed ==")
    c = sqlite3.connect(db)
    # 篡改前库应与记录一致（无漂移）
    rc_ok, _ = run_migrate(db)
    check(rc_ok == 0, "复原后无漂移，exit=0（rc=%d）" % rc_ok)
    c.execute("UPDATE _schema_history SET schema_hash='deadbeef' WHERE seq=4")
    c.commit()
    c.close()
    rc4, out4 = run_migrate(db)
    check(rc4 != 0, "篡改记录后 exit≠0（rc=%d）" % rc4)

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
