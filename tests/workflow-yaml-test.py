#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""workflow 结构自检：专抓「块标量被顶格行截断」这一类致命错误。

来历：`.github/workflows/code-review-merge.yml` 里在 `run: |` 下写了 heredoc，
正文顶格，块标量被提前截断，整份 workflow 不是合法 YAML —— GitHub 直接不注册，
且不报错，看起来像「没触发」。ocr 第 14 跑判 critical 指出这件事。

有 pyyaml 就用 pyyaml 真解析；没有就用结构启发式，不依赖任何第三方包。
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
fail = []


def check_with_yaml(path, src):
    import yaml
    try:
        yaml.safe_load(src)
        return []
    except Exception as e:
        return ["%s: YAML 解析失败 —— %s" % (path, str(e).splitlines()[0])]


def check_heuristic(path, src):
    """没有 pyyaml 时的兜底：块标量内出现顶格的语句行 = 块被截断。"""
    bad = []
    lines = src.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*)[\w.\-]+:\s*[|>][-+]?\s*$", lines[i])
        if not m:
            i += 1
            continue
        base = len(m.group(1))
        i += 1
        while i < len(lines):
            ln = lines[i]
            if not ln.strip():
                i += 1
                continue
            ind = len(ln) - len(ln.lstrip())
            if ind > base:
                i += 1
                continue
            # 回到 base 缩进以内：块结束。但如果这一行看起来是语句而不是 key，说明块被截断了
            t = ln.strip()
            structural = (t.startswith("-") or t.startswith("#")
                          or re.match(r"^[A-Za-z_][\w.\-]*\s*:", t))
            if not structural:
                bad.append("%s:%d 块标量被顶格行截断：%r" % (path, i + 1, ln.strip()[:60]))
            break
    return bad


def check_pr_body_step(path, src):
    """M5 fix 回归：PR 正文门禁必须跑 base 分支的可信判据。

    定位 code-review.yml 里「PR 正文门禁」这一步的 run 块，断言：
      - 引用 $RUNNER_TEMP/check_pr_body.py（从 base 分支 git show 到临时目录再执行）；
      - 不含 python3 scripts/check_pr_body.py（在 PR 工作区直接跑，判据可被自带）。
    """
    if not path.endswith("code-review.yml"):
        return []
    bad = []
    lines = src.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if "PR 正文门禁" in ln:
            start = i
            break
    if start is None:
        return ["%s: 找不到「PR 正文门禁」步骤" % path]
    # step 的 run 是块标量（run: |）；从 name 行往下找 run 行，收集到缩进回退为止。
    run_lines = []
    in_run = False
    run_indent = None
    for ln in lines[start:]:
        if not in_run:
            if re.match(r"^\s*run:\s*[|>][-+]?\s*$", ln):
                in_run = True
                run_indent = len(ln) - len(ln.lstrip())
            continue
        if ln.strip():
            if len(ln) - len(ln.lstrip()) <= run_indent:
                break
        run_lines.append(ln)
    run_text = "\n".join(run_lines)
    if "$RUNNER_TEMP/check_pr_body.py" not in run_text:
        bad.append("%s: PR 正文门禁未引用 $RUNNER_TEMP/check_pr_body.py（应从 base 分支取可信判据）" % path)
    if "python3 scripts/check_pr_body.py" in run_text:
        bad.append("%s: PR 正文门禁不得直接跑 python3 scripts/check_pr_body.py（判据可被自带）" % path)
    return bad


try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False

files = sorted(glob.glob(os.path.join(ROOT, ".github", "workflows", "*.yml")))
if not files:
    print("✗ 没找到任何 workflow 文件")
    sys.exit(1)

print("parser: %s" % ("pyyaml" if HAVE_YAML else "结构启发式（无 pyyaml）"))
for f in files:
    rel = os.path.relpath(f, ROOT)
    src = open(f, encoding="utf-8").read()
    errs = check_with_yaml(rel, src) if HAVE_YAML else check_heuristic(rel, src)
    errs += check_pr_body_step(rel, src)
    if errs:
        for e in errs:
            print("  ✗ " + e)
        fail.extend(errs)
    else:
        print("  ✓ " + rel)

print()
if fail:
    print("结果：失败 %d 项" % len(fail))
    sys.exit(1)
print("结果：全过")
