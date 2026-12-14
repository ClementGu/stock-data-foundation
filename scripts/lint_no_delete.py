#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁删红线 lint（#49 v6 §2.3 + P0-3，tokenize 词法版）。

规则：对 daily_kline / symbol_registry 的 DELETE（真实 SQL 表本体引用）必须有
「显式依据文件」delete-basis.json 登记（path + table 匹配），否则违规退出 1。

实现：用标准库 `tokenize` 做词法分析（不手写三引号状态机）——
  · COMMENT token（# 注释）天然排除；
  · STRING token（含三引号）按字面量边界正确切分，相邻字符串常量拼接后判；
  · FSTRING_* token 只取静态文本，`{expr}` 换成占位符（变量表名转 WARN）；
  · docstring（模块/类/函数文档字符串）用 `ast` 定位后放行（v6 三类口径：文档不算真实 SQL）；
  · SQL 判定用 `DELETE ... FROM <表>` 正则，`\\s+` 天然跨行（跨行 DELETE/FROM 也抓）。

三类语义口径：
  · 放行：注释、docstring、词边界外（daily_kline_ext）、非 SQL 文案（无 DELETE+FROM）；
  · 抓：字符串 / f-string 内的 SQL 表本体引用（DELETE + FROM + daily_kline/symbol_registry）；
  · WARN（需人工确认，不静默放行）：f-string 表名是变量（`{t}`），静态判不了。

