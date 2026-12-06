#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据库一致性快照（M3-2，派单 15-派单-M3-2-豆包.md，设计 §8/§7.5/§6 C9）。

  python3 scripts/backup.py --snap market,personal   # 双库快照（可单值）

关键语义（按 openclaw 裁定与设计）：
  · **顺序**：只在 C7（apply 落库）事务提交之后、由调度事务外调用；
    本脚本自身不写任何业务库——只读源库做快照（VACUUM INTO 是读事务）。
  · **锁**（§7.5）：与写方共用 `locks/market.lock`（复用 load.MarketLock，
    flock 互斥），busy_timeout=30000；**30s 拿不到 → 跳过本次 + 告警 +
    exit 0（不阻塞当天同步，P0-5/设计 C9）**，输出与 run/<date>/backup.json
    均明确记 `skipped=lock_timeout`。
  · **快照方式**：优先 `VACUUM INTO`（≥3.27 一致性快照）；不可用（探测
    失败或 env BKP_FORCE_BACKUP=1）降级 sqlite3 Connection.backup（§2.7）。
  · **保留策略**：market 快照保留 7 份（按文件名日期升序删最老），
    只清 `market-*.db`，**不动 personal**。
  · **单向（T10，裁定·一）**：备份方向只能是「本地 → 备份载体」；
    `--reverse` 一律**直接报错退出（exit 2）**。本文件不存在任何把
    备份/远端写回本地库的代码路径。

环境契约（§2.7）：REPO_ROOT / MARKET_DB / PERSONAL_DB / BACKUP_DIR
（缺省 <repo>/backup）；不写死路径。
输出：backup/<db>-<YYYY-MM-DD>.db + run/<YYYY-MM-DD>/backup.json。
退出码：0 成功（含 skipped=lock_timeout）；1 快照/校验失败；2 参数/方向非法。
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from load import MarketLock  # noqa: E402  （locks/market.lock 共用实现，不复制漂移）

KEEP_MARKET = 7          # market 快照保留份数（超期清理，不动 personal）
LOCK_TIMEOUT_S = 30.0     # busy_timeout=30000（§7.5，30s 拿不到即跳过）


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def db_path(which):
    if which == "market":
        return os.environ.get("MARKET_DB",
                              os.path.join(repo_root(), "data", "market.db"))
    return os.environ.get("PERSONAL_DB",
                          os.path.join(repo_root(), "data", "personal.db"))


def vacuum_into_supported():
    """探测本机 sqlite3 是否支持 VACUUM INTO（§2.7 约定）。

    env BKP_FORCE_BACKUP=1 强制走 .backup 降级分支（测试/应急用）。
    """
    if os.environ.get("BKP_FORCE_BACKUP") == "1":
        return False
    import tempfile
    fd, probe = tempfile.mkstemp(suffix=".db", prefix="vacuum_probe_")
    os.close(fd)
    os.remove(probe)  # VACUUM INTO 要求目标不存在
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("VACUUM INTO ?", (probe,))
            return True
        except sqlite3.Error:
            return False
        finally:
            conn.close()
    finally:
        if os.path.exists(probe):
            os.remove(probe)


def take_snapshot(src, dst):
    """一致性快照：优先 VACUUM INTO，降级 Connection.backup（§2.7）。

    返回 (method, integrity, rows_src, rows_dst)：rows 为核心表总行数比对。
    """
    if os.path.exists(dst):
        os.remove(dst)  # VACUUM INTO 要求目标不存在；同日重跑覆盖旧快照
    if vacuum_into_supported():
        conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        try:
            conn.execute("VACUUM INTO ?", (dst,))
        finally:
            conn.close()
        method = "vacuum_into"
    else:
        src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(dst)
        try:
            src_conn.backup(dst_conn)   # sqlite3 .backup 在线一致性拷贝
            dst_conn.commit()
        finally:
            dst_conn.close()
            src_conn.close()
        method = "conn_backup"
    # 防御性清理：快照应为单文件，清掉任何残留侧车（-shm/-wal/-journal）
    for suffix in ("-shm", "-wal", "-journal"):
        side = dst + suffix
        if os.path.exists(side):
            os.remove(side)
    chk = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
    try:
        integrity = chk.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        chk.close()
    tables = core_tables(dst)
    rows = {t: count(src, t) for t in tables}
    rows_dst = {t: count(dst, t) for t in tables}
    ok = integrity == "ok" and rows == rows_dst
    return method, integrity, rows, rows_dst, ok


