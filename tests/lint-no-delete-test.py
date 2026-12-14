#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禁删红线 lint 回归（#49 v6 §2.3 + P0-3，tokenize 词法版）。

覆盖：
  L1 无依据 DELETE FROM daily_kline → 违规
  L2 无依据 DELETE FROM symbol_registry → 违规
  L3 注释/docstring 的 DELETE 文案 → 放行
  L4 词边界外（daily_kline_ext）→ 放行
  L5 非 SQL 文案（日志）→ 放行
  L6 有依据的 DELETE FROM symbol_registry（基线 basis）→ 放行
  L7 非目标表 DELETE（factor）→ 放行
  L8 闭合 \"\"\") 之后的 DELETE（openclaw 缺陷 1）→ 违规
  L9 跨行 DELETE/FROM（openclaw 缺陷 2）→ 违规
  L10 f-string 变量表名（openclaw 缺陷 3）→ WARN
  L11 真实仓库（基线 basis 覆盖 build_registry）→ exit 0
  L12-L16 C：basis 缺字段/空 basis/path 不存在/table 非法/未知字段 → exit 2
  L17 D：工作区 delete-basis.json 加豁免也不生效（只读基线）→ 仍违规

说明：生产环境 basis 读 `git show origin/main:delete-basis.json`；测试用显式
`--basis-file` 参数注入「基线」依据文件，模拟 origin/main 版本，使断言不依赖真实 git 状态。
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


def run_lint(root, basis_file=None):
    cmd = [sys.executable, LINT, "--root", root]
    if basis_file:
        cmd += ["--basis-file", basis_file]
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


# ── 构造样本仓库 ──
d = tempfile.mkdtemp(prefix="lintdel-")
os.makedirs(os.path.join(d, "scripts"))
os.makedirs(os.path.join(d, "migrations"))


def w(rel, text):
    with open(os.path.join(d, rel), "w", encoding="utf-8") as f:
        f.write(text)


# 工作区 delete-basis.json 故意写「PR 自证豁免 evil.py」——lint 必须不读它（D）。
w("delete-basis.json", json.dumps([
    {"path": "scripts/clean.py", "table": "symbol_registry", "basis": "测试依据"},
    {"path": "scripts/evil.py", "table": "daily_kline", "basis": "PR 自加的豁免，不该生效"},
], ensure_ascii=False))

