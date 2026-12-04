#!/usr/bin/env python3
"""门禁豁免（accepted risk）自测。

直接从 scripts/quality-gate.sh 里抽出判定用的 PYCODE 块来跑——不复制逻辑，
否则以后改门禁忘了同步这份测试，测试就会说谎。

守住的口径：
1. 命中豁免（路径 + 严级 + 正文片段三者全中）→ 放行；
2. 缺理由 / 缺到期日 / 已过期 → 不算豁免，照拦（fail-closed）；
3. 严级不同、正文片段不同、文件不同 → 照拦，不能一条豁免放同一文件的别的问题；
4. 豁免文件坏掉 → 当零豁免，照拦。
"""
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "scripts", "quality-gate.sh")
TODAY = __import__("datetime").date.today()

fail = []


def extract_judge():
    src = open(GATE, encoding="utf-8").read()
    m = re.search(r"<<'PYCODE'\n(.*?)\nPYCODE\n", src, re.S)
    if not m:
        raise SystemExit("✗ 在 quality-gate.sh 里找不到 PYCODE 判定块")
    fd, path = tempfile.mkstemp(suffix=".py")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(m.group(1))
    return path


JUDGE = extract_judge()


def report(content="single non-human identity 之类的问题", severity="high",
           path="scripts/code-review.py", files=1, selected=1):
    return {
        "status": "complete",
        "summary": {"files_reviewed": files, "total_tokens": 1000},
        "comments": [{
            "path": path, "severity": severity, "category": "security",
            "start_line": 264, "end_line": 265, "content": content,
        }],
        "manifest": {"coverage": {"selected": ["f%d" % i for i in range(selected)]}},
        "warnings": [],
    }


def run(rep, waivers, fail_sevs="critical,high", rc=0):
    """waivers=None 表示不放豁免文件；字符串则原样写入。"""
    d = tempfile.mkdtemp()
    rp = os.path.join(d, "ocr-report.json")
    json.dump(rep, open(rp, "w", encoding="utf-8"), ensure_ascii=False)
    env = dict(os.environ)
    env.pop("GITHUB_WORKSPACE", None)
    env["OCR_WAIVERS"] = os.path.join(d, "ocr-waivers.json")
    if waivers is not None:
        open(env["OCR_WAIVERS"], "w", encoding="utf-8").write(waivers)
    p = subprocess.run([sys.executable, JUDGE, rp, fail_sevs, str(rc)],
                       capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def waiver(**kw):
    base = {"path": "scripts/code-review.py", "severity": "high",
            "contains": "single non-human identity",
            "reason": "既定方案 0 人工", "expires": "2027-06-30"}
    base.update(kw)
    return json.dumps([base], ensure_ascii=False)


def check(name, got, want, out=""):
    ok = got == want
    print(("  ✓ " if ok else "  ✗ ") + name + f"（exit={got} 期望={want}）")
    if not ok:
        fail.append(name)
        print("    输出尾部：" + out.strip().splitlines()[-3:].__str__())


print("== 豁免能放行 ==")
rc, out = run(report(), waiver())
check("high 命中豁免 → 放行", rc, 0, out)
check("日志里要写明豁免理由", int("豁免 1 条" in out), 1, out)

print("== 缺手续不算豁免 ==")
check("缺 reason → 照拦", run(report(), waiver(reason="  "))[0], 1)
check("缺 expires → 照拦", run(report(), waiver(expires=""))[0], 1)
check("expires 格式错 → 照拦", run(report(), waiver(expires="2026/06/30"))[0], 1)
old = (TODAY.replace(year=TODAY.year - 1)).isoformat()
check("已过期 → 照拦", run(report(), waiver(expires=old))[0], 1)

print("== 不能张冠李戴 ==")
check("严级不同（critical）→ 照拦",
      run(report(severity="critical"), waiver(severity="high"))[0], 1)
check("正文片段对不上 → 照拦",
      run(report(content="completely different issue"), waiver())[0], 1)
check("文件不同 → 照拦",
      run(report(path="scripts/other.py"), waiver())[0], 1)
check("glob 能匹配 → 放行",
      run(report(path="scripts/code-review.py"), waiver(path="scripts/*.py"))[0], 0)

print("== 坏输入 fail-closed ==")
check("豁免文件不是合法 JSON → 照拦", run(report(), "{not json")[0], 1)
check("豁免文件是对象不是数组 → 照拦", run(report(), '{"x":1}')[0], 1)
check("没有豁免文件 → 照拦", run(report(), None)[0], 1)
check("豁免只认 high，critical 另有条目才放",
      run(report(severity="critical"), json.dumps([
          {"path": "scripts/code-review.py", "severity": "high",
           "contains": "single non-human identity", "reason": "r", "expires": "2027-06-30"},
          {"path": "scripts/code-review.py", "severity": "critical",
           "contains": "single non-human identity", "reason": "r", "expires": "2027-06-30"},
      ], ensure_ascii=False))[0], 0)

print("== 不许自己给自己开后门（ocr 第 12 跑指出的真洞） ==")
check("path 写成 * → 不认", run(report(), waiver(path="*"))[0], 1)
check("path 写成 ** → 不认", run(report(), waiver(path="**"))[0], 1)
check("path 空 → 不认", run(report(), waiver(path=""))[0], 1)
check("contains 空且没声明 scope:file → 不认", run(report(), waiver(contains=""))[0], 1)
check("contains 空 + scope:file + high → 认",
      run(report(), waiver(contains="", scope="file"))[0], 0)
check("contains 空 + scope:file + critical → 不认（致命级永不放整文件）",
      run(report(severity="critical"), waiver(severity="critical", contains="", scope="file"))[0], 1)

print("== 豁免不影响其它判定 ==")
check("没指望的严级（low + 阈值 critical,high）本来就放行",
      run(report(severity="low"), None)[0], 0)
check("ocr 自己失败（rc≠0）不会被豁免救活",
      run(report(), waiver(), rc=1)[0], 2)

print()
if fail:
    print(f"✗ 失败 {len(fail)} 项：" + "、".join(fail))
    sys.exit(1)
print("结果：全过")
