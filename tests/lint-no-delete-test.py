#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁删红线 lint 回归（#49 v6 §2.3 + P0-3）。

覆盖：
  L1 无依据 DELETE FROM daily_kline → 违规
  L2 无依据 DELETE FROM symbol_registry → 违规
  L3 注释/docstring 的 DELETE 文案 → 放行
  L4 词边界外（daily_kline_ext）→ 放行
  L5 非 SQL 文案（日志「daily_kline 已更新」）→ 放行
  L6 有依据的 DELETE FROM symbol_registry（delete-basis.json 登记）→ 放行
  L7 非目标表 DELETE（factor）→ 放行
  L8 跨行表名 DELETE FROM daily_\\nkline → 违规
  L9 真实仓库跑 → exit 0
退出码：0 全过；1 任一失败。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LINT = os.path.join(REPO, "scripts", "lint_no_delete.py")

ok = True


def chk(name, cond, detail=""):
    global ok
    ok = ok and bool(cond)
    print(("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else ""))


def run_lint(root):
    p = subprocess.run([sys.executable, LINT, "--root", root],
                       capture_output=True, text=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


# ── 构造样本仓库 ──
d = tempfile.mkdtemp(prefix="lintdel-")
os.makedirs(os.path.join(d, "scripts"))
os.makedirs(os.path.join(d, "migrations"))


def w(rel, text):
    with open(os.path.join(d, rel), "w", encoding="utf-8") as f:
        f.write(text)


w("delete-basis.json", json.dumps([
    {"path": "scripts/clean.py", "table": "symbol_registry", "basis": "测试依据"},
], ensure_ascii=False))

w("scripts/evil.py", '''conn.execute("DELETE FROM daily_kline WHERE code='x'")\n''')
w("scripts/evil2.py", '''conn.execute("DELETE FROM symbol_registry WHERE code='x'")\n''')
w("scripts/clean.py", '''conn.execute("DELETE FROM symbol_registry WHERE NOT EXISTS (SELECT 1 FROM _keep)")\n''')
w("scripts/comments.py", '''# 注释里提到 DELETE FROM daily_kline
def f():
    """docstring 提到 DELETE FROM daily_kline"""
    t = 'daily_kline_ext'  # 词边界外
    log('daily_kline 已更新')  # 非 SQL 文案
''')
w("scripts/other.py", '''conn.execute("DELETE FROM factor WHERE market=?")\n''')
w("scripts/evil3.py", '''conn.execute("DELETE FROM daily_
kline")\n''')
w("migrations/ok.sql", '''-- 无 DELETE 的迁移
CREATE TABLE IF NOT EXISTS x(a TEXT);
''')

rc, out = run_lint(d)
chk("L1/L2/L8 无依据 DELETE 被抓（exit 1）", rc == 1, "rc=%d" % rc)
for f, tbl in (("evil.py", "daily_kline"), ("evil2.py", "symbol_registry"), ("evil3.py", "daily_kline")):
    chk("无依据 %s 命中 %s" % (f, tbl),
        ("scripts/%s" % f) in out and tbl in out, out.replace("\n", " | ")[:220])
chk("违规条数恰 3（evil/evil2/evil3）", out.count("✗") == 3, "n=%d" % out.count("✗"))
chk("L6 有依据 clean.py 放行", "scripts/clean.py" not in out, out.replace("\n", " | ")[:220])
chk("L3/L4/L5 comments.py 放行（注释/docstring/词边界/文案）",
    "scripts/comments.py" not in out, out.replace("\n", " | ")[:220])
chk("L7 other.py 放行（DELETE FROM factor 非目标表）",
    "scripts/other.py" not in out, out.replace("\n", " | ")[:220])
chk("migrations/ok.sql 放行", "ok.sql" not in out, out.replace("\n", " | ")[:220])

# ── 真实仓库 ──
rc2, out2 = run_lint(REPO)
chk("L9 真实仓库禁删红线全过（exit 0）", rc2 == 0, "rc=%d %s" % (rc2, out2.replace("\n", " | ")[:220]))

shutil.rmtree(d, ignore_errors=True)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAIL")
sys.exit(0 if ok else 1)
