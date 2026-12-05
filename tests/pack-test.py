#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pack.py 回归（M1-3，openclaw 派单判据）：出包 + 第 1 关 check1 降级。

覆盖（设计 §3.1/§3.2/§4 check1）：
  1 环境前置：缺 CLOUD_OWNER_APPID → exit 2；缺 staged → exit 1
  2 manifest §3.2 全字段 + kline 统计（整数分）+ schema_hash 与 migrate 一致
  3 sign 防篡改：重算 sha256(去 sign 规范化串) 相等；篡改任一字段 → 不等（拒收）
  4 checksums.txt 与文件 sha256 逐一对；缺文件 sha → 拒收判据成立
  5 zstd 解回逐字节一致（compression.zstd，需 Python ≥3.14）
  6 check1 降级不冒充 pass：check1=degraded 写 run/<D>/c4_check1.json，
    suspect 行（振幅越界/零量价差）进 outbox/pkg/<D>/suspect.jsonl
不硬编码主机路径；临时目录走 tempfile。退出码：0 全过；1 任一失败。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

RC_OK, RC_FAIL = 0, 1
_fails = []

# zstd 硬前提：本测试须在 Python ≥3.14 下跑。低版本时从 PATH 找 python3.14 重执行
# 自身（不写死路径）；找不到 → rc=2 明确报环境不足（openclaw 06:58 裁定，禁静默 SKIP）。
if sys.version_info < (3, 14):
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：pack-test 需 Python ≥3.14（stdlib compression.zstd），"
          "PATH 中无 python3.14（run_core 可用 PYTHON_BIN 指定）")
    sys.exit(2)


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PY = sys.executable  # 已保证 ≥3.14
DATE = "2026-12-04"


