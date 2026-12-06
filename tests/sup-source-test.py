#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2-2 回归：TuShare 补充源接入 + normalizer 版本化 + 双源比对。

覆盖（派单 12-派单-M2-2-豆包.md 验收判据 1-6 的可本地部分；判据 7 真实拉取
待 TUSHARE_TOKEN 到位后在云主机补测，artifacts/M2/sup-source.md 记录）：
  1 缺 TUSHARE_TOKEN → exit 2「环境不足」，不产空包（判据 3）
  2 mock 后端 code≠0 → exit 1 原样报错误码，不伪造（判据 4）
  3 mock 正常 daily → raw 落盘：ts_code→market 映射（SZ/SH/BJ）、
    vol 手→股 ×100、amount 千元→分 ×100000（字段映射判据）
  4 adj_factor 只采集落 raw/；后端错误原样 WARN、daily 行保留（M2-3 口径）
  5 normalize：tushare 行 src/provider=tushare + normalizer_version；
    staged 按源分文件（openclaw 00:53 裁定）：kline.ndjson 只装权威通道行
    （PK 天然唯一）、tushare 行独立落 kline_tushare.ndjson 永不并入；
    normalize_meta.json 版本+映射表+双文件字段（判据 5）
  6 pack 双源比对：close 差 1% 只进 suspect 不整包拒收；amount 0.06% 进
    0.04% 不进；一致场景 suspect=0（判据 1/2）
  7 包内容=权威行（tx 优先 + tushare 补缺），manifest.kline.rows/srcs 正确
  8 TUSHARE_API_BASE 环境变量覆盖生效（mock 即证明）
  8b 分文件全链路（openclaw 00:53 第 3 点四条断言）：tushare 补缺行经
    pack 出包 → verify R-3d 不报包内重复 → apply 落独立库
    SELECT DISTINCT 含 tushare/tushare → reconcile export(pkg) 与 daily 差 0
不硬编码主机路径；临时目录走 tempfile。退出码：0 全过；1 任一失败。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

_fails = []


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_py(script, args, env_extra=None, root=None):
    env = dict(os.environ)
    env.pop("TUSHARE_TOKEN", None)
    env.pop("SOURCE_CROSSCHECK", None)
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, os.path.join(root or repo_root(), "scripts", script)] + args,
                       capture_output=True, text=True, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def ts_daily_items(date):
    """合成 TuShare daily 响应 items（fields 对齐官方文档）。"""
    ymd = date.replace("-", "")
    return [
        ["000001.SZ", ymd, 8.75, 8.85, 8.69, 8.70, 8.72, -0.02, -0.23,
         525152.77, 460697.377],          # vol 手 / amount 千元
        ["600000.SH", ymd, 10.0, 10.2, 9.9, 10.1, 10.05, 0.05, 0.5,
         300000.0, 300000.0],
        ["920009.BJ", ymd, 20.0, 20.5, 19.8, 20.2, 20.0, 0.2, 1.0,
         1000.0, 2000.5],
    ]