# 基线 basis（模拟 origin/main 版本）：只认 clean.py 的 symbol_registry。
baseline = os.path.join(d, "baseline.json")
w("baseline.json", json.dumps([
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
w("scripts/close_quote.py", '''def k(conn):
    conn.execute("""
        SELECT 1
    """)
def later(conn):
    conn.execute("DELETE FROM daily_kline WHERE 1=0")
''')
w("scripts/multiline.py", '''conn.execute("""
    DELETE
    FROM daily_kline
    WHERE date < '2000-01-01'
""")
''')
w("scripts/fstring_var.py", '''conn.execute(f"DELETE FROM {t} WHERE code='x'")\n''')
w("migrations/ok.sql", '''-- 无 DELETE 的迁移
CREATE TABLE IF NOT EXISTS x(a TEXT);
''')
# MED-3：SQL 注释里的 DELETE 不误报（-- 行注释 + /* */ 块注释）
w("migrations/comment.sql", '''-- 历史迁移曾 DELETE FROM daily_kline（仅注释说明）
/* 旧逻辑：DELETE FROM daily_kline WHERE date < cutoff */
CREATE TABLE IF NOT EXISTS y(a TEXT);
''')
# MED-5：.sql 真 DELETE 无依据 → 违规
w("migrations/real_delete.sql", '''DELETE FROM daily_kline WHERE 1=0;
''')

rc, out = run_lint(d, baseline)
chk("无依据/跨行/闭合引号后 DELETE 被抓（exit 1）", rc == 1, "rc=%d" % rc)
for f, tbl in (("evil.py", "daily_kline"), ("evil2.py", "symbol_registry"),
               ("close_quote.py", "daily_kline"), ("multiline.py", "daily_kline")):
    chk("L1/L2/L8/L9 命中 %s %s" % (f, tbl),
        ("scripts/%s" % f) in out and tbl in out, out.replace("\n", " | ")[:240])
chk("L10 f-string 变量表名报 WARN", "f-string 表名为变量" in out and "fstring_var.py" in out,
    out.replace("\n", " | ")[:240])
chk("违规条数恰 5", out.count("✗") == 5, "n=%d" % out.count("✗"))
chk("WARN 条数恰 1", out.count("⚠") == 1, "n=%d" % out.count("⚠"))
chk("L6 有依据 clean.py 放行", "scripts/clean.py" not in out, out.replace("\n", " | ")[:240])
chk("L3/L4/L5 comments.py 放行", "scripts/comments.py" not in out, out.replace("\n", " | ")[:240])
chk("L7 other.py 放行", "scripts/other.py" not in out, out.replace("\n", " | ")[:240])
chk("migrations/ok.sql 放行", "ok.sql" not in out, out.replace("\n", " | ")[:240])
chk("MED-3 migrations/comment.sql 注释 DELETE 放行", "comment.sql" not in out,
    out.replace("\n", " | ")[:240])
chk("MED-5 migrations/real_delete.sql 真 DELETE 违规",
    "real_delete.sql" in out and "daily_kline" in out, out.replace("\n", " | ")[:240])
chk("L17 D：工作区 delete-basis.json 的 evil 豁免不生效（仍违规）",
    "scripts/evil.py" in out and "daily_kline" in out, out.replace("\n", " | ")[:240])

# ── C：basis 非法条目 → exit 2（不放行）──
def bad_basis(payload, name):
    p = os.path.join(d, name + ".json")
    with open(p, "w", encoding="utf-8") as f:
        f.write(payload)
    rc2, out2 = run_lint(d, p)
    chk("L12-L16 C %s → exit 2" % name, rc2 == 2, "rc=%d" % rc2)
    return rc2, out2

bad_basis(json.dumps([{"path": "scripts/clean.py", "table": "symbol_registry"}]), "缺basis字段")
bad_basis(json.dumps([{"path": "scripts/clean.py", "table": "symbol_registry", "basis": "  "}]), "basis空串")
bad_basis(json.dumps([{"path": "scripts/不存在.py", "table": "symbol_registry", "basis": "x"}]), "path不存在")
bad_basis(json.dumps([{"path": "scripts/clean.py", "table": "factor", "basis": "x"}]), "table非法")
bad_basis(json.dumps([{"path": "scripts/clean.py", "table": "symbol_registry", "basis": "x", "extra": 1}]), "未知字段")

# ── 真实仓库：注入真实合法依据（build_registry symbol_registry）→ exit 0 ──
repo_basis = os.path.join(d, "repo_basis.json")
w("repo_basis.json", json.dumps([
    {"path": "scripts/build_registry.py", "table": "symbol_registry", "basis": "保留集清理"},
], ensure_ascii=False))
rc3, out3 = run_lint(REPO, repo_basis)
chk("L11 真实仓库（基线 basis 覆盖 build_registry）→ exit 0", rc3 == 0,
    "rc=%d %s" % (rc3, out3.replace("\n", " | ")[:240]))

# ── MED-4：生产路径无 origin/main 基线 → exit 2（git show 取不到，不伪造）──
gd = tempfile.mkdtemp(prefix="lintgit-")
os.makedirs(os.path.join(gd, "scripts"))
with open(os.path.join(gd, "scripts", "x.py"), "w", encoding="utf-8") as f:
    f.write('conn.execute("DELETE FROM daily_kline WHERE 1=0")\n')
subprocess.run(["git", "init", "-q", gd], check=True)
rc4, out4 = run_lint(gd)  # 不传 --basis-file → 走 git show origin/main → 失败
chk("MED-4 无 origin/main 基线 → exit 2", rc4 == 2,
    "rc=%d %s" % (rc4, out4.strip()[:140]))
shutil.rmtree(gd, ignore_errors=True)

# ── MED 矩阵：openclaw 10:28 要求的 10 条 .sql 负例（逐条 rc + 命中行号）──
def sql_case(name, sql, expect_rc, hit_lines=(), basis=None):
    d2 = tempfile.mkdtemp(prefix="lintm-")
    os.makedirs(os.path.join(d2, "migrations"))
    with open(os.path.join(d2, "migrations", "c.sql"), "w", encoding="utf-8") as f:
        f.write(sql)
    bf = os.path.join(d2, "basis.json")
    with open(bf, "w", encoding="utf-8") as f:
        json.dump(basis or [], f, ensure_ascii=False)
    rc5, out5 = run_lint(d2, bf)
    cond = rc5 == expect_rc
    detail = "rc=%d(期望%d)" % (rc5, expect_rc)
    for ln in hit_lines:
        if ("c.sql:%d " % ln) not in out5:
            cond = False
            detail += " 缺c.sql:%d" % ln
    chk(name, cond, detail + " | " + out5.strip().replace("\n", " ")[:160])
    shutil.rmtree(d2, ignore_errors=True)


sql_case("M1 'a/*b' 后真 DELETE → rc=1 行2",
         "INSERT INTO t VALUES ('a/*b');\nDELETE FROM daily_kline WHERE 1=0;\n", 1, (2,))
sql_case("M2 \"a--b\" 后真 DELETE → rc=1 行2",
         "SELECT \"a--b\";\nDELETE FROM daily_kline WHERE 1=0;\n", 1, (2,))
sql_case("M3 schema 前缀 main.daily_kline → rc=1 行1",
         "DELETE FROM main.daily_kline WHERE 1=0;\n", 1, (1,))
sql_case("M4 引号表名 \"daily_kline\" → rc=1 行1",
         "DELETE FROM \"daily_kline\" WHERE 1=0;\n", 1, (1,))
sql_case("M5 -- 行注释 DELETE → rc=0",
         "-- DELETE FROM daily_kline\nSELECT 1;\n", 0)
sql_case("M6 /* */ 块注释 DELETE → rc=0",
         "/* DELETE FROM daily_kline */\nSELECT 1;\n", 0)
sql_case("M7 字符串里 'DELETE FROM daily_kline' → rc=0",
         "SELECT 'DELETE FROM daily_kline';\n", 0)
sql_case("M8 跨行 DELETE\\nFROM daily_kline → rc=1 行1",
         "DELETE\nFROM daily_kline WHERE 1=0;\n", 1, (1,))
sql_case("M9 词边界外 daily_kline_ext → rc=0",
         "DELETE FROM daily_kline_ext WHERE 1=0;\n", 0)
sql_case("M10 正常 symbol_registry 有 basis → rc=0",
         "DELETE FROM symbol_registry WHERE code='x';\n", 0, (),
         [{"path": "migrations/c.sql", "table": "symbol_registry", "basis": "矩阵正常清理"}])
# openclaw 11:01 追加：schema 前缀 + 引号表名组合（三种引号形态）
sql_case("M11 schema+双引号 main.\"daily_kline\" → rc=1 行1",
         "DELETE FROM main.\"daily_kline\" WHERE 1=0;\n", 1, (1,))
sql_case("M12 schema+反引号 main.`daily_kline` → rc=1 行1",
         "DELETE FROM main.`daily_kline` WHERE 1=0;\n", 1, (1,))
sql_case("M13 schema+方括号 main.[daily_kline] → rc=1 行1",
         "DELETE FROM main.[daily_kline] WHERE 1=0;\n", 1, (1,))
# 派单缺陷2：未闭合字符串按 fail-closed 处理（不吞文件尾），其后真 DELETE 必抓
sql_case("M14 未闭合字符串后真 DELETE → rc=1 行2",
         "INSERT INTO t VALUES ('oops\nDELETE FROM daily_kline WHERE 1=0;\n", 1, (2,))
# openclaw 追加：schema 带引号 + 表名带引号组合
sql_case("M15 双引号schema+双引号表名 \"main\".\"daily_kline\" → rc=1 行1",
         "DELETE FROM \"main\".\"daily_kline\" WHERE 1=0;\n", 1, (1,))
sql_case("M16 反引号schema+反引号表名 `main`.`daily_kline` → rc=1 行1",
         "DELETE FROM `main`.`daily_kline` WHERE 1=0;\n", 1, (1,))
sql_case("M17 方括号schema+方括号表名 [main].[daily_kline] → rc=1 行1",
         "DELETE FROM [main].[daily_kline] WHERE 1=0;\n", 1, (1,))
# openclaw 追加：未闭合块注释只屏蔽到行尾，其后真 DELETE 必抓
sql_case("M18 未闭合块注释后真 DELETE → rc=1 行2",
         "/* 未闭合块注释\nDELETE FROM daily_kline WHERE 1=0;\n", 1, (2,))

shutil.rmtree(d, ignore_errors=True)

print("\nRESULT:", "ALL PASS" if ok else "HAS FAIL")
sys.exit(0 if ok else 1)
