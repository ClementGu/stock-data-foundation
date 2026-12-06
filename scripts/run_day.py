#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_day.py — 调度器（本地段 C5→C8 串接，设计 §6，openclaw M1-5 派单）。

用法：run_day.py --date <D> --stage local
  依次执行：
    C5 传输（本地段）  inbox/<D> 收包检查（manifest+数据文件齐备；
        Gitee 中继拉取 pull_pkg.py 属 M2，届时替换本段为实际传输）
    C6 校验           scripts/verify.py --date <D>（第 2/3 关）
    C7 应用           scripts/apply.py --date <D>（单事务幂等）
    C8 日对账         scripts/reconcile.py：export(包)→daily(与库比对)
  每步写 <repo>/run/<D>/<stage>.json（status/duration_ms/rows/verify + 细节），
  任一步失败即停（不跳步、不带病往下跑），已写阶段保留可查。

交易日判定只查 trade_calendar 表（is_trading_day=1），**禁用系统本地时间**
（§6/风险§5）；非交易日只跑 reconcile --mode noop（§6 末条）。
日历缺该日 → 记 calendar_missing 按非交易日处理并写明（不静默）。

命令与目标机走环境变量（REPO_ROOT/MARKET_DB/PKG_DIR），不写死绝对路径、
账号、端口。C6/C7 调用的脚本依赖 Python ≥3.14（zstd），本脚本用 sys.executable
原样转发（由 PYTHON_BIN 机制在入口处保证，run_core 同款）。
退出码：0 全链 OK；1 任一步失败；2 环境/配置不足。
"""
import argparse
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

_CST = datetime.timezone(datetime.timedelta(hours=8))

# §6 超时表（分钟）：C5 20 / C6 5 / C7 15 / C8 10
STAGE_TIMEOUT_S = {"c5": 20 * 60, "c6": 5 * 60, "c7": 15 * 60, "c8": 10 * 60}


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))  # 兄弟脚本按自身位置定位


def now_rfc3339():
    return datetime.datetime.now(_CST).isoformat(timespec="seconds")


def write_stage(root, date, stage, status, duration_ms, rows=None, extra=None):
    run_dir = os.path.join(root, "run", date)
    os.makedirs(run_dir, exist_ok=True)
    payload = {"stage": stage, "status": status, "duration_ms": duration_ms,
               "ts": now_rfc3339()}
    if rows is not None:
        payload["rows"] = rows
    if extra:
        payload.update(extra)
    path = os.path.join(run_dir, f"{stage}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return path


def is_trading_day(db_path, date):
    """交易日只查 trade_calendar（禁系统本地时间）。返回 (bool, note)。"""
    uri = "file:" + db_path + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only=1")
    try:
        row = conn.execute(
            "SELECT is_trading_day FROM trade_calendar WHERE date = ?",
            (date,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return False, "calendar_missing"
    return bool(row[0]), None


def stage_c5(root, date):
    """C5 本地段：inbox 收包检查（M2 接 Gitee 中继 pull_pkg.py 后替换 relay_pull）。"""
    pkg_dir = os.environ.get("PKG_DIR", os.path.join(root, "inbox", date))
    required = ("manifest.json", "kline.ndjson.zst")
    missing = [n for n in required if not os.path.isfile(os.path.join(pkg_dir, n))]
    if missing:
        return False, {"mode": "inbox_check",
                       "detail": f"收包不完整: 缺 {missing}（pkg={pkg_dir}）"}
    # manifest 里声明的文件逐一在位（半成品包不往下走）
    with open(os.path.join(pkg_dir, "manifest.json"), encoding="utf-8") as f:
        mf = json.load(f)
    files = mf.get("files") or {}
    absent = [n for n in files if not os.path.isfile(os.path.join(pkg_dir, n))]
    if absent:
        return False, {"mode": "inbox_check",
                       "detail": f"manifest 声明文件缺失: {absent}"}
    return True, {"mode": "inbox_check",
                  "detail": f"收包完整（{sorted(files)}，M2 接 Gitee 中继）",
                  "verify": mf.get("sign", "")[:12]}


def run_stage_cmd(cmd, timeout):
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        dur = int((time.time() - t0) * 1000)
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, dur, out
    except subprocess.TimeoutExpired:
        dur = int((time.time() - t0) * 1000)
        return 124, dur, f"超时（>{timeout}s）"


def stage_c6(root, date):
    rc, dur, out = run_stage_cmd(
        [sys.executable, os.path.join(SCRIPTS_DIR, "verify.py"), "--date", date],
        STAGE_TIMEOUT_S["c6"])
    detail = out.strip().splitlines()[-1] if out.strip() else ""
    vj = os.path.join(root, "run", date, "verify.json")
    ok = rc == 0
    return ok, {"rc": rc, "duration_ms": dur, "detail": detail,
                "verify": "pass" if ok else "fail",
                "verify_json": vj if os.path.isfile(vj) else None}


def stage_c7(root, date):
    rc, dur, out = run_stage_cmd(
        [sys.executable, os.path.join(SCRIPTS_DIR, "apply.py"), "--date", date],
        STAGE_TIMEOUT_S["c7"])
    detail = out.strip().splitlines()[-1] if out.strip() else ""
    ok = rc == 0
    info = {"rc": rc, "duration_ms": dur, "detail": detail,
            "verify": "applied" if ok else "fail/rollback"}
    aj = os.path.join(root, "run", date, "c7_apply.json")
    if os.path.isfile(aj):
        with open(aj, encoding="utf-8") as f:
            a = json.load(f)
        info.update({k: a[k] for k in ("rows", "inserted", "ignored",
                                        "manifest_sha") if k in a})
    return ok, info


def stage_c8(root, date):
    """C8：export(包) → daily(库 vs 包导出)。"""
    remote_json = os.path.join(root, "run", date, "c8_remote.json")
    rc1, dur1, out1 = run_stage_cmd(
        [sys.executable, os.path.join(SCRIPTS_DIR, "reconcile.py"),
         "--date", date, "--mode", "export", "--source", "pkg",
         "--out", remote_json], STAGE_TIMEOUT_S["c8"])
    if rc1 != 0:
        return False, {"rc": rc1, "detail": out1.strip().splitlines()[-1]
                       if out1.strip() else "", "verify": "export fail"}
    rc2, dur2, out2 = run_stage_cmd(
        [sys.executable, os.path.join(SCRIPTS_DIR, "reconcile.py"),
         "--date", date, "--mode", "daily", "--remote-json", remote_json],
        STAGE_TIMEOUT_S["c8"])
    ok = rc2 == 0
    detail = out2.strip().splitlines()[-1] if out2.strip() else ""
    return ok, {"rc": rc2, "duration_ms": dur1 + dur2, "detail": detail,
                "verify": "差额=0" if ok else "差额≠0",
                "remote_json": remote_json}


def main():
    p = argparse.ArgumentParser(description="调度器（本地段 C5→C8 串接）")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    p.add_argument("--stage", default="local", choices=["local"],
                   help="M1 仅本地段（云端段 C1-C4 另行，M2 接中继）")
    args = p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    root = repo_root()
    date = args.date
    db_path = os.environ.get("MARKET_DB", os.path.join(root, "data", "market.db"))
    if not os.path.isfile(db_path):
        print(f"环境不足：目标库不存在: {db_path}")
        return 2

    # 交易日判定：只查 trade_calendar（禁系统本地时间）
    trading, note = is_trading_day(db_path, date)
    if not trading:
        extra = {"detail": f"非交易日（{note or 'is_trading_day=0'}）→ 仅跑 noop"}
        rc, dur, out = run_stage_cmd(
            [sys.executable, os.path.join(SCRIPTS_DIR, "reconcile.py"),
             "--date", date, "--mode", "noop"], STAGE_TIMEOUT_S["c8"])
        write_stage(root, date, "c8_noop", "ok" if rc == 0 else "fail", dur,
                    extra=dict(extra, detail=extra["detail"] + "；" +
                               ((out.strip().splitlines() or [""])[-1])))
        print(f"OK 非交易日（{note or 'is_trading_day=0'}）仅跑 noop → "
              f"{'OK' if rc == 0 else 'FAIL'}")
        return 0 if rc == 0 else 1

    # C5 → C6 → C7 → C8 串行，失败即停
    stages = [
        ("c5_transfer", lambda: stage_c5(root, date)),
        ("c6_verify", lambda: stage_c6(root, date)),
        ("c7_apply", lambda: stage_c7(root, date)),
        ("c8_reconcile", lambda: stage_c8(root, date)),
    ]
    failed = None
    for name, fn in stages:
        t0 = time.time()
        ok, info = fn()
        dur = info.pop("duration_ms", None) or int((time.time() - t0) * 1000)
        rows = info.pop("rows", None)
        path = write_stage(root, date, name, "ok" if ok else "fail", dur,
                           rows=rows, extra=info)
        print(f"{'OK ' if ok else 'FAIL'} {name} → {path}")
        if not ok:
            failed = name
            break
    if failed:
        print(f"FAIL 链路在 {failed} 失败即停（后续步骤未执行，已写阶段保留可查）")
        return 1
    print(f"OK run_day local date={date}：C5→C8 四步全 OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
