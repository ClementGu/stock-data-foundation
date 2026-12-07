#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""契约 PK 校验负例测试（主人 07:28 派单 / openclaw 07:29 展开）。

目的：用负例锁定 `scripts/selfcheck.py check_contract` 的真实行为——
**本测试只写测试、不改 selfcheck.py，红就是预期**（缺陷复现单）。

四个用例（每个都在 `git archive HEAD` 的临时拷贝上跑，不污染仓库）：
  ① 原契约不动 → selfcheck 必须 exit 0（绿）
  ② 第一张表（daily_kline）primary_key 改成不存在的 zzz_col
     → 必须 exit 非 0 且文案含「契约 primary_key 列 zzz_col」（当前实现能拦）
  ③ **第二张表（factor）** primary_key 改成不存在的 zzz_col2
     → 必须 exit 非 0（当前实现只检查第一个 primary_key → 假绿 → 本例红）
  ④ contracts/personal/field_contract.yaml 的 primary_key 改坏
     → 必须 exit 非 0（当前实现压根不读 personal 契约 → 假绿 → 本例红）

预期状态（当前 main）：①绿 ②绿 ③红 ④红——③④ 正是要修的缺陷
（check_contract 遗留债，openclaw 02:31 已列 M3 独立小单）。
修好 selfcheck 后重跑本测试应四例全绿。

不接 run_core（派单明令）；退出码：默认报告模式 exit 0（红绿只判读），
`--strict` 任一例红 → exit 1（修复后可作回归门禁，届时四例全绿才放行）。"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable


def make_clean_copy():
    """git archive HEAD → 临时目录（干净、不污染工作树）。"""
    tmp = tempfile.mkdtemp(prefix="pk-neg-")
    archive = subprocess.run(["git", "-C", REPO, "archive", "HEAD"],
                             capture_output=True)
    if archive.returncode != 0:
        print("环境不足：git archive 失败: " + archive.stderr.decode()[:200])
        sys.exit(2)
    tar = tarfile.open(fileobj=__import__("io").BytesIO(archive.stdout))
    tar.extractall(tmp)   # 归档来自本仓库 HEAD，成员均为仓库内相对路径
    tar.close()
    return tmp


def run_selfcheck(root):
    p = subprocess.run([PY, os.path.join(root, "scripts", "selfcheck.py")],
                       capture_output=True, text=True, cwd=root)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def patch_pk(path, which, badcol):
    """把文件里第 which 个（0 基）primary_key 行改成 [badcol]。"""
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    idxs = [i for i, l in enumerate(lines)
            if l.strip().startswith("primary_key:")]
    if which >= len(idxs):
        raise RuntimeError(f"primary_key 行不足 {which + 1} 个: {path}")
    i = idxs[which]
    lines[i] = re.sub(r"primary_key:.*", f"primary_key: [{badcol}]",
                      lines[i])
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    return i + 1  # 行号（1 基）


def main():
    ap = argparse.ArgumentParser(
        description="契约 PK 负例测试：默认报告模式（exit 0）；"
                    "--strict 任一例红 exit 1（修复后作回归门禁）")
    ap.add_argument("--strict", action="store_true",
                    help="任一例红 → exit 1")
    args = ap.parse_args()
    print("契约 PK 负例测试（红=缺陷复现，只写测试不改 selfcheck"
          + ("，strict 模式" if args.strict else "") + "）\n")
    results = []  # (case, expected, actual_rc, passed, note)

    # ① 原契约 → exit 0
    tmp = make_clean_copy()
    try:
        rc, out = run_selfcheck(tmp)
        ok = rc == 0
        results.append(("① 原契约不动", "exit 0", f"exit {rc}", ok,
                        out.strip().splitlines()[-1] if out.strip() else ""))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ② 第一张表（daily_kline）PK → zzz_col：必须报错
    tmp = make_clean_copy()
    try:
        line_no = patch_pk(os.path.join(tmp, "contracts", "market",
                                        "field_contract.yaml"), 0, "zzz_col")
        rc, out = run_selfcheck(tmp)
        ok = rc != 0 and "契约 primary_key 列 zzz_col" in out
        note = next((l for l in out.splitlines() if "zzz_col" in l), "")
        results.append((f"② daily_kline PK→zzz_col（第 {line_no} 行）",
                        "exit 非0 + 含「契约 primary_key 列 zzz_col」",
                        f"exit {rc}", ok, note.strip()))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ③ 第二张表（factor）PK → zzz_col2：必须报错（当前实现只查第一个 PK）
    tmp = make_clean_copy()
    try:
        line_no = patch_pk(os.path.join(tmp, "contracts", "market",
                                        "field_contract.yaml"), 1, "zzz_col2")
        rc, out = run_selfcheck(tmp)
        ok = rc != 0
        note = next((l for l in out.splitlines() if "zzz_col2" in l), "")
        results.append((f"③ factor（第二张表）PK→zzz_col2（第 {line_no} 行）",
                        "exit 非0", f"exit {rc}", ok,
                        note.strip() or ("缺陷：check_contract 只检查第一个 "
                                         "primary_key（L180 break）→ 假绿"
                                         if not ok else "")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ④ personal 契约 PK 改坏：必须报错（当前实现不读 personal 契约）
    tmp = make_clean_copy()
    try:
        line_no = patch_pk(os.path.join(tmp, "contracts", "personal",
                                        "field_contract.yaml"), 0, "zzz_id")
        rc, out = run_selfcheck(tmp)
        ok = rc != 0
        note = next((l for l in out.splitlines() if "zzz_id" in l), "")
        results.append((f"④ personal 契约 watchlist PK→zzz_id（第 {line_no} 行）",
                        "exit 非0", f"exit {rc}", ok,
                        note.strip() or ("缺陷：selfcheck 不读 contracts/personal/"
                                         "field_contract.yaml（L166 只拼 market "
                                         "路径）→ 假绿" if not ok else "")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # ⑤ daily_kline PK → exdate（跨表同名字段，仅 factor 表有）：必须报错
    #    （字段收集是全表扁平并集 → 撞上他表列名仍放过 → 假绿）
    tmp = make_clean_copy()
    try:
        line_no = patch_pk(os.path.join(tmp, "contracts", "market",
                                        "field_contract.yaml"), 0, "exdate")
        rc, out = run_selfcheck(tmp)
        ok = rc != 0
        note = next((l for l in out.splitlines() if "exdate" in l), "")
        results.append((f"⑤ daily_kline PK→exdate（跨表字段，第 {line_no} 行）",
                        "exit 非0", f"exit {rc}", ok,
                        note.strip() or ("缺陷：fields 收集是全表扁平并集"
                                         "（break 条件对缩进行永不成立），"
                                         "PK 撞上他表列名即放过 → 假绿"
                                         if not ok else "")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"{'用例':<44}{'期望':<34}{'实际':<10}结果")
    print("-" * 110)
    reds = []
    for case, exp, act, ok, note in results:
        mark = "✓ PASS" if ok else "✗ RED（缺陷复现，预期红）"
        print(f"{case:<44}{exp:<34}{act:<10}{mark}")
        if note:
            print(f"    └ {note}")
        if not ok:
            reds.append(case)

    print(f"\n汇总：{len(results)} 例中 " + str(len(reds)) + " 例红（" +
          ("；".join(c[:6] for c in reds) if reds else "无") + "）。" +
          "红=当前 main 上 check_contract 的真实缺口；修复 selfcheck 后本测试应全绿。")
    if args.strict and reds:
        print("strict 模式：存在红例 → exit 1")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