def core_tables(db):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return sorted(r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name != '_schema_history'"
        ).fetchall())
    finally:
        conn.close()


def count(db, table):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    finally:
        conn.close()


def prune_market_snapshots(backup_dir, keep=KEEP_MARKET, today=None):
    """market 快照只留最新 keep 份（按文件名日期升序删最老）。

    只匹配 `market-YYYY-MM-DD.db`，**不触碰 personal-*.db**。
    返回被删除的文件名列表。
    """
    pat = re.compile(r"^market-(\d{4}-\d{2}-\d{2})\.db$")
    snaps = sorted((m.group(1), name) for name in os.listdir(backup_dir)
                   for m in [pat.match(name)] if m)
    removed = []
    for _, name in snaps[:-keep] if len(snaps) > keep else []:
        os.remove(os.path.join(backup_dir, name))
        removed.append(name)
    return removed


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="单向快照备份（M3-2）：本地 → 备份载体，禁逆向（裁定·一）")
    ap.add_argument("--snap", default=None,
                    help="快照目标：market / personal / market,personal")
    ap.add_argument("--reverse", action="store_true",
                    help="（被禁止）逆向恢复：一律拒绝（裁定·一 单向）")
    args = ap.parse_args(argv)

    if args.reverse:
        print("FAIL --reverse 逆向同步被禁止（裁定·一：备份方向只能是"
              "「本地 → 备份载体」，云端/备份不反向覆盖本地个人库）。"
              "如需恢复请走人工流程并在 LEDGER 留痕。")
        return 2
    if not args.snap:
        print("FAIL 缺少 --snap（market / personal / market,personal）")
        return 2
    targets = [t.strip() for t in args.snap.split(",") if t.strip()]
    for t in targets:
        if t not in ("market", "personal"):
            print(f"FAIL --snap 目标非法: {t!r}（只支持 market / personal）")
            return 2

    root = repo_root()
    backup_dir = os.environ.get("BACKUP_DIR",
                                os.path.join(root, "backup"))
    os.makedirs(backup_dir, exist_ok=True)
    today = time.strftime("%Y-%m-%d")
    result = {"date": today, "targets": targets,
              "skipped": None, "snaps": [], "pruned": [], "ok": True}

    # 锁（§7.5）：与写方共用 locks/market.lock，30s 拿不到 → 跳过+告警+exit 0
    try:
        with MarketLock(root, timeout=LOCK_TIMEOUT_S, owner="backup.py"):
            for which in targets:
                src = db_path(which)
                if not os.path.isfile(src):
                    print(f"环境不足：{which} 库不存在: {src}")
                    return 1
                dst = os.path.join(backup_dir, f"{which}-{today}.db")
                method, integrity, rows, rows_dst, ok = take_snapshot(src, dst)
                result["snaps"].append({
                    "which": which, "file": os.path.basename(dst),
                    "method": method, "integrity": integrity,
                    "rows": rows, "rows_dst": rows_dst, "ok": ok})
                result["ok"] &= ok
                print(f"OK snapshot {which}: {os.path.basename(dst)} "
                      f"method={method} integrity={integrity} "
                      f"rows={'一致' if rows == rows_dst else '不一致!'}")
            # 保留策略：只清 market-*.db，不动 personal
            result["pruned"] = prune_market_snapshots(backup_dir)
            if result["pruned"]:
                print(f"OK prune: 清理超期 market 快照 "
                      f"{len(result['pruned'])} 个（保留最新 {KEEP_MARKET} 份）: "
                      f"{result['pruned']}")
    except RuntimeError as e:
        # 30s 拿不到锁：跳过本次 + 告警 + exit 0（不阻塞当天同步，P0-5）
        result["skipped"] = "lock_timeout"
        result["ok"] = True  # 跳过不是失败
        print(f"WARN 锁占用 30s 拿不到（{e}）→ 跳过本次快照并告警，"
              f"不阻塞当天同步，exit 0（skipped=lock_timeout）")

    run_dir = os.path.join(root, "run", today)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "backup.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    if result["skipped"]:
        return 0
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
