#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""exit-code-test.py — 三脚本退出码契约回归（M6，设计 §9.1 锁定，openclaw 派单）。

复用 tests/reconcile-test.py 的 fixture（importlib 加载，不另造一套）。

覆盖：
  1 verify：干净→0 / 数据越界→1 / 库缺→2
  2 apply：干净→0 / verify 不过拒收→1 / 库缺→2
  3 reconcile：差额=0→0 / 行哈希不一致→1 / 库缺→2
  4 T16：禁 SELECT *——大小写不敏感、扫 scripts/+contracts/、剥注释后判定；
    临时目录负例自测（检查器必须能抓到坏文件，注释提及不误报）

退出码：0 全过；1 任一失败。
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

_fails = []

# zstd 硬前提：与 reconcile-test 同机制（openclaw 06:58 裁定，禁静默 SKIP）
if sys.version_info < (3, 14):
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：exit-code-test 需 Python ≥3.14（stdlib compression.zstd），"
          "PATH 中无 python3.14（run_core 可用 PYTHON_BIN 指定）")
    sys.exit(2)


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        _fails.append(label)


# ---- 复用 reconcile-test 的 fixture（kline_row/setup_case/apply_pkg/export 等）----
_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "rt", os.path.join(_HERE, "reconcile-test.py"))
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)


def run_env(tmp, script, extra=None):
    """跑 scripts/<script>，env 用 rt.base_env(tmp) 可再叠加（如指坏 MARKET_DB）。"""
    p = subprocess.run([rt.PY, os.path.join(rt.repo_root(), "scripts", script),
                        "--date", rt.DATE], capture_output=True, text=True,
                       env=rt.base_env(tmp, extra))
    return p.returncode, (p.stdout or "") + (p.stderr or "")


# ---- T16：SELECT * 检查器（与 docs/exit-codes.md 同口径）----
SELECT_STAR_RE = re.compile(r"\bselect\s+\*", re.IGNORECASE)


def _strip_comment(line, path):
    """剥注释：.py/.yaml 取 # 之前；.sql 取 -- 之前。"""
    marker = "--" if path.endswith((".sql",)) else "#"
    idx = line.find(marker)
    return line if idx < 0 else line[:idx]


def scan_select_star(root):
    """扫 root 下 scripts/ 与 contracts/（递归）的 SELECT *，剥注释后判定。
    返回 [(相对路径, 行号, 原行)]；tests/ 不在范围（openclaw M6 派单口径）。"""
    hits = []
    for sub in ("scripts", "contracts"):
        base = os.path.join(root, sub)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirs, files in os.walk(base):
            for fn in files:
                if not fn.endswith((".py", ".yaml", ".yml", ".sql")):
                    continue
                p = os.path.join(dirpath, fn)
                with open(p, encoding="utf-8", errors="replace") as f:
                    for i, line in enumerate(f, 1):
                        if SELECT_STAR_RE.search(_strip_comment(line, p)):
                            hits.append((os.path.relpath(p, root), i, line.rstrip()))
    return hits


