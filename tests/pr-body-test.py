#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PR 正文门禁回归（M5）：锁定 scripts/check_pr_body.py 的三栏判据。

用例：
  ① 三栏齐 -> exit 0
  ② 缺「回滚」-> exit 非 0 且输出点名「回滚」
  ③ 只有两栏且用 ### 标题 -> exit 非 0
  ④ 空正文 -> exit 非 0
  ⑤ 标题带全角冒号 -> exit 0
  ⑥ 无输入（无 PR_BODY 无 argv[1]）-> exit 2 且明示
  ⑦ argv[1] 文件路径读正文 -> 三栏齐 exit 0

全部通过 -> exit 0；任一失败 -> exit 1。纯 stdlib，无网络、不落盘仓库。
"""
import os
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "scripts", "check_pr_body.py")
PY = sys.executable

THREE = "## 改了什么\n一句话。\n## 怎么验\npython3 scripts/selfcheck.py\n## 回滚步骤\nrevert 该提交。\n"


def run(body=None, path=None):
    env = dict(os.environ)
    if body is not None:
        env["PR_BODY"] = body
    else:
        env.pop("PR_BODY", None)
    cmd = [PY, SCRIPT] + ([path] if path is not None else [])
    p = subprocess.run(cmd, env=env, capture_output=True, text=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    cases = []

    # ① 三栏齐 -> 0
    rc, out = run(body=THREE)
    cases.append(("① 三栏齐 -> 0", rc == 0, rc, out))

    # ② 缺「回滚」-> 非0 且点名
    rc, out = run(body="## 改了什么\nx\n## 怎么验\ny\n")
    cases.append(("② 缺「回滚」-> 非0 且点名",
                  rc != 0 and "回滚" in out, rc, out))

    # ③ 两栏且 ### 标题 -> 非0
    rc, out = run(body="### 改了什么\nx\n### 怎么验\ny\n")
    cases.append(("③ 两栏且 ### 标题 -> 非0", rc != 0, rc, out))

    # ④ 空正文 -> 非0
    rc, out = run(body="")
    cases.append(("④ 空正文 -> 非0", rc != 0, rc, out))

    # ⑤ 全角冒号 -> 0
    rc, out = run(body="## 改了什么：A\n## 怎么验：B\n## 回滚：C\n")
    cases.append(("⑤ 标题带全角冒号 -> 0", rc == 0, rc, out))

    # ⑥ 无输入 -> exit 2 且明示
    rc, out = run(body=None, path=None)
    cases.append(("⑥ 无输入 -> exit 2 且明示",
                  rc == 2 and "PR_BODY" in out, rc, out))

    # ⑦ argv[1] 文件路径 -> 0
    fd, fpath = tempfile.mkstemp(suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(THREE)
        rc, out = run(path=fpath)
        cases.append(("⑦ argv[1] 文件路径 -> 0", rc == 0, rc, out))
    finally:
        os.unlink(fpath)

    failed = 0
    for name, ok, rc, out in cases:
        mark = "✓ PASS" if ok else "✗ FAIL"
        print("%s  [exit %d]  %s" % (mark, rc, name))
        if not ok:
            failed += 1
            for line in out.strip().splitlines():
                print("      │ " + line)

    print()
    if failed:
        print("结果：失败 %d / %d 例" % (failed, len(cases)))
        return 1
    print("结果：全过（%d 例）" % len(cases))
    return 0


if __name__ == "__main__":
    sys.exit(main())