`.sql` 文件命中判据（纯文本扫描，见 _strip_sql_comments / scan_sql）：
  · 命中：DELETE + FROM + [可选 schema. 前缀] + [可选 " / ` / [ 表名引号] +
    daily_kline|symbol_registry（词边界，故 daily_kline_ext 不命中）；跨行 DELETE/FROM 也命中；
    schema 前缀与引号表名可组合，schema 本身也可带引号：
    main."daily_kline"、main.`daily_kline`、main.[daily_kline]、
    "main"."daily_kline"、`main`.`daily_kline`、[main].[daily_kline] 均命中；
  · 放行：`--` 行注释、`/* */` 块注释；`'...'`/`"..."`/`...` 字符串字面量（其内部
    既不识别注释、也不参与 DELETE 匹配——纯文案非 SQL 载体）；唯独紧跟 FROM 或
    schema. 之后的引号按「引号表名」处理（如 "daily_kline"），参与命中。
    未闭合引号/块注释只屏蔽到行尾、不吞文件尾；同一行内跟随在未闭合引号之后的文本
    按字符串内容处理，不参与 DELETE 匹配。

扫描范围：scripts/ 与 migrations/（生产代码本体）。tests/ 不扫：其中的 DELETE 是对
临时库/副本的破坏性演练（恢复演练、只读负例），非生产数据删除，不适用禁删红线。

用法：
  python3 scripts/lint_no_delete.py              # 扫仓库 scripts/+migrations/
  python3 scripts/lint_no_delete.py --root <repo>
退出码：0 无违规无 WARN；1 有违规或有 WARN（需人工确认）；2 环境不足。
"""
import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tokenize

TABLES = ("daily_kline", "symbol_registry")
# f-string 里 {expr} 表名占位符（静态判不了，转 WARN）
_VAR = "__VAR__"
# schema 前缀标识符：裸标识符或带引号（"main" / `main` / [main]）
_SCHEMA_IDENT = r'(?:[A-Za-z_][\w]*|"[^"]*"|`[^`]*`|\[[^\]]*\])'
# DELETE FROM 之后：可选 schema 前缀（裸/带引号标识符 + 点，允许空格）、可选表名引号
# （" / ` / [），再跟 daily_kline|symbol_registry（词边界，daily_kline_ext 不命中）
RE_DELETE_TABLE = re.compile(
    r"\bDELETE\s+FROM\s+"
    r"(?:" + _SCHEMA_IDENT + r"\s*\.\s*)?"
    r"[\"'`\[]?\s*"
    r"(daily_kline|symbol_registry|%s)\b" % _VAR,
    re.IGNORECASE)

SCAN_SUBDIRS = ("scripts", "migrations")
# FSTRING_* 是 Python 3.12+ 才有的 tokenize 常量；3.11 及以下取不到就退回普通 STRING 分支
_FSTRING_START = getattr(tokenize, "FSTRING_START", None)
_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)
_FSTRING_END = getattr(tokenize, "FSTRING_END", None)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _decode_plain(literal):
    """解码普通字符串字面量（非 f-string）；bytes 统一转 str。"""
    try:
        val = ast.literal_eval(literal)
        if isinstance(val, bytes):
            return val.decode("utf-8", errors="replace")
        return val
    except Exception:
        return literal


def _docstring_linenos(source):
    """返回 docstring 的起始行号集合（模块/类/函数的文档字符串）。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef,
                             ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                out.add(first.lineno)
    return out


def _string_groups(source):
    """tokenize 出「字符串字面量」文本组，返回 [(text, start_lineno)]。

    普通字符串（含三引号）解码；f-string 只拼静态文本，{expr} 换成 _VAR。
    相邻普通字符串常量会拼接成一组。"""
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    groups = []
    i, n = 0, len(tokens)
    blank = (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
             tokenize.DEDENT, tokenize.COMMENT)

    while i < n:
        t = tokens[i]

        if t.type == tokenize.STRING:
            parts = []
            start_ln = t.start[0]
            j = i
            while j < n and tokens[j].type == tokenize.STRING:
                parts.append(_decode_plain(tokens[j].string))
                j += 1
                k = j
                while k < n and tokens[k].type in blank:
                    k += 1
                j = k
            i = j
            groups.append(("".join(parts), start_ln))

        elif _FSTRING_START is not None and t.type == _FSTRING_START:
            start_ln = t.start[0]
            buf = []
            j = i + 1
            while j < n:
                tj = tokens[j]
                if _FSTRING_END is not None and tj.type == _FSTRING_END:
                    j += 1
                    break
                if _FSTRING_MIDDLE is not None and tj.type == _FSTRING_MIDDLE:
                    buf.append(tj.string)
                elif tj.type == tokenize.OP and tj.string == "{":
                    # {expr}：整段替换为占位符（含嵌套 {}）
                    buf.append(_VAR)
                    depth = 1
                    j += 1
                    while j < n and depth > 0:
                        if tokens[j].type == tokenize.OP:
                            if tokens[j].string == "{":
                                depth += 1
                            elif tokens[j].string == "}":
                                depth -= 1
                        j += 1
                    continue
                j += 1
            i = j
            groups.append(("".join(buf), start_ln))

        else:
            i += 1
    return groups


def scan_file(source, rel):
    """返回 (violations, warns)。violations=[(table,lineno,snippet)]，warns=[(lineno,msg)]。"""
    doc_ln = _docstring_linenos(source)
    violations, warns = [], []
    for text, ln in _string_groups(source):
        if ln in doc_ln:
            continue
        for m in RE_DELETE_TABLE.finditer(text):
            tbl = m.group(1)
            if tbl == _VAR:
                warns.append((ln, "f-string 表名为变量，需人工确认"))
            else:
                violations.append((tbl, ln, text.strip()[:80]))
    return violations, warns


def _skip_schema_ident(source, j):
    """从位置 j 往前跳过一个 schema 标识符（裸标识符或带引号 "main"/`main`/[main]），
    返回标识符起始位置。"""
    if j > 0 and source[j - 1] in ('"', '`', ']'):
        close = source[j - 1]
        open_c = {'"': '"', '`': '`', ']': '['}[close]
        j -= 1
        while j > 0 and source[j - 1] != open_c:
            j -= 1
        if j > 0:
            j -= 1  # 跳过开引号
        return j
    k = j
    while k > 0 and (source[k - 1].isalnum() or source[k - 1] == "_"):
        k -= 1
    return k


def _is_table_quote(source, i):
    """判断 source[i] 的引号是否是表名引用。

    支持：DELETE FROM "daily_kline"（引号紧跟 FROM）、
          DELETE FROM main."daily_kline"（裸 schema. 后接引号表名）、
          DELETE FROM "main"."daily_kline"（带引号 schema. 后接引号表名）。
    回溯规则：跳过空白 → 若前一字符是 '.' 则再跳过 schema 标识符（裸/带引号）与空白 →
    最近一个单词须是 FROM。
    """
    j = i
    while j > 0 and source[j - 1] in " \t\r\n":
        j -= 1
    if j > 0 and source[j - 1] == ".":
        j -= 1  # 跳过点
        while j > 0 and source[j - 1] in " \t\r\n":
            j -= 1
        j = _skip_schema_ident(source, j)
    while j > 0 and source[j - 1] in " \t\r\n":
        j -= 1
    k = j
    while k > 0 and (source[k - 1].isalnum() or source[k - 1] == "_"):
        k -= 1
    return source[k:j].upper() == "FROM"


def _skip_literal(source, i, q):
    """从 i（引号处）跳过字符串/标识符字面量，返回闭合后的下标。q 为引号字符。

    未闭合时 fail-closed：只屏蔽到行尾（不吞到文件尾），其后行的真 DELETE 仍能被扫到。
    """
    j = i + 1
    n = len(source)
    while j < n:
        ch = source[j]
        if ch == "\n":
            return j  # 未闭合字符串：行尾截止，继续扫描后续行
        if ch == q:
            if q != "`" and j + 1 < n and source[j + 1] == q:
                j += 2  # 转义的双引号（'' / ""）
                continue
            return j + 1
        j += 1
    return n


def _strip_sql_comments(source):
    """剥离 SQL 注释并屏蔽字符串字面量（openclaw 10:28 要求一次到位）。

    口径：
      · `--` 行注释、`/* */` 块注释 → 换成空白（保留换行，行号不变）；未闭合的
        注释/字符串只屏蔽到行尾，不吞文件尾（其后行的真 DELETE 必被抓到，fail-closed）；
      · `'...'` / `"..."` / `` `...` `` 字面量 → 换成空白：字面量内部不识别
        `--` / `/*`，也不参与 DELETE 匹配（纯文案非 SQL 载体）；
      · 但紧跟 `FROM` 之后的引号视为「引号表名」，原样保留（含引号），
        供 RE_DELETE_TABLE 的引号前缀匹配（如 `"daily_kline"`）。
    """
    out = []
    i, n = 0, len(source)
    while i < n:
        c = source[i]
        if source.startswith("--", i):
            j = source.find("\n", i)
            j = n if j == -1 else j
            out.append(" " * (j - i))
            i = j
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            if end == -1:
                # 未闭合块注释：只屏蔽到行尾，其后行的真 DELETE 仍可被抓到（fail-closed）
                j = source.find("\n", i + 2)
                j = n if j == -1 else j
            else:
                j = end + 2
            out.append("".join("\n" if ch == "\n" else " " for ch in source[i:j]))
            i = j
        elif c in ("'", '"', "`"):
            if _is_table_quote(source, i):
                j = _skip_literal(source, i, c)
                out.append(source[i:j])  # 保留引号表名
            else:
                j = _skip_literal(source, i, c)
                out.append("".join("\n" if ch == "\n" else " " for ch in source[i:j]))
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def scan_sql(source, rel):
    """SQL 文件纯文本扫描：先剥离 -- 行注释与 /* */ 块注释，再匹配 DELETE（tokenize 不适用 SQL）。"""
    text = _strip_sql_comments(source)
    violations = []
    for m in RE_DELETE_TABLE.finditer(text):
        tbl = m.group(1)
        if tbl == _VAR:
            continue
        ln = text.count("\n", 0, m.start()) + 1
        violations.append((tbl, ln, text.strip()[:80]))
    return violations, []


def load_basis(root, basis_file=None):
    """读基线分支的 delete-basis.json 并严格校验每条（P0-3 C/D）。

    治理约束（防同 PR 自证豁免）：
      · 默认从基线分支读 `git show origin/main:delete-basis.json`，取不到即 exit 2；
      · 本 PR 对 delete-basis.json 的改动不生效；
      · basis_file 是显式 CLI 参数，仅供测试/独立验证注入，生产路径不提供该参数。

    每条必须：path 存在且仓库内、table ∈ {daily_kline, symbol_registry}、
    basis 非空字符串；未知字段拒绝；缺一即 exit 2，绝不静默放行。
    """
    if basis_file:
        if not os.path.isfile(basis_file):
            return None, "--basis-file 指定的依据文件不存在"
        with open(basis_file, encoding="utf-8") as f:
            raw_s = f.read()
    else:
        p = subprocess.run(["git", "show", "origin/main:delete-basis.json"],
                           cwd=root, capture_output=True, text=True)
        if p.returncode != 0:
            return None, "无法读取基线 delete-basis.json（git show origin/main 失败）"
        raw_s = p.stdout
    try:
        raw = json.loads(raw_s)
    except Exception as e:
        return None, "delete-basis.json 解析失败：" + str(e)
    if not isinstance(raw, list):
        return None, "delete-basis.json 顶层应为 list"
    for b in raw:
        if not isinstance(b, dict):
            return None, "delete-basis.json 条目应为 object"
        unknown = set(b.keys()) - {"path", "table", "basis"}
        if unknown:
            return None, "delete-basis.json 含未知字段：" + ",".join(sorted(unknown))
        path = (b.get("path") or "").strip().lstrip("./")
        table = (b.get("table") or "").strip()
        basis = b.get("basis")
        if not path or ".." in path or not os.path.isfile(os.path.join(root, path)):
            return None, "delete-basis.json path 不存在或不在仓库内：" + repr(path)
        if table not in TABLES:
            return None, "delete-basis.json table 非法：" + repr(table)
        if not isinstance(basis, str) or not basis.strip():
            return None, "delete-basis.json basis 必须为非空字符串：" + repr(path)
    return raw, None


def main():
    ap = argparse.ArgumentParser(description="禁删红线 lint（P0-3，tokenize 词法版）")
    ap.add_argument("--root", default=None, help="仓库根；缺省取脚本上级目录")
    ap.add_argument("--basis-file", default=None,
                    help="仅测试用：注入基线依据文件路径（生产路径不提供，默认读 origin/main）")
    args = ap.parse_args()

    root = args.root or repo_root()
    if not os.path.isdir(root):
        print("环境不足：仓库根无效 %s" % root, file=sys.stderr)
        return 2

    basis, err = load_basis(root, args.basis_file)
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

    violations, warns = [], []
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
                    source = f.read()
                if fn.endswith(".py"):
                    vs, ws = scan_file(source, rel)
                else:  # .sql
                    vs, ws = scan_sql(source, rel)
                for tbl, ln, snippet in vs:
                    if (rel, tbl) in allow:
                        continue
                    violations.append("%s:%d  DELETE FROM %s  %s" % (rel, ln, tbl, snippet))
                for ln, msg in ws:
                    warns.append("%s:%d  ⚠ %s" % (rel, ln, msg))

    print("禁删红线扫描 %s | 无依据 DELETE %d 条 | WARN %d 条"
          % (root, len(violations), len(warns)))
    for v in violations:
        print("  ✗ " + v)
    for w in warns:
        print("  " + w)
    return 1 if (violations or warns) else 0


if __name__ == "__main__":
    sys.exit(main())