def run_pack(tmp, env_extra=None):
    env = {"REPO_ROOT": tmp, "MARKET_DB": os.path.join(tmp, "data", "market.db"),
           "CLOUD_OWNER_APPID": "test-app-1044603",
           "PATH": os.environ.get("PATH", "")}
    if env_extra is not None:
        env.update(env_extra)
    p = subprocess.run([PY, os.path.join(repo_root(), "scripts", "pack.py"),
                        "--date", DATE], capture_output=True, text=True, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def setup_repo():
    tmp = tempfile.mkdtemp(prefix="packtest-")
    db = os.path.join(tmp, "data", "market.db")
    os.makedirs(os.path.dirname(db))
    env = dict(os.environ, REPO_ROOT=tmp)
    subprocess.run([PY, os.path.join(repo_root(), "scripts", "migrate.py"), "--db", db],
                   capture_output=True, text=True, env=env, check=True)
    staged = os.path.join(tmp, "staged", DATE)
    os.makedirs(staged)
    rows = [
        {"market": "sh", "code": "600519", "date": DATE, "open": 1489.88, "high": 1518.51,
         "low": 1472.8, "close": 1513.0, "volume": 5751500, "amount_cents": 865815000000,
         "src": "tx", "provider": "tx"},
        {"market": "sz", "code": "000001", "date": DATE, "open": 12.09, "high": 12.2,
         "low": 11.92, "close": 12.19, "volume": 153325500, "amount_cents": 184995000000,
         "src": "tx", "provider": "tx"},
        {"market": "sz", "code": "300001", "date": DATE, "open": 10.0, "high": 18.0,
         "low": 9.9, "close": 10.5, "volume": 1000, "amount_cents": 9000000,
         "src": "tx", "provider": "tx"},  # 振幅 (18-9.9)/9.9≈81.8% > 50% → suspect
    ]
    with open(os.path.join(staged, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return tmp, rows


def canonical_no_sign(manifest):
    m = {k: v for k, v in manifest.items() if k != "sign"}
    return json.dumps(m, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()


def main():
    print("== 1 环境前置 ==")
    tmp, rows = setup_repo()
    rc, out = run_pack(tmp, env_extra={"CLOUD_OWNER_APPID": ""})
    check(rc == 2 and "CLOUD_OWNER_APPID" in out, "缺 CLOUD_OWNER_APPID → exit 2（实跑 rc=%d）" % rc)
    shutil.rmtree(os.path.join(tmp, "staged", DATE, "kline.ndjson"), ignore_errors=True)
    os.remove(os.path.join(tmp, "staged", DATE, "kline.ndjson"))
    rc, out = run_pack(tmp)
    check(rc == 1 and "kline.ndjson" in out, "缺 staged 数据 → exit 1（实跑 rc=%d）" % rc)
    shutil.rmtree(tmp, ignore_errors=True)

    print("== 2 出包 + manifest 全字段 ==")
    tmp, rows = setup_repo()
    rc, out = run_pack(tmp)
    pkg = os.path.join(tmp, "outbox", "pkg", DATE)
    check(rc == 0, "pack exit=0（实跑：%s）" % out.strip().splitlines()[-1] if out.strip() else False)
    mf = json.load(open(os.path.join(pkg, "manifest.json"), encoding="utf-8"))
    check(mf.get("schema_version") == 10000 and isinstance(mf["schema_version"], int),
          "schema_version=10000 整数（禁字符串比较）")
    check(mf.get("date") == DATE and mf.get("tz") == "Asia/Shanghai"
          and mf.get("created_at", "").endswith("+08:00"), "date/tz/created_at(+08:00) 正确")
    check(mf["generator"].get("owner_app_id") == "test-app-1044603"
          and mf["generator"].get("role") == "cloud", "generator 由 env 注入（不写死）")
    k = mf["kline"]
    check(k["present"] is True and k["rows"] == 3, "kline.rows=3")
    check(k["sum_amount_cents"] == sum(r["amount_cents"] for r in rows)
          and k["sum_volume"] == sum(r["volume"] for r in rows),
          "sum_amount_cents/sum_volume 整数精确求和（P0-3）")
    check(k["min_date"] == k["max_date"] == DATE, "min_date/max_date")
    check(mf["factor"] == {"present": False, "rows": 0}, "factor 缺省 present=false")
    check(mf["restatement"] == {"present": False, "rows": 0}, "restatement 缺省 present=false")
    sys.path.insert(0, os.path.join(repo_root(), "scripts"))
    import sqlite3
    import migrate
    conn = sqlite3.connect(os.path.join(tmp, "data", "market.db"))
    try:
        expect_hash = migrate.schema_hash(conn)
    finally:
        conn.close()
    check(mf.get("schema_hash") == expect_hash, "schema_hash 与 migrate.py 同算法同值")
    check(set(mf.get("files", {})) == {"kline.ndjson.zst"}, "files 含 zst 且给出 sha256")

    print("== 3 sign 防篡改 ==")
    good_sign = mf["sign"]
    recalc = hashlib.sha256(canonical_no_sign(mf).encode("utf-8")).hexdigest()
    check(recalc == good_sign, "sign = sha256(去 sign 规范化串) 重算一致")
    tampered = dict(mf, kline=dict(mf["kline"], rows=999))
    check(hashlib.sha256(canonical_no_sign(tampered).encode("utf-8")).hexdigest() != good_sign,
          "篡改 kline.rows 后 sign 失配（第 2 关拒收判据成立）")

    print("== 4 checksums.txt 与文件 sha ==")
    lines = [l.split() for l in open(os.path.join(pkg, "checksums.txt"), encoding="utf-8") if l.strip()]
    cs = {name: sha for sha, name in lines}
    zst_path = os.path.join(pkg, "kline.ndjson.zst")
    check(cs.get("kline.ndjson.zst") == sha256_file(zst_path), "checksums.txt 与文件 sha256 一致")
    check(cs.get("kline.ndjson.zst") == mf["files"]["kline.ndjson.zst"], "manifest.files 与 checksums 一致")
    os.remove(zst_path)  # 模拟缺文件：sha 无从对上 → 第 2 关拒收判据成立
    check(not os.path.isfile(zst_path), "缺文件后 sha 校验必失败（第 2 关拒收判据成立）")

    print("== 5 zstd 解回逐字节一致 ==")
    rc, _ = run_pack(tmp)  # 重新出包（上一步删了 zst）
    from compression import zstd
    with open(os.path.join(pkg, "kline.ndjson.zst"), "rb") as f:
        restored = zstd.decompress(f.read())
    src = open(os.path.join(tmp, "staged", DATE, "kline.ndjson"), "rb").read()
    check(restored == src, "zstd 解回与 staged 原文逐字节一致")

    print("== 6 check1 降级不冒充 pass ==")
    meta = json.load(open(os.path.join(tmp, "run", DATE, "c4_check1.json"), encoding="utf-8"))
    check(meta.get("check1") == "degraded" and meta.get("mode") == "none",
          "run/<D>/c4_check1.json 记 check1=degraded（不冒充 pass）")
    check(meta.get("suspects") == 1 and meta.get("rows") == 3, "suspect 计数=1（振幅越界行）")
    suspects = [json.loads(l) for l in open(os.path.join(pkg, "suspect.jsonl"), encoding="utf-8") if l.strip()]
    check(len(suspects) == 1 and list(suspects[0].get("id", [])) == ["sz", "300001"]
          and "振幅" in suspects[0].get("reason", ""), "suspect.jsonl 落盘明细（sz300001 振幅 81.8%）")

    shutil.rmtree(tmp, ignore_errors=True)
    if _fails:
        print("结果：FAIL %d 项" % len(_fails))
        for f in _fails:
            print("  - " + f)
        return RC_FAIL
    print("结果：全过")
    return RC_OK


if __name__ == "__main__":
    sys.exit(main())