class MockTS(BaseHTTPRequestHandler):
    af_code, af_msg = 0, None

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        api = body.get("api_name")
        if api == "daily":
            data = {"fields": ["ts_code", "trade_date", "open", "high", "low", "close",
                               "pre_close", "change", "pct_chg", "vol", "amount"],
                    "items": ts_daily_items(DATE)}
        elif api == "adj_factor":
            if MockTS.af_code != 0:
                self._send({"code": MockTS.af_code, "msg": MockTS.af_msg})
                return
            data = {"fields": ["ts_code", "trade_date", "adj_factor"],
                    "items": [["000001.SZ", DATE.replace("-", ""), 108.031]]}
        else:
            data = {}
        self._send({"code": 0, "msg": None, "data": data})

    def _send(self, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


DATE = "2026-12-07"


def kline_row(market, code, close, amt, src, date=DATE):
    return {"market": market, "code": code, "date": date,
            "open": close, "high": close, "low": close, "close": close,
            "volume": 1000, "amount_cents": amt, "src": src, "provider": src,
            "normalizer_version": "test"}


def zst_decompress(path):
    import compression.zstd as zstd
    with open(path, "rb") as f:
        return zstd.decompress(f.read()).decode("utf-8")


def main():
    root = tempfile.mkdtemp(prefix="m22-")
    db = os.path.join(root, "data", "market.db")
    os.makedirs(os.path.dirname(db))
    rc, out = run_py("migrate.py", ["--db", db], {"REPO_ROOT": root})
    check(rc == 0, "S0 migrate 建库 rc=0")
    env_pack = {"REPO_ROOT": root, "MARKET_DB": db, "CLOUD_OWNER_APPID": "test-m22"}

    print("§1 缺 TUSHARE_TOKEN → exit 2（判据 3，不静默不空包）")
    rc, out = run_py("collect.py", ["--date", DATE, "--src", "tushare"], {"REPO_ROOT": root})
    check(rc == 2, "rc=2")
    check("环境不足" in out and "TUSHARE_TOKEN" in out, "输出明确环境不足")
    check(not os.path.exists(os.path.join(root, "raw", DATE, "tushare")),
          "不产生 raw 产物（无空包）")

    print("§2 mock：正常 daily + adj_factor（判据 7 前置：映射与单位）")
    srv = HTTPServer(("127.0.0.1", 0), MockTS)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    rc, out = run_py("collect.py", ["--date", DATE, "--src", "tushare"],
                     {"REPO_ROOT": root, "TUSHARE_TOKEN": "tok-mock",
                      "TUSHARE_API_BASE": base})
    check(rc == 0, f"rc=0（TUSHARE_API_BASE 覆盖生效，§8）: {out.strip()[-120:]}")
    raw_f = os.path.join(root, "raw", DATE, "tushare", "kline.ndjson")
    rows = [json.loads(l) for l in open(raw_f, encoding="utf-8") if l.strip()]
    check(len(rows) == 3, "3 行落盘")
    by = {(r["market"], r["code"]): r for r in rows}
    check(("sz", "000001") in by and ("sh", "600000") in by and ("bj", "920009") in by,
          "ts_code 后缀映射 SZ→sz/SH→sh/BJ→bj")
    r1 = by[("sz", "000001")]
    check(r1["close"] == 8.70, "close 元直取")
    check(r1["volume"] == 52515277, "vol 手→股 ×100（525152.77→52515277）")
    check(r1["amount_cents"] == 46069737700, "amount 千元→分 ×100000")
    af = [json.loads(l) for l in open(os.path.join(root, "raw", DATE, "tushare",
                                                   "adj_factor.ndjson"), encoding="utf-8") if l.strip()]
    check(len(af) == 1 and af[0]["adj_factor"] == 108.031, "adj_factor 只采集落 raw/（M2-3 口径）")
    check(json.load(open(os.path.join(root, "run", DATE, "c1_collect.json")))["src"] == "tushare",
          "c1_collect.json 记 src=tushare")

    print("§3 mock：daily 后端错误 → 原样报错误码 exit 1（判据 4，不伪造）")
    MockTS.af_code = 0
    orig = MockTS.do_POST

    def err_daily(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("api_name") == "daily":
            self._send({"code": 401, "msg": "抱歉，您没有访问该接口的权限"})
            return
        orig(self)
    MockTS.do_POST = err_daily
    rc, out = run_py("collect.py", ["--date", DATE, "--src", "tushare"],
                     {"REPO_ROOT": root, "TUSHARE_TOKEN": "tok-mock",
                      "TUSHARE_API_BASE": base})
    check(rc == 1, "rc=1")
    check("code=401" in out and "没有访问该接口的权限" in out, "原样报出 code/msg")
    MockTS.do_POST = orig

    print("§4 mock：adj_factor 后端错误 → WARN 原样报、daily 行保留")
    MockTS.af_code, MockTS.af_msg = 402, "积分不足"
    rc, out = run_py("collect.py", ["--date", DATE, "--src", "tushare"],
                     {"REPO_ROOT": root, "TUSHARE_TOKEN": "tok-mock",
                      "TUSHARE_API_BASE": base})
    check(rc == 0, "daily 成功整体 rc=0")
    check("code=402" in out and "积分不足" in out, "adj_factor 错误原样 WARN")
    check(sum(1 for l in open(raw_f, encoding="utf-8") if l.strip()) == 3,
          "daily 行已落盘保留（不伪造因子）")
    MockTS.af_code, MockTS.af_msg = 0, None

    print("§5 normalize：tushare 行分文件入 staged + 版本化（判据 5，openclaw 00:53）")
    # staged：tx 200 只 + tushare 同 200 只 + 1 只补缺（bj920009）；
    # 000001 close 差 1%（进 suspect）、600000 amount 差 0.06%（进 suspect）。
    # 样本 201 行让 suspect=2 ≤ 1% 比例阻断线（不误杀判据：单条差异不整包拒收）
    os.makedirs(os.path.join(root, "raw", DATE, "tx"), exist_ok=True)
    tx_rows, ts_rows = [], []
    for i in range(1, 201):
        code = f"60{i:04d}"
        close, amt = 10.0 + i * 0.1, 1_000_000_00 * i
        tx_rows.append(kline_row("sh", code, close, amt, "tx"))
        ts_rows.append(kline_row("sh", code, close, amt, "tushare"))
    tx_rows[0] = kline_row("sh", "600001", 10.1 * 1.01, 100000000, "tx")   # close 差 1%
    ts_rows[0] = kline_row("sh", "600001", 10.1, 100000000, "tushare")
    ts_rows[1] = kline_row("sh", "600002", 10.2, int(200000000 * 1.0006), "tushare")  # amount 差 0.06%
    ts_rows.append(kline_row("bj", "920009", 20.2, 200050000, "tushare"))  # 补缺
    def dump(path, rows):
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({k: v for k, v in r.items()
                                    if k not in ("src", "provider", "normalizer_version")}) + "\n")
    staged = os.path.join(root, "staged", DATE)
    dump(os.path.join(root, "raw", DATE, "tx", "kline.ndjson"), tx_rows)
    dump(raw_f, ts_rows)
    rc, out = run_py("normalize.py", ["--date", DATE], {"REPO_ROOT": root})
    check(rc == 0, f"rc=0: {out.strip()[-120:]}")
    # 分文件断言（openclaw 00:53）：权威文件 PK 天然唯一；tushare 独立文件
    arows = [json.loads(l) for l in open(os.path.join(staged, "kline.ndjson"),
                                         encoding="utf-8") if l.strip()]
    srows = [json.loads(l) for l in open(os.path.join(staged, "kline_tushare.ndjson"),
                                         encoding="utf-8") if l.strip()]
    akeys = [(r["market"], r["code"], r["date"]) for r in arows]
    check(len(arows) == 200 and {r["src"] for r in arows} == {"tx"},
          "kline.ndjson 200 行全 tx（权威文件永不并入 tushare 行）")
    check(len(akeys) == len(set(akeys)), "kline.ndjson (market,code,date) 唯一（R-3d 根因消除）")
    skeys = [(r["market"], r["code"], r["date"]) for r in srows]
    check(len(srows) == 201 and {r["src"] for r in srows} == {"tushare"},
          "kline_tushare.ndjson 201 行全 tushare（含补缺 bj920009）")
    check(len(skeys) == len(set(skeys)), "kline_tushare.ndjson 自身 PK 唯一")
    check(all(r["provider"] == "tushare" for r in srows), "tushare 行 provider=tushare")
    check(all(r.get("normalizer_version") for r in arows + srows), "每行带 normalizer_version")
    meta = json.load(open(os.path.join(staged, "normalize_meta.json"), encoding="utf-8"))
    check(meta["normalizer_version"] == "1.1.0" and "tushare" in meta["source_field_maps"],
          "meta 版本号 + 映射表可追溯")
    check(meta["rows_by_src"] == {"tx": 200, "tushare": 201, "tdx_or_manual": 0}, "rows_by_src 计数")
    check(meta["authoritative_file"] == f"staged/{DATE}/kline.ndjson"
          and meta["supplementary_file"] == f"staged/{DATE}/kline_tushare.ndjson",
          "meta 记 authoritative_file/supplementary_file")

    print("§6 pack 双源比对：不误杀 + 阈值（判据 1/2）")
    rc, out = run_py("pack.py", ["--date", DATE], env_pack)
    check(rc == 0, "close 差 1% 单条差异 → 出包正常（不整包拒收）")
    c1 = json.load(open(os.path.join(root, "run", DATE, "c4_check1.json"), encoding="utf-8"))
    sus = [json.loads(l) for l in open(os.path.join(root, "outbox", "pkg", DATE,
                                                    "suspect.jsonl"), encoding="utf-8") if l.strip()]
    ids = [tuple(s["id"]) for s in sus if s["reason"].startswith("双源")]
    check(("sh", "600001") in ids, "close 差 1% → 该品种进 suspect")
    check(("sh", "600003") not in ids, "一致品种不进 suspect")
    check(c1["dual_source"]["compared"] == 200, "可比对 200 对（补缺行 920009 不比）")
    # amount 差 0.06% 进 / 0.04% 不进
    check(len([s for s in sus if s["reason"] == "双源 amount 差异"]) == 1,
          "amount 差 0.06% 进 suspect")
    ts2 = list(ts_rows)
    ts2[1] = kline_row("sh", "600002", 10.2, int(200000000 * 1.0004), "tushare")  # 0.04% 不进
    dump(raw_f, ts2)
    run_py("normalize.py", ["--date", DATE], {"REPO_ROOT": root})
    rc, out = run_py("pack.py", ["--date", DATE], env_pack)
    sus = [json.loads(l) for l in open(os.path.join(root, "outbox", "pkg", DATE,
                                                    "suspect.jsonl"), encoding="utf-8") if l.strip()]
    amt_sus = [s for s in sus if s["reason"] == "双源 amount 差异"]
    check(rc == 0 and len(amt_sus) == 0, "amount 差 0.04% 不进 suspect（B10 容差内）")
    # 完全一致场景
    ts3 = list(ts_rows)
    ts3[0] = kline_row("sh", "600001", 10.1 * 1.01, 100000000, "tushare")  # 与 tx 一致
    ts3[1] = kline_row("sh", "600002", 10.2, 200000000, "tushare")         # 与 tx 一致
    dump(raw_f, ts3)
    run_py("normalize.py", ["--date", DATE], {"REPO_ROOT": root})
    rc, out = run_py("pack.py", ["--date", DATE], env_pack)
    sus = [json.loads(l) for l in open(os.path.join(root, "outbox", "pkg", DATE,
                                                    "suspect.jsonl"), encoding="utf-8") if l.strip()]
    check(rc == 0 and len(sus) == 0, "双源一致场景 suspect=0（判据 1）")

    print("§6b 两套计数分开（openclaw 00:36 裁定）：跨源不参与 blocked、同源阻断零削弱")
    # ① 60 条跨源 amount 差异（0.05% 量级）→ 包正常出、dual_suspects=60、blocked=false
    ts4 = list(ts_rows)
    for i in range(60):
        code = f"60{i:04d}"
        ts4[i] = kline_row("sh", code, 10.0 + i * 0.1,
                           int((1_000_000_00 * i) * 1.0006), "tushare")
    dump(raw_f, ts4)
    run_py("normalize.py", ["--date", DATE], {"REPO_ROOT": root})
    rc, out = run_py("pack.py", ["--date", DATE], env_pack)
    c4b = json.load(open(os.path.join(root, "run", DATE, "c4_check1.json"),
                         encoding="utf-8"))
    check(rc == 0 and c4b["dual_source"]["suspects"] == 60 and c4b["blocked"] is False
          and c4b["suspects"] == 0,
          "60 条跨源精度差（0.05% 量级）→ 包正常出 dual=60 blocked=false（不整包拒收）")
    # ② 同源 suspect 60 条（日内涨跌 40% > 30% 上限）→ 仍阻断（原口径零削弱）
    # 独立日期直接构造 staged（纯同源场景：无 tushare 文件、不经 normalize）
    D2 = "2026-12-05"
    stagedD2 = os.path.join(root, "staged", D2)
    os.makedirs(stagedD2, exist_ok=True)
    tx5 = []
    for i in range(60):
        r = kline_row("sh", f"60{i:04d}", 14.0, 1_000_000_00 * i, "tx")  # close=14
        r["open"] = 10.0
        r["low"], r["high"] = 10.0, 14.0                                   # 涨跌 40%
        tx5.append(r)
    with open(os.path.join(stagedD2, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in tx5:
            f.write(json.dumps(r) + "\n")
    check(not os.path.exists(os.path.join(stagedD2, "kline_tushare.ndjson")),
          "无 tushare 输入时 staged 不出补充文件（pack ts_rows=[] 正常路径）")
    rc, out = run_py("pack.py", ["--date", D2], env_pack)
    c4c = json.load(open(os.path.join(root, "run", D2, "c4_check1.json"),
                         encoding="utf-8"))
    check(rc == 1 and c4c["suspects"] >= 60 and c4c["blocked"] is True,
          f"同源 suspect 60 条 → 仍阻断（{c4c['suspects']} 项 >50）")
    # 恢复 §7 数据
    dump(os.path.join(root, "raw", DATE, "tx", "kline.ndjson"), tx_rows)
    dump(raw_f, ts_rows)
    run_py("normalize.py", ["--date", DATE], {"REPO_ROOT": root})
    run_py("pack.py", ["--date", DATE], env_pack)

    print("§7 包内容=权威行（tx 优先 + tushare 补缺）")
    pkg_rows = [json.loads(l) for l in
                zst_decompress(os.path.join(root, "outbox", "pkg", DATE,
                                            "kline.ndjson.zst")).splitlines() if l.strip()]
    keys = [(r["market"], r["code"]) for r in pkg_rows]
    check(len(pkg_rows) == 201 and ("bj", "920009") in keys,
          "201 行权威行（含 tushare 补缺 920009）")
    check(("sh", "600001") in keys and [r["src"] for r in pkg_rows
                                        if (r["market"], r["code"]) == ("sh", "600001")][0] == "tx",
          "tx 优先：600001 行 src=tx（tushare 同 key 行不进包）")
    man = json.load(open(os.path.join(root, "outbox", "pkg", DATE, "manifest.json"),
                         encoding="utf-8"))
    check(man["kline"]["rows"] == 201 and set(man["kline"]["srcs"]) == {"tx", "tushare"},
          "manifest rows/srcs 按权威行")
    # openclaw 00:22 裁定：补缺留痕逐 code 可见（c4_pack.json + manifest 双落盘）
    c4p = json.load(open(os.path.join(root, "run", DATE, "c4_pack.json"), encoding="utf-8"))
    filled = c4p.get("filled_by_supplementary") or []
    mfill = man["kline"].get("filled_by_supplementary") or []
    check({"market": "bj", "code": "920009", "provider": "tushare", "date": DATE} in filled,
          "c4_pack.json filled_by_supplementary 逐 code 含补缺 bj920009")
    check({"market": "bj", "code": "920009", "provider": "tushare", "date": DATE} in mfill,
          "manifest.kline.filled_by_supplementary 同步含 bj920009")
    # 同 code 主源恢复存在时：清单为空且权威行是 tx（换回确认依据）
    tx_rows.append(kline_row("bj", "920009", 20.2, 200050000, "tx"))
    dump(os.path.join(root, "raw", DATE, "tx", "kline.ndjson"), tx_rows)
    run_py("normalize.py", ["--date", DATE], {"REPO_ROOT": root})
    rc, out = run_py("pack.py", ["--date", DATE], env_pack)
    check(rc == 0, "主源补齐 920009 后 pack rc=0")
    c4p2 = json.load(open(os.path.join(root, "run", DATE, "c4_pack.json"), encoding="utf-8"))
    pkg2 = [json.loads(l) for l in
            zst_decompress(os.path.join(root, "outbox", "pkg", DATE,
                                        "kline.ndjson.zst")).splitlines() if l.strip()]
    got920 = [r["src"] for r in pkg2 if (r["market"], r["code"]) == ("bj", "920009")][0]
    check(c4p2.get("filled_by_supplementary") == [] and got920 == "tx",
          "主源存在时补缺清单为空且权威行 src=tx（换回确认依据）")

    print("§8 X 裁定收口：tx 权威不被覆盖 + 独立库 tushare 全链路（openclaw 00:08）")
    import sqlite3
    env_run = {"REPO_ROOT": root}
    # 8a 独立库 A：tx 先落库，再重放含 tushare 行的 staged → tx 权威行不被覆盖
    dbA = os.path.join(root, "data", "authA.db")
    run_py("migrate.py", ["--db", dbA], env_run)
    txA = [kline_row("sh", "600001", 10.1, 100000000, "tx")]
    tsA = [kline_row("sh", "600001", 99.9, 999999999, "tushare")]  # 恶意值：若覆盖则暴露
    stagedA = os.path.join(root, "staged", "2030-01-02")
    os.makedirs(stagedA, exist_ok=True)
    with open(os.path.join(stagedA, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in txA:
            f.write(json.dumps(r) + "\n")
    with open(os.path.join(stagedA, "kline_tushare.ndjson"), "w", encoding="utf-8") as f:
        for r in tsA:
            f.write(json.dumps(r) + "\n")
    MARKET_A = {"REPO_ROOT": root, "MARKET_DB": dbA}
    rc, out = run_py("load.py", ["--date", "2030-01-02"], MARKET_A)
    check(rc == 0, f"tx 先落库 rc=0: {out.strip()[-80:]}")
    # tushare 同 key 行被 PK DO NOTHING 忽略，tx 权威行不被覆盖
    conn = sqlite3.connect(dbA)
    row = conn.execute("SELECT src, provider, close FROM daily_kline").fetchone()
    conn.close()
    check(row == ("tx", "tx", 10.1),
          "tushare 恶意值不在 load 通道（分文件），tx 权威行落库 close=10.1 非 99.9")
    # 8b 分文件全链路（openclaw 00:53 第 3 点四条）：tushare 补缺行经 pack 出包
    # → verify R-3d 不报包内重复 → apply 落独立库 → reconcile export(pkg) 与 daily 差 0
    import shutil
    D3 = "2026-12-04"   # 过去日期（R-3c 拒收未来包）
    P3 = "2026-12-03"
    dbC = os.path.join(root, "data", "authC.db")
    run_py("migrate.py", ["--db", dbC], env_run)
    conn = sqlite3.connect(dbC)
    try:
        cur = conn.cursor()
        cur.executemany("INSERT OR REPLACE INTO trade_calendar "
                        "(date, is_trading_day, exchange) VALUES (?, ?, ?)",
                        [(P3, 1, "sh"), (D3, 1, "sh")])
        cur.executemany("INSERT OR REPLACE INTO meta_symbol "
                        "(market, code, name, board, is_st, list_date) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [("sh", "600000", "C-600000", "main", 0, "2020-01-01"),
                         ("sh", "600001", "C-600001", "main", 0, "2020-01-01")])
        cur.executemany(
            "INSERT OR REPLACE INTO daily_kline "
            "(market, code, date, open, high, low, close, volume, amount_cents, "
            " src, provider, as_of, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?)",
            [(m, c, P3, 10.0, 10.1, 9.9, 10.0, 500, 50000, "tx", "tx", None,
              "2026-12-03T18:00:00+08:00") for m, c in
             (("sh", "600000"), ("sh", "600001"))])
        conn.commit()
    finally:
        conn.close()
    stagedC = os.path.join(root, "staged", D3)
    os.makedirs(stagedC, exist_ok=True)
    with open(os.path.join(stagedC, "kline.ndjson"), "w", encoding="utf-8") as f:
        f.write(json.dumps(kline_row("sh", "600000", 10.1, 100000000, "tx",
                                     date=D3)) + "\n")
    with open(os.path.join(stagedC, "kline_tushare.ndjson"), "w", encoding="utf-8") as f:
        f.write(json.dumps(kline_row("sh", "600001", 10.1, 100000000, "tushare",
                                     date=D3)) + "\n")
    envC = {"REPO_ROOT": root, "MARKET_DB": dbC, "CLOUD_OWNER_APPID": "test-m22"}
    rc, out = run_py("pack.py", ["--date", D3], envC)
    check(rc == 0, f"分文件 staged 出包 rc=0（补缺行进包）: {out.strip()[-80:]}")
    c4d = json.load(open(os.path.join(root, "run", D3, "c4_pack.json"), encoding="utf-8"))
    check([f["code"] for f in (c4d.get("filled_by_supplementary") or [])] == ["600001"],
          "补缺留痕：tushare 补缺 600001 逐 code 可见")
    pkgC = [json.loads(l) for l in zst_decompress(os.path.join(root, "outbox", "pkg",
                                                                D3, "kline.ndjson.zst")
                                                  ).splitlines() if l.strip()]
    ckeys = [(r["market"], r["code"]) for r in pkgC]
    check(len(pkgC) == 2 and len(ckeys) == len(set(ckeys)),
          "包内 2 行（tx+tushare 补缺）PK 唯一无重复（R-3d 根因消除）")
    os.makedirs(os.path.join(root, "inbox"), exist_ok=True)
    shutil.copytree(os.path.join(root, "outbox", "pkg", D3),
                    os.path.join(root, "inbox", D3))
    rc, out = run_py("verify.py", ["--date", D3], envC)
    check(rc == 0, f"verify 第 3 关 R-3d 通过（不报包内重复）: {out.strip()[-80:]}")
    rc, out = run_py("apply.py", ["--date", D3], envC)
    check(rc == 0, f"apply 落独立库 rc=0: {out.strip()[-80:]}")
    conn = sqlite3.connect(dbC)
    distinct = conn.execute("SELECT DISTINCT src, provider FROM daily_kline "
                            "WHERE date = ?", (D3,)).fetchall()
    conn.close()
    check(("tushare", "tushare") in distinct and ("tx", "tx") in distinct,
          f"SELECT DISTINCT src,provider 含 tushare/tushare（补缺行经包落库）: {distinct}")
    remote = os.path.join(root, "remote-C.json")
    rc, out = run_py("reconcile.py", ["--date", D3, "--mode", "export",
                                      "--source", "pkg", "--out", remote], envC)
    check(rc == 0, "reconcile export(pkg) rc=0")
    rc, out = run_py("reconcile.py", ["--date", D3, "--mode", "daily",
                                      "--remote-json", remote], envC)
    check(rc == 0, "reconcile export(pkg) 与 daily 差额=0（分文件全链路闭环）")

    srv.shutdown()
    print(f"\n{'ALL PASS' if not _fails else 'FAIL: ' + '; '.join(_fails)} ({len(_fails)} 失败)")
    return 0 if not _fails else 1


if __name__ == "__main__":
    sys.exit(main())
