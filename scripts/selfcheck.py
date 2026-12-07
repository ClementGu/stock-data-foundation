#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""仓库自检（PR 前必跑）。

退出码：
  0  全部通过
  1  存在违规
  2  环境不足（无法可靠执行检查）
输出：每条违规一行；末行固定为 "OK selfcheck" 或 "FAIL selfcheck"。
"""

import os
import re
import sys

try:
    import yaml
except ImportError:  # 环境缺 PyYAML：契约校验无法进行，selfcheck 显式失败而非静默放过
    yaml = None

# 硬编码主机路径黑名单（/tmp 允许）。用切片拼接构造，避免这些字面量成串出现在本文件源码里、被自检命中。
_BAD_HOST_PATH = ("/U" + "sers", "/h" + "ome", "/o" + "pt", "/r" + "oot")

# 硬编码路径扫描范围：脚本 / 测试 / 契约 / 配置（不含 docs，文档可能引用示例路径）。
_SCAN_DIRS = ("scripts", "tests", "contracts", "migrations", ".github/workflows")

# 必需文件（相对仓库根）。
_REQUIRED_FILES = (
    "README.md",
    "START-HERE.md",
    "LEDGER.md",
    "CHANGELOG.md",
    ".gitignore",
    "CODEOWNERS",
    "contracts/market/schema.sql",
    "contracts/market/field_contract.yaml",
    "migrations/.schema_history",
    "scripts/selfcheck.py",
    "tests/run_core.sh",
    ".github/pull_request_template.md",
    ".github/workflows/code-review.yml",
    "docs/design-v4.md",
    "docs/wbs.md",
)

# .gitignore 必须包含的关键规则。
_GITIGNORE_RULES = (
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "pkg/",
    "inbox/",
    "outbox/",
    "*.ndjson.zst",
    "__pycache__/",
    ".env",
    ".DS_Store",
)


def find_repo_root():
    """从脚本位置与 cwd 向上找仓库根（含 START-HERE.md 或 .git 即认为是根）。"""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    starts = (os.path.dirname(script_dir), os.getcwd())
    for start in starts:
        d = os.path.abspath(start)
        while True:
            if os.path.isfile(os.path.join(d, "START-HERE.md")) or os.path.isdir(os.path.join(d, ".git")):
                return d
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    return None


def check_required_files(root):
    out = []
    for rel in _REQUIRED_FILES:
        if not os.path.isfile(os.path.join(root, rel)):
            out.append("缺少必需文件：" + rel)
    return out


def check_gitignore(root):
    out = []
    gi = os.path.join(root, ".gitignore")
    if not os.path.isfile(gi):
        return out
    lines = set()
    with open(gi, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if s and not s.startswith("#"):
                lines.add(s)
    for rule in _GITIGNORE_RULES:
        if rule not in lines:
            out.append(".gitignore 缺少关键规则：" + rule)
    return out


def iter_text_files(root):
    for dirname in _SCAN_DIRS:
        base = os.path.join(root, dirname)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".git", "node_modules")]
            for fn in filenames:
                if fn.endswith((".pyc", ".pyo", ".db", ".png", ".jpg", ".zip", ".zst")):
                    continue
                yield os.path.join(dirpath, fn)


def check_hardcoded_paths(root):
    out = []
    for fp in iter_text_files(root):
        rel = os.path.relpath(fp, root)
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        for bad in _BAD_HOST_PATH:
            if bad in content:
                out.append("硬编码主机路径 " + bad + "：" + rel)
                break
    return out


def check_py_syntax(root):
    out = []
    d = os.path.join(root, "scripts")
    if not os.path.isdir(d):
        return out
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".py"):
            continue
        fp = os.path.join(d, fn)
        with open(fp, "r", encoding="utf-8") as f:
            src = f.read()
        try:
            compile(src, fp, "exec")
        except SyntaxError as e:
            out.append("Python 语法错误：scripts/" + fn + " - " + str(e))
    return out


def check_migrations(root):
    out = []
    d = os.path.join(root, "migrations")
    if not os.path.isdir(d):
        return out
    seqs = []
    for name in sorted(os.listdir(d)):
        if not name.endswith(".sql"):
            continue
        m = re.match(r"^([0-9]{4})_[A-Za-z0-9_.-]+[.]sql$", name)
        if not m:
            out.append("迁移文件名不合法（应为 NNNN_描述.sql）：migrations/" + name)
            continue
        seq = int(m.group(1))
        if seq in seqs:
            out.append("迁移序号重复：" + name)
        seqs.append(seq)
    return out


def _iter_tables(doc):
    """从契约文档取表定义列表，兼容两种结构：
       · tables: [ {table, primary_key, fields:[...]}, ... ]（多表，M2-4 起 market 契约用此）
       · 顶层 table/primary_key/fields（单表，doc 本身即一张表）"""
    if not isinstance(doc, dict):
        return []
    if isinstance(doc.get("tables"), list):
        return [t for t in doc["tables"] if isinstance(t, dict)]
    if "primary_key" in doc or "fields" in doc:
        return [doc]
    return []


def check_contract(root):
    """逐表校验「该表 primary_key ⊆ 该表 fields」——不跨表、不做全表并集。
       遍历 contracts/market 与 contracts/personal 两个契约（缺文件的跳过）。
       违规文案严格保持：契约 primary_key 列 <col> 未在 fields 中定义：<相对路径>
       （② 用例断言依赖该前缀，不得改动）。修复 check_contract 三洞（M3 遗留债）。"""
    out = []
    if yaml is None:
        out.append("契约校验环境不足：缺少 PyYAML，无法解析 field_contract.yaml")
        return out
    relpaths = (
        os.path.join("contracts", "market", "field_contract.yaml"),
        os.path.join("contracts", "personal", "field_contract.yaml"),
    )
    for rel in relpaths:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = yaml.safe_load(f)
        except Exception as e:
            out.append("契约 YAML 解析失败：" + rel + "（" + str(e) + "）")
            continue
        for tbl in _iter_tables(doc):
            pk = tbl.get("primary_key") or []
            if not isinstance(pk, list):
                pk = [pk]
            names = set()
            for fld in (tbl.get("fields") or []):
                if isinstance(fld, dict) and fld.get("name") is not None:
                    names.add(str(fld["name"]))
            for col in pk:
                if str(col) not in names:
                    out.append("契约 primary_key 列 " + str(col) +
                               " 未在 fields 中定义：" + rel)
    return out


def main():
    if sys.version_info < (3, 9):
        print("环境不足：需要 Python >= 3.9（当前 " + ".".join(map(str, sys.version_info[:3])) + "）")
        print("FAIL selfcheck")
        return 2

    root = find_repo_root()
    if root is None:
        print("环境不足：无法定位仓库根目录（未找到 START-HERE.md 或 .git）")
        print("FAIL selfcheck")
        return 2

    violations = []
    violations += check_required_files(root)
    violations += check_gitignore(root)
    violations += check_hardcoded_paths(root)
    violations += check_py_syntax(root)
    violations += check_migrations(root)
    violations += check_contract(root)

    if violations:
        for v in violations:
            print("违规: " + v)
        print("FAIL selfcheck")
        return 1

    print("OK selfcheck")
    return 0


if __name__ == "__main__":
    sys.exit(main())