def main():
    print("== 1 verify：0=全过 / 1=数据问题 / 2=环境（§9.1）==")
    # 干净 → 0
    tmp = rt.setup_case(rt.clean_rows(6))
    rc, out = run_env(tmp, "verify.py")
    check(rc == 0 and "OK verify" in out, "verify 干净包 → exit 0")
    shutil.rmtree(tmp, ignore_errors=True)
    # 数据问题（R-3b 越界，main ±10%：prev=10 → close 11.5）→ 1
    tmp = rt.setup_case([rt.kline_row(rt.POOL[0][0], rt.POOL[0][1], close=11.5,
                                     high=11.55)])
    rc, out = run_env(tmp, "verify.py")
    check(rc == 1 and "R-3b" in out and "拒收" in out,
          "verify 数据越界（R-3b）→ exit 1")
    shutil.rmtree(tmp, ignore_errors=True)
    # 环境缺失（MARKET_DB 指向不存在文件）→ 2
    tmp = rt.setup_case(rt.clean_rows(6))
    rc, out = run_env(tmp, "verify.py", {"MARKET_DB":
                                         os.path.join(tmp, "data", "nope.db")})
    check(rc == 2 and "环境不足" in out, "verify 库缺 → exit 2（环境不足明示）")
    # 包缺（PKG_DIR 指向不存在目录）→ 2（§9.1 未审成，openclaw 12-10 裁定对齐）
    rc, out = run_env(tmp, "verify.py", {"PKG_DIR":
                                         os.path.join(tmp, "inbox", "nope")})
    check(rc == 2 and "包目录不存在" in out and "未审成" in out,
          "verify 包缺 → exit 2（未审成）")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 2 apply：0=应用成功 / 1=数据被拒 / 2=环境（§9.1）==")
    # 干净 → 0
    tmp = rt.setup_case(rt.clean_rows(6))
    rc, out = run_env(tmp, "apply.py")
    check(rc == 0 and "OK" in out, "apply 干净包 → exit 0")
    shutil.rmtree(tmp, ignore_errors=True)
    # 数据问题（verify 不过的包）→ 1（拒收不动库）
    tmp = rt.setup_case([rt.kline_row(rt.POOL[0][0], rt.POOL[0][1], close=11.5,
                                      high=11.55)])
    rc, out = run_env(tmp, "apply.py")
    check(rc == 1 and "拒收" in out, "apply verify 不过 → exit 1（不部分应用）")
    shutil.rmtree(tmp, ignore_errors=True)
    # 环境缺失 → 2
    tmp = rt.setup_case(rt.clean_rows(6))
    rc, out = run_env(tmp, "apply.py", {"MARKET_DB":
                                        os.path.join(tmp, "data", "nope.db")})
    check(rc == 2 and "环境不足" in out, "apply 库缺 → exit 2")
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 3 reconcile：0=差额0 / 1=不一致 / 2=环境（§9.1）==")
    # 干净 → 0（apply 后 db export vs pkg export 自比）
    tmp = rt.setup_case(rt.clean_rows(6))
    rt.apply_pkg(tmp)
    db_json = os.path.join(tmp, "r", "db.json")
    pkg_json = os.path.join(tmp, "r", "pkg.json")
    rc, out = rt.export_db(tmp, db_json)
    check(rc == 0, "reconcile export db → 0")
    rc, out = rt.export_pkg(tmp, pkg_json)
    check(rc == 0, "reconcile export pkg → 0")
    rc, out = rt.daily(tmp, pkg_json)
    check(rc == 0 and "差额=0" in out, "reconcile 同数据自比 → exit 0")
    # 数据不一致（行哈希改动，同步重算聚合）→ 1
    import hashlib
    tam = rt.read_json(pkg_json)
    tam["rows"][2][2] = "deadbeef"
    tam["rowhash_all"] = hashlib.sha1(
        "".join(r[2] for r in tam["rows"]).encode()).hexdigest()
    tp = os.path.join(tmp, "r", "tampered.json")
    with open(tp, "w", encoding="utf-8") as f:
        json.dump(tam, f)
    rc, out = rt.daily(tmp, tp)
    check(rc == 1 and "不等" in out, "reconcile 行哈希不一致 → exit 1（出工单）")
    shutil.rmtree(tmp, ignore_errors=True)
    # 环境缺失（空 tmp 无库，mode=daily 需库）→ 2
    tmp_nd = tempfile.mkdtemp(prefix="ec-test-")
    rc, out = rt.rec(tmp_nd, "--date", rt.DATE, "--mode", "daily",
                     "--remote-json", os.path.join(tmp_nd, "r.json"))
    check(rc == 2 and "环境不足" in out, "reconcile 库缺 → exit 2")
    shutil.rmtree(tmp_nd, ignore_errors=True)

    print("== 4 T16：SELECT * 大小写不敏感、扫 scripts/+contracts/ ==")
    # 正例：仓库当前应零命中（真出现即违规，测试红）
    hits = scan_select_star(rt.repo_root())
    check(not hits, f"scripts/+contracts/ 无 SELECT *（剥注释后）"
          + (f"；命中: {hits[:3]}" if hits else ""))
    # 检查器负例自测（临时目录，不污染仓库）：抓得到坏文件、注释不误报
    tmp = tempfile.mkdtemp(prefix="t16-")
    try:
        os.makedirs(os.path.join(tmp, "scripts"))
        os.makedirs(os.path.join(tmp, "contracts"))
        with open(os.path.join(tmp, "scripts", "bad.py"), "w",
                  encoding="utf-8") as f:
            f.write("rows = conn.execute(\"Select   * from t\").fetchall()\n"
                    "# 注释提及 select * 不算违规\n")
        with open(os.path.join(tmp, "contracts", "bad.sql"), "w",
                  encoding="utf-8") as f:
            f.write("SELECT *\n-- select * in comment\nFROM x;\n")
        with open(os.path.join(tmp, "scripts", "ok.py"), "w",
                  encoding="utf-8") as f:
            f.write("q = \"SELECT market, code FROM t\"  # 显式列名 OK\n")
        bad = scan_select_star(tmp)
        files = sorted(h[0] for h in bad)
        check(files == ["contracts/bad.sql", "scripts/bad.py"],
              "检查器抓到混合大小写/SQL 两种坏文件，注释与显式列名不误报")
        check(("scripts/bad.py", 1) in [(h[0], h[1]) for h in bad],
              "大小写混合 Select * 被抓（第 1 行，注释行第 2 行不算）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if _fails:
        print(f"结果：{_len_zh()}失败——" + "；".join(_fails[:5]))
        return 1
    print("结果：全过")
    return 0


def _len_zh():
    return f"{len(_fails)} 项 "


if __name__ == "__main__":
    sys.exit(main())
