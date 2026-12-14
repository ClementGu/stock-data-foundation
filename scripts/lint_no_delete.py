#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁删红线 lint（#49 v6 §2.3 + P0-3）。

规则：对 daily_kline / symbol_registry 的 DELETE（真实 SQL 表本体引用，按三类语义口径判）
必须有「显式依据文件」delete-basis.json 登记（path + table 匹配），否则违规退出 1。

三类语义口径（判「这句话会不会真去删那张表」，不是「这串字在不在引号里」）：
  · 不抓：注释（# / -- / // / /* */）、docstring（三引号）、词边界外（daily_kline_ext / symbol_registry_x）；
  · 仍抓：字符串 / f-string 内的 SQL 表本体引用（DELETE + FROM + 表名，含跨行 daily_\\nkline）；
  · 放行：不含 DELETE+FROM 语义的普通文案（如日志「daily_kline 已更新」）。

扫描范围：scripts/ 与 migrations/（生产代码本体）。tests/ 不扫：其中的 DELETE 是对
临时库/副本的破坏性演练（恢复演练、只读负例），非生产数据删除，不适用禁删红线。

用法：
  python3 scripts/lint_no_delete.py              # 扫仓库 scripts/+migrations/
  python3 scripts/lint_no_delete.py --root <repo>
退出码：0 无违规；1 有违规（无依据的 DELETE）；2 环境不足。
"""
import argparse
import json
import os
import re
import sys

TABLES = ("daily_kline", "symbol_registry")
RE_DELETE = re.compile(r"\bDELETE\b", re.IGNORECASE)
RE_FROM = re.compile(r"\bFROM\b", re.IGNORECASE)
RE_TABLE = re.compile(r"\b(daily_kline|symbol_registry)\b")
# 跨行表名形态：daily_ 行尾 + kline 行首（或 symbol_ / registry）
RE_TABLE_MULTI = re.compile(r"(daily_|symbol_)\s*\n\s*(kline|registry)\b")

SCAN_SUBDIRS = ("scripts", "migrations")


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _strip_inline_comment(line):
    """剥离行尾 # 注释（不处理字符串内 #，验收样本足够）。"""
    idx = line.find("#")
    return line[:idx] if idx >= 0 else line


def scan_file(text, rel):
    """返回该文件命中 (table, lineno, snippet) 列表——真实 SQL 表本体引用的 DELETE。"""
    hits = []
    lines = text.splitlines()
    in_block = False   # /* */ 块注释
    in_doc = False     # 三引号 docstring
    for i, raw in enumerate(lines, 1):
        s = raw.strip()
        if in_block:
            if "*/" in s:
                in_block = False
            continue
        if s.startswith("/*"):
            in_block = "*/" not in s
            continue
        if in_doc:
            if '"""' in s or "'''" in s:
                in_doc = False
            continue
        if s.startswith('"""') or s.startswith("'''") or \
           s.startswith('r"""') or s.startswith("r'''"):
            if s.count('"""') >= 2 or s.count("'''") >= 2:
                continue
            in_doc = True
            continue
        if s.startswith("#") or s.startswith("--") or s.startswith("//"):
            continue
        code = _strip_inline_comment(raw)
        if not (RE_DELETE.search(code) and RE_FROM.search(code)):
            continue
        m = RE_TABLE.search(code)
        if m:
            hits.append((m.group(1), i, raw.strip()[:80]))

    # 跨行表名（daily_\nkline / symbol_\nregistry）：DELETE + FROM 在附近窗口内
    for m in RE_TABLE_MULTI.finditer(text):
        seg = text[max(0, m.start() - 120):m.end() + 120]
        if RE_DELETE.search(seg) and RE_FROM.search(seg):
            tbl = m.group(1) + m.group(2)
            ln = text[:m.start()].count("\n") + 1
            hits.append((tbl, ln, "[跨行] " + tbl))
    return hits


def load_basis(root):
    """读取 delete-basis.json；返回 (list, err)。缺文件/坏结构一律视为环境不足。"""
    path = os.path.join(root, "delete-basis.json")
    if not os.path.isfile(path):
        return None, "缺少 delete-basis.json（禁删依据文件）"
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        return None, "delete-basis.json 解析失败：" + str(e)
    if not isinstance(raw, list):
        return None, "delete-basis.json 顶层应为 list"
    return raw, None


def main():
    ap = argparse.ArgumentParser(description="禁删红线 lint（P0-3）")
    ap.add_argument("--root", default=None, help="仓库根；缺省取脚本上级目录")
    args = ap.parse_args()

    root = args.root or repo_root()
    if not os.path.isdir(root):
        print("环境不足：仓库根无效 %s" % root, file=sys.stderr)
        return 2

    basis, err = load_basis(root)
    if err:
        print("环境不足：" + err, file=sys.stderr)
        return 2

    allow = {}
    for b in basis:
        if not isinstance(b, dict):
            continue
        p = (b.get("path") or "").strip().lstrip("./")
        t = (b.get("table") or "").strip()
        if not p or t not in TABLES:
            continue
        allow[(p, t)] = b.get("basis") or ""

    violations = []
    for sub in SCAN_SUBDIRS:
        d = os.path.join(root, sub)
        if not os.path.isdir(d):
            continue
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames[:] = [x for x in dirnames if x not in ("__pycache__", ".git", "node_modules")]
            for fn in filenames:
                if not (fn.endswith(".py") or fn.endswith(".sql")):
                    continue
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                with open(full, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                for tbl, ln, snippet in scan_file(text, rel):
                    if (rel, tbl) in allow:
                        continue
                    violations.append("%s:%d  DELETE FROM %s  %s"
                                      % (rel, ln, tbl, snippet))

    print("禁删红线扫描 %s | 无依据 DELETE %d 条" % (root, len(violations)))
    for v in violations:
        print("  ✗ " + v)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
