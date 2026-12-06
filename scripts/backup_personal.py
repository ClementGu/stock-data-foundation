#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""personal.db 专用备份（M3-2，设计 §6 C9 备份行 / §8）。

与 backup.py 的差异（按设计 C9 表）：
  · 只备份 personal.db，失败**重试 3 次**（备份行重试策略，不同于
    market 快照的「不重试」）；
  · 个人库超过阈值 → 告警（提示手动推/检查，不失败）；
  · 同样**单向**（裁定·一）：`--reverse` 一律直接报错退出（exit 2），
    不存在任何把备份写回本地个人库的代码路径。

环境契约（§2.7）：REPO_ROOT / PERSONAL_DB / BACKUP_DIR /
PERSONAL_SIZE_LIMIT_MB（缺省 512，超限仅告警）。
退出码：0 成功（含超限告警）；1 重试耗尽仍失败；2 方向/参数非法。
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from backup import db_path, take_snapshot  # noqa: E402

RETRIES = 3
PERSONAL_SIZE_LIMIT_MB = 512


def size_mb(path):
    return os.path.getsize(path) / (1024.0 * 1024.0)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="personal.db 单向备份（失败重试 3 次 + 超限告警）")
    ap.add_argument("--snap", action="store_true", help="执行快照（缺省即做）")
    ap.add_argument("--reverse", action="store_true",
                    help="（被禁止）逆向恢复：一律拒绝（裁定·一 单向）")
    args = ap.parse_args(argv)

    if args.reverse:
        print("FAIL --reverse 逆向同步被禁止（裁定·一：云端/备份不反向"
              "覆盖本地个人库）。如需恢复请走人工流程并在 LEDGER 留痕。")
        return 2

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = db_path("personal")
    if not os.path.isfile(src):
        print(f"环境不足：personal 库不存在: {src}")
        return 1

    limit_mb = float(os.environ.get("PERSONAL_SIZE_LIMIT_MB",
                                    PERSONAL_SIZE_LIMIT_MB))
    if size_mb(src) > limit_mb:
        print(f"WARN personal.db {size_mb(src):.1f}MB 超过阈值 "
              f"{limit_mb:.0f}MB → 告警：请检查内容/手动推送云端（不失败）")

    backup_dir = os.environ.get("BACKUP_DIR",
                                 os.path.join(root, "backup"))
    today = time.strftime("%Y-%m-%d")
    dst = os.path.join(backup_dir, f"personal-{today}.db")

    last_err = None
    for attempt in range(1, RETRIES + 1):
        try:
            os.makedirs(backup_dir, exist_ok=True)
            method, integrity, rows, rows_dst, ok = take_snapshot(src, dst)
            if not ok:
                raise RuntimeError(
                    f"快照校验未过（integrity={integrity} rows_src={rows} "
                    f"rows_dst={rows_dst}）")
            print(f"OK personal snapshot: {os.path.basename(dst)} "
                  f"attempt={attempt}/{RETRIES} method={method} "
                  f"integrity={integrity} rows={'一致' if rows == rows_dst else '不一致!'}")
            return 0
        except Exception as e:  # noqa: BLE001 —— 重试策略：备份行 3 次（C9）
            last_err = e
            print(f"WARN 第 {attempt}/{RETRIES} 次快照失败，"
                  f"{'重试' if attempt < RETRIES else '放弃'}: {e}")
            time.sleep(1)
    print(f"FAIL 重试 {RETRIES} 次耗尽，personal 快照失败: {last_err}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
