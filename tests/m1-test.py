#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M1-2 回归：C1-C3 管道（collect/normalize/load）单元 + 端到端。

覆盖（设计 §9 / §6，openclaw C1 裁定的单位换算）：
  1 单元 · parse_code_token：代码归位（6→sh、0/3→sz、43/83/87/88/92→bj）
  2 单元 · parse_qt_response：手→股 ×100、万元→分 ×10000×100、
    时间戳非目标日拒采（旧数据冒充）、停牌占位、短 payload
  3 单元 · tdx .day 解析：价格 /100、amount 元→分、停牌占位拒收
  4 端到端 T01：合成 tx ndjson → migrate → normalize → load×3，行数/内容不变
  5 端到端 T03：staged 含重复主键 → DO NOTHING，无主键冲突异常
不硬编码主机路径；临时目录走 tempfile。退出码：0 全过；1 任一失败。
"""
import json
import os
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

RC_OK, RC_FAIL = 0, 1
_fails = []


def check(cond, label):
    print(("  \u2713 " if cond else "  \u2717 ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_py(script, args, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, os.path.join(repo_root(), "scripts", script)] + args,
                       capture_output=True, text=True, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def qt_payload(date, ts=None, name="合成股", price=10.0, lots=5.0, wan_amt=5000.0,
               zero=False, short=False):
    """构造 qt.gtimg.cn 单只响应段（GBK 编码由调用方处理）。"""
    if short:
        return 'v_sz000001="合成~000001~"'
    fields = ["51", name, "000001", "0" if zero else str(price),
              "0" if zero else str(price), "0" if zero else str(price)]
    while len(fields) < 30:
        fields.append("")
    fields.append(ts or (date.replace("-", "") + "160000"))  # [30] 时间戳
    fields += [str(price), str(price)]                         # [31][32] 涨跌/涨跌幅
    fields += ["0" if zero else str(price),                     # [33] 高
               "0" if zero else str(price),                     # [34] 低
               "", str(lots), str(wan_amt)]                     # [36] 量(手) [37] 额(万元)
    while len(fields) < 40:
        fields.append("")
    return 'v_sz000001="' + "~".join(fields) + '"'


def main():
    if sys.version_info < (3, 9):
        print("环境不足：需 Python>=3.9")
        return 2

    import collect as c1
    import normalize as c2

    print("== 1 单元 · parse_code_token 代码归位 ==")
    check(c1.parse_code_token("sh600519") == ("sh", "600519"), "sh600519 → (sh,600519)")
    check(c1.parse_code_token("600519") == ("sh", "600519"), "600519 → 60 开头上交所")
    check(c1.parse_code_token("688981") == ("sh", "688981"), "688981 → 68 开头上交所")
    check(c1.parse_code_token("000001") == ("sz", "000001"), "000001 → 深交所")
    check(c1.parse_code_token("300750") == ("sz", "300750"), "300750 → 深交所")
    check(c1.parse_code_token("920992") == ("bj", "920992"), "920992 → 北交所")
    check(c1.parse_code_token("600519.SH") is None, "非法 token → None")

    print("== 2 单元 · parse_qt_response 单位换算与拒采 ==")
    body = qt_payload("2026-12-04", price=10.0, lots=5.0, wan_amt=5000.0)
    rows, missing, errors = c1.parse_qt_response(body.encode("gbk"), "2026-12-04")
    check(len(rows) == 1 and rows[0]["volume"] == 500, "量 手→股 ×100（5 手 → 500 股）")
    check(rows and rows[0]["amount_cents"] == 5000 * 10000 * 100, "额 万元→分 ×10000×100")
    check(rows and rows[0]["open"] == 10.0 and rows[0]["close"] == 10.0, "OHLC 直接取数")
    check(rows and rows[0]["market"] == "sz" and rows[0]["code"] == "000001", "market/code 解析")

    rows, missing, errors = c1.parse_qt_response(
        qt_payload("2026-12-04", ts="20261130160000").encode("gbk"), "2026-12-04")
    check(not rows and len(errors) == 1, "时间戳非目标日 → 拒采（旧数据冒充）")

    rows, missing, errors = c1.parse_qt_response(
        qt_payload("2026-12-04", zero=True).encode("gbk"), "2026-12-04")
    check(not rows and missing == ["sz000001"], "停牌占位（价 0）→ missing 不采")

    rows, missing, errors = c1.parse_qt_response(
        qt_payload("2026-12-04", short=True).encode("gbk"), "2026-12-04")
    check(not rows and missing == ["sz000001"], "短 payload（退市占位）→ missing")

    print("== 3 单元 · tdx .day 解析 ==")
    tmp = tempfile.mkdtemp(prefix="m1test-")
    date = "2026-12-04"
    vip = os.path.join(tmp, "raw", date, "vipdoc", "sz", "lday")
    os.makedirs(vip)
    rec = struct.Struct("<IIIIIfII")
    with open(os.path.join(vip, "sz000001.day"), "wb") as f:
        f.write(rec.pack(20261204, 1000, 1010, 990, 1005, 123.45, 560000, 0))
        f.write(rec.pack(20261203, 990, 1000, 980, 1000, 120.0, 500000, 0))   # 非目标日，跳过
        f.write(rec.pack(20261204, 0, 0, 0, 0, 0.0, 0, 0))                      # 停牌占位，拒收
    rejects = []
    rows = c2.normalize_tdx(tmp, date, "tdx", rejects)
    check(len(rows) == 1, "只取目标日记录（3 条里 1 条入行）")
    check(rows and (rows[0]["open"], rows[0]["high"], rows[0]["low"], rows[0]["close"])
          == (10.0, 10.1, 9.9, 10.05), "价格 int /100 换算正确")
    check(rows and rows[0]["amount_cents"] == 12345, "amount 元→分 ×100（123.45 元 → 12345 分）")
    check(rows and rows[0]["volume"] == 560000 and rows[0]["src"] == "tdx", "volume 原样（股）、src=tdx")
    check(rows and rows[0]["provider"] == "tdx", "provider 与 src 同源显式写入（tdx/tdx）")
    check(len(rejects) == 1 and "停牌" in rejects[0]["reason"], "停牌占位整行进 reject.jsonl")

    print("== 4 端到端 · T01 连跑 3 次结果不变 ==")
    tmp = tempfile.mkdtemp(prefix="m1test-e2e-")
    date = "2026-12-04"
    # 合成 tx ndjson（含一条日期不符的脏行，进 reject）
    tx_dir = os.path.join(tmp, "raw", date, "tx")
    os.makedirs(tx_dir)
    lines = [
        json.dumps({"market": "sh", "code": "600519", "date": date,
                   "open": 1489.88, "high": 1518.51, "low": 1472.8, "close": 1513.0,
                   "volume": 5751500, "amount_cents": 865815000000}),
        json.dumps({"market": "sz", "code": "000001", "date": date,
                   "open": 12.09, "high": 12.2, "low": 11.92, "close": 12.19,
                   "volume": 153325500, "amount_cents": 184995000000}),
        json.dumps({"market": "sz", "code": "000002", "date": "2026-11-30",
                   "open": 9.0, "high": 9.5, "low": 8.9, "close": 9.4,
                   "volume": 1000, "amount_cents": 900000}),
    ]
    with open(os.path.join(tx_dir, "kline.ndjson"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    db = os.path.join(tmp, "data", "market.db")
    os.makedirs(os.path.dirname(db))
    env = {"REPO_ROOT": tmp, "MARKET_DB": db}
    rc, _ = run_py("migrate.py", ["--db", db], env)
    check(rc == 0, "migrate 建库 exit=0")
    rc, out = run_py("normalize.py", ["--date", date], env)
    check(rc == 0 and "rows=2" in out and "rejects=1" in out,
          "normalize：2 行入 staged、1 条脏行进 reject（实跑：%s）" % out.strip())
    staged = os.path.join(tmp, "staged", date, "kline.ndjson")
    first = open(staged, encoding="utf-8").read()
    # 给 staged 追加重复主键（T03 素材）
    dup = json.loads(first.strip().splitlines()[0])
    with open(staged, "a", encoding="utf-8") as f:
        f.write(json.dumps(dup) + "\n")
    rc1, out1 = run_py("load.py", ["--date", date, "--db", db], env)
    rc2, out2 = run_py("load.py", ["--date", date, "--db", db], env)
    rc3, out3 = run_py("load.py", ["--date", date, "--db", db], env)
    check(rc1 == rc2 == rc3 == 0, "load×3 全部 exit=0")
    check("inserted=2" in out1 and "ignored=1" in out1,
          "首跑 inserted=2 ignored=1（重复主键 DO NOTHING）")
    check("inserted=0" in out2 and "inserted=0" in out3, "第 2/3 跑 inserted=0（幂等）")
    check("pk_conflict_exceptions=0" in (out1 + out2 + out3), "T03：重复主键无异常（恒 0）")

    import sqlite3
    conn = sqlite3.connect(db)
    try:
        n = conn.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
        snap = conn.execute(
            "SELECT market, code, close, volume, amount_cents, src "
            "FROM daily_kline ORDER BY code").fetchall()
    finally:
        conn.close()
    check(n == 2, "T01：库内行数恒 2（重复不新增）")
    check(snap == [("sz", "000001", 12.19, 153325500, 184995000000, "tx"),
                   ("sh", "600519", 1513.0, 5751500, 865815000000, "tx")],
          "T01：内容与首次入库一致（无覆盖）")
    conn = sqlite3.connect(db)
    try:
        sp = conn.execute("SELECT DISTINCT src, provider FROM daily_kline").fetchall()
    finally:
        conn.close()
    check(sp == [("tx", "tx")], "入库后 SELECT DISTINCT src,provider = tx/tx（openclaw P1）")
    st = json.load(open(os.path.join(tmp, "run", date, "c3_load.json")))
    check(st.get("rows") == 3 and st.get("inserted") == 0, "run/<D>/c3_load.json 状态正确")

    print("== 5 单元 · refill_missing 单只补齐（openclaw 裁定⑤） ==")
    good = qt_payload("2026-12-04", price=14.75).encode("gbk")
    suspended = qt_payload("2026-12-04", zero=True).encode("gbk")
    calls = []

    def fake_get(url, retries=3, referer=None):
        calls.append(url)
        if "sh603213" in url:
            return good           # 批量缺行，单只能补上
        if "sz000002" in url:
            return suspended      # 停牌，单只重试仍缺
        raise RuntimeError("网络失败")

    _orig_get = c1.http_get
    c1.http_get = fake_get
    try:
        r_rows, still = c1.refill_missing(["sh603213", "sz000002", "sh600519"],
                                          "2026-12-04", log=lambda *_: None)
    finally:
        c1.http_get = _orig_get
    check(len(r_rows) == 1 and r_rows[0]["market"] == "sz" and r_rows[0]["close"] == 14.75,
          "批量缺行品种单只补拉成功入行")
    check(still == ["sz000002", "sh600519"],
          "停牌占位与网络失败品种维持 missing（实得 %s）" % still)
    check(len(calls) == 5, "成功 1 次 + 停牌 2 次 + 网络失败 2 次 = 5 次封顶（实调 %d 次）" % len(calls))

    print("== 6 端到端 · 清洗负例 ==")
    bad = os.path.join(tmp, "raw", date, "tx", "kline.ndjson")
    with open(bad, "w", encoding="utf-8") as f:
        f.write(json.dumps({"market": "xx", "code": "600519", "date": date,
                            "open": 1, "high": 1, "low": 1, "close": 1,
                            "volume": 1, "amount_cents": 1}) + "\n")
        f.write("{not json}\n")
    rc, out = run_py("normalize.py", ["--date", date], env)
    check(rc == 0 and "rows=0" in out and "rejects=2" in out,
          "非法 market + 非法 JSON 均 reject 不中断（实跑：%s）" % out.strip())

    print("== 7 端到端 · staged 缺 src 拒载（openclaw P1） ==")
    with open(staged, "w", encoding="utf-8") as f:
        row = json.loads(first.strip().splitlines()[0])
        row.pop("src")
        row.pop("provider")
        f.write(json.dumps(row) + "\n")
    rc, out = run_py("load.py", ["--date", date, "--db", db], env)
    check(rc != 0 and "缺 src" in out, "缺 src 的 staged 行拒载报错，不落库（实跑 rc=%d）" % rc)

    print("== 7b 端到端 · 约束违规坏行不静默吞（门禁 high 修复） ==")
    # 非法 market（CHECK market IN）+ 负 amount（CHECK ≥0）：应整批 FAIL 而非静默丢行
    bad_rows = [json.loads(first.strip().splitlines()[0]),
                {"market": "xx", "code": "600000", "date": date,
                 "open": 10.0, "high": 10.0, "low": 9.9, "close": 10.0,
                 "volume": 100, "amount_cents": -1, "src": "tx"},
                {"market": "sh", "code": "600001", "date": date,
                 "open": 10.0, "high": 10.0, "low": 9.9, "close": 10.0,
                 "volume": 100, "amount_cents": 1000, "src": "tx"}]
    with open(staged, "w", encoding="utf-8") as f:
        for r in bad_rows:
            f.write(json.dumps(r) + "\n")
    rc, out = run_py("load.py", ["--date", date, "--db", db], env)
    check(rc != 0 and "约束违规" in out, "负 amount/非法 market → FAIL 拒载不静默吞（实跑 rc=%d）" % rc)
    conn = sqlite3.connect(db)
    try:
        n2 = conn.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0]
        pkn = conn.execute("SELECT COUNT(*) FROM daily_kline WHERE code='600001'").fetchone()[0]
    finally:
        conn.close()
    check(n2 == 2 and pkn == 0, "违规批次整体未落库（好行也不进，fail loud）")
    # PK 重复仍 0 新增（复跑正常 staged）
    with open(staged, "w", encoding="utf-8") as f:
        f.write(first)
        f.write(json.dumps(json.loads(first.strip().splitlines()[0])) + "\n")
    rc, out = run_py("load.py", ["--date", date, "--db", db], env)
    check(rc == 0 and "inserted=0" in out, "PK 重复仍 0 新增（DO NOTHING 语义保留）")

    print("== 8 单元 · 环境变量覆盖域名（openclaw P2） ==")
    import importlib
    os.environ["TX_API_BASE"] = "http://qt.example.invalid/q="
    os.environ["SINA_API_BASE"] = "http://sina.example.invalid"
    os.environ["SINA_REFERER"] = "http://ref.example.invalid"
    try:
        importlib.reload(c1)
        check(c1.TX_QT_URL == "http://qt.example.invalid/q=", "TX_API_BASE 覆盖 TX_QT_URL")
        check(c1.SINA_LIST_URL.startswith("http://sina.example.invalid/"), "SINA_API_BASE 覆盖 SINA_LIST_URL")
        check(c1.SINA_REFERER == "http://ref.example.invalid", "SINA_REFERER 环境变量覆盖")
        check("qt.gtimg.cn" not in c1.TX_QT_URL, "默认域名未残留在覆盖值中")
    finally:
        for k in ("TX_API_BASE", "SINA_API_BASE", "SINA_REFERER"):
            os.environ.pop(k, None)
        importlib.reload(c1)

    import shutil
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
