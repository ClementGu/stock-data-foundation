#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""meta-seed-test.py — seed_meta.py 回归（openclaw M1-meta-seed 派单判据）。

本地 mock TuShare 后端（同 sup-source-test 机制），不依赖真实令牌/网络。

覆盖（派单第 6 条）：
  1 board 四种映射各一例（主板/创业板/科创板/北交所）+ 未知 market 值 → exit 2
  2 ST/非 ST 判定（name 含 ST→1）+ --st-file 覆盖生效（含覆盖日志）
  3 重放幂等：跑两次行数、内容一致（行数不涨）
  4 缺令牌 → exit 2
  5 两所日历不一致 → exit 1（数据异常不静默）
  6 daily_kline 不被碰（空表保持空）

退出码：0 全过；1 任一失败。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

_fails = []

if sys.version_info < (3, 14):
    import shutil
    exe = shutil.which("python3.14")
    if exe:
        os.execv(exe, [exe, os.path.abspath(__file__)] + sys.argv[1:])
    print("环境不足：meta-seed-test 需 Python ≥3.14")
    sys.exit(2)


def check(cond, label):
    print(("  ✓ " if cond else "  ✗ ") + label)
    if not cond:
        _fails.append(label)


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


CAL_START, CAL_END = "20260101", "20260105"


def cal_items(iso_days):
    """trade_cal 响应 items：[exchange, cal_date, is_open, pretrade_date]。"""
    return [["SSE", d.replace("-", ""), o, "20260101"] for d, o in iso_days]


def basic_items(with_unknown=False):
    """stock_basic 响应 items（fields 对齐官方文档顺序）。"""
    items = [
        # ts_code, symbol, name, area, industry, market, list_date
        ["600000.SH", "600000", "浦发银行", "上海", "银行", "主板", "19991110"],
        ["300001.SZ", "300001", "特锐德", "山东", "充电桩", "创业板", "20091030"],
        ["688001.SH", "688001", "华兴源创", "江苏", "半导体", "科创板", "20190722"],
        ["920009.BJ", "920009", "锦波生物", "山西", "生物制品", "北交所", "20231027"],
        ["600002.SH", "600002", "*ST浦创", "上海", "综合", "主板", "19990401"],
    ]
    if with_unknown:
        items.append(["999999.SH", "999999", "神秘品种", "上海", "未知", "混沌板", "20260101"])
    return items


class MockTS(BaseHTTPRequestHandler):
    """按 api_name 分发；cal_szse_diff=True 时 SZSE 故意与 SSE 差一天。

    cal_days 覆盖 CAL_START~CAL_END 全部自然日（TuShare 真实行为：含周末/假日
    is_open=0），这样才能命中省配额判据「区间行数 ≥ 自然日跨度」。
    """
    cal_days = [("2026-01-01", 0), ("2026-01-02", 1), ("2026-01-03", 0),
                ("2026-01-04", 0), ("2026-01-05", 1)]
    cal_szse_diff = False
    cal_szse_40203 = False
    cal_sse_40203 = False           # SSE trade_cal 限频（#48 反向：日历失败、品种成功）
    cal_sse_missing_cols = False    # SSE code=0 但缺 cal_date/is_open（S4 复现点）
    cal_szse_missing_cols = False   # SZSE code=0 但 fields 缺 cal_date/is_open
    basic_unknown = False
    basic_40203 = False             # stock_basic 日额度耗尽（#48：日历成功、品种失败）
    # tx 索引日线 bar 日期（--cal-from-index 用；默认与 TuShare 交易日一致）
    tx_days = ("2026-01-02", "2026-01-05")
    tx_wide_bars = False    # True：按 count 返回等量 bar，模拟 800 根上限截断（§9d）

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        api = body.get("api_name")
        if api == "trade_cal":
            ex = (body.get("params") or {}).get("exchange")
            if ex == "SSE" and self.cal_sse_40203:
                raw = json.dumps({"code": 40203, "msg": "限频(1次/小时)"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if ex == "SSE" and self.cal_sse_missing_cols:
                # S4 复现点：code=0 但缺 cal_date/is_open（畸形成功响应）
                data = {"fields": ["exchange", "pretrade_date"], "items": []}
            elif ex == "SZSE" and self.cal_szse_missing_cols:
                # 畸形成功响应：code=0 但缺关键列（#43 门禁真 high 场景）
                data = {"fields": ["exchange", "pretrade_date"], "items": []}
            elif ex == "SZSE" and self.cal_szse_40203:
                raw = json.dumps({"code": 40203, "msg": "限频(1次/小时)"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            else:
                days = self.cal_days
                if ex == "SZSE" and self.cal_szse_diff:
                    days = [("2026-01-02", 0), ("2026-01-05", 1)]  # 01-02 与 SSE 不一致
                items = [[ex, d.replace("-", ""), o, "20260101"] for d, o in days]
                data = {"fields": ["exchange", "cal_date", "is_open", "pretrade_date"],
                        "items": items}
        elif api == "stock_basic":
            if self.basic_40203:
                raw = json.dumps({"code": 40203, "msg": "日额度耗尽"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            data = {"fields": ["ts_code", "symbol", "name", "area", "industry",
                               "market", "list_date"],
                    "items": basic_items(self.basic_unknown)}
        else:
            data = {}
        raw = json.dumps({"code": 0, "msg": None, "data": data}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        # tx fqkline 历史日线（--cal-from-index 派生日历用）
        # tx_wide_bars=True 时按 URL 里的 count 返回等量连续工作日 bar，
        # 模拟「tx 按 count 根返回、count 被 min(800,…) 封顶」的截断场景（§9d）。
        from urllib.parse import urlparse, parse_qs
        import datetime as _dt
        q = parse_qs(urlparse(self.path).query)
        param = (q.get("param") or [""])[0]        # sh000001,day,,,<count>,qfq
        try:
            cnt = int(param.split(",")[4])
        except (IndexError, ValueError):
            cnt = 0
        if self.tx_wide_bars and cnt > 0:
            days, d = [], _dt.date(2026, 12, 9)
            while len(days) < cnt:
                if d.weekday() < 5:
                    days.append(d.isoformat())
                d -= _dt.timedelta(days=1)
            days = sorted(days)
        else:
            days = sorted(self.tx_days)
        raw = json.dumps({"code": 0, "msg": "", "data": {"sh000001": {
            "qfqday": [[x, "3000", "3010", "3020", "2990", "12345"]
                       for x in days]}}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


def start_mock():
    srv = HTTPServer(("127.0.0.1", 0), MockTS)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def run_seed(args, env_extra, root):
    env = dict(os.environ)
    env.pop("TUSHARE_TOKEN", None)
    env.update({"REPO_ROOT": root,
                "MARKET_DB": os.path.join(root, "data", "market.db")})
    env.update(env_extra)
    p = subprocess.run([sys.executable, os.path.join(repo_root(), "scripts",
                        "seed_meta.py")] + args, capture_output=True, text=True,
                       env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def db_query(root, sql):
    import sqlite3
    conn = sqlite3.connect(os.path.join(root, "data", "market.db"))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def main():
    print("== 1 board 四映射 + ST 判定 + 幂等（mock 后端）==")
    root = tempfile.mkdtemp(prefix="meta-seed-")
    rc, out = run_py_migrate(root)
    check(rc == 0, "S0 migrate 建库 rc=0")
    srv, base = start_mock()
    try:
        env = {"TUSHARE_TOKEN": "tok-mock", "TUSHARE_API_BASE": base}
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END], env, root)
        check(rc == 0, "seed_meta 首跑 rc=0")
        rows = db_query(root, "SELECT market, code, board, is_st FROM meta_symbol "
                              "ORDER BY code")
        boards = {c: b for _m, c, b, _s in rows}
        check(boards.get("600000") == "main" and boards.get("600002") == "main",
              "主板(600000)→main（含 *ST 票同板）")
        check(boards.get("300001") == "gem", "创业板(300001)→gem")
        check(boards.get("688001") == "star", "科创板(688001)→star")
        check(boards.get("920009") == "bse", "北交所(920009)→bse")
        st = {c: s for _m, c, _b, s in rows}
        check(st.get("600002") == 1 and st.get("600000") == 0 and st.get("920009") == 0,
              "is_st=name 含 ST 判定（*ST浦创→1，其余→0）")
        ld = dict(db_query(root, "SELECT code, list_date FROM meta_symbol"))
        check(ld.get("600000") == "1999-11-10", "list_date YYYYMMDD→YYYY-MM-DD")
        cal = db_query(root, "SELECT date, is_trading_day FROM trade_calendar "
                             "ORDER BY date")
        check([c for c, _ in cal] == ["2026-01-01", "2026-01-02", "2026-01-03",
                                     "2026-01-04", "2026-01-05"],
              "trade_calendar 五日入库含非交易日（SSE+SZSE 交叉校验一致）")
        check(dict(cal).get("2026-01-02") == 1 and dict(cal).get("2026-01-01") == 0,
              "is_open 映射 is_trading_day 正确")

        print("== 2 重放幂等（行数/内容一致，不涨）==")
        n_sym = db_query(root, "SELECT COUNT(*) FROM meta_symbol")[0][0]
        n_cal = db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0]
        snap = db_query(root, "SELECT * FROM meta_symbol ORDER BY market, code")
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END, "--force"],
                           env, root)
        check(rc == 0, "重放(--force 真重放) rc=0")
        check(db_query(root, "SELECT COUNT(*) FROM meta_symbol")[0][0] == n_sym,
              f"meta_symbol 行数不涨（{n_sym}）")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == n_cal,
              f"trade_calendar 行数不涨（{n_cal}）")
        check(db_query(root, "SELECT * FROM meta_symbol ORDER BY market, code") == snap,
              "meta_symbol 内容逐行一致")
        check(db_query(root, "SELECT COUNT(*) FROM daily_kline")[0][0] == 0,
              "daily_kline 未被碰（0 行）")

        print("== 3 --st-file 人工覆盖 ==")
        stf = os.path.join(root, "st-over.txt")
        with open(stf, "w", encoding="utf-8") as f:
            f.write("# market code 0|1\nsh 600000 1\nsh 600002 0\n")
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END,
                            "--st-file", stf], env, root)
        check(rc == 0 and "st-file 覆盖" in out and "2 条" in out,
              "st-file 覆盖生效且日志写明来源与条数")
        check("第 2 行覆盖 sh 600000" in out and "第 3 行覆盖 sh 600002" in out,
              "逐条打印「第几行覆盖了哪个 code」（可审计）")
        st = dict((c, s) for _m, c, s in
                  db_query(root, "SELECT market, code, is_st FROM meta_symbol"))
        check(st.get("600000") == 1 and st.get("600002") == 0,
              "覆盖生效：600000 0→1（强制 ST）、600002 1→0（强制非 ST）")

        print("== 4 未知 board 源值 → exit 2 ==")
        MockTS.basic_unknown = True
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END], env, root)
        check(rc == 2 and "999999" in out and "混沌板" in out,
              "未知 market 值：打印 code+原值 → exit 2（不默认 main）")
        MockTS.basic_unknown = False

        print("== 5 两所日历不一致 → exit 1 ==")
        MockTS.cal_szse_diff = True
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END, "--force"],
                           env, root)
        check(rc == 1 and "不一致" in out, "SSE/SZSE 日历冲突 → exit 1（数据异常）")
        MockTS.cal_szse_diff = False

        print("== 5b SZSE 限频(40203) → WARN 跳过校验、SSE 数据照常入库 rc=0 ==")
        MockTS.cal_szse_40203 = True
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END, "--force"],
                           env, root)
        check(rc == 0 and "WARN" in out and "跳过" in out and "以 SSE 为准" in out
              and "本次仅 SSE 单源" in out,
              "SZSE 40203 → WARN 跳过+记录「本次仅 SSE 单源」，不阻断")
        cal = db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0]
        check(cal == 5, "SZSE 限频时 SSE 日历照常入库（5 日）")
        MockTS.cal_szse_40203 = False

        print("== 5c SZSE 畸形成功响应（code=0 缺列）→ WARN 跳过、不误杀 ==")
        MockTS.cal_szse_missing_cols = True
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END, "--force"],
                           env, root)
        check(rc == 0 and "WARN" in out and "本次仅 SSE 单源" in out,
              "SZSE 缺列 → WARN 跳过交叉校验、rc=0（不把尽力而为写成必然失败）")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 5,
              "SZSE 缺列时 SSE 日历照常入库（5 日）")
        MockTS.cal_szse_missing_cols = False

        print("== 5d stock_basic 失败(40203) + trade_cal 成功 → 日历已落库且 exit 非 0 ==")
        MockTS.basic_40203 = True
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END, "--force"],
                           env, root)
        check(rc != 0 and "FAIL meta_symbol" in out and "40203" in out,
              "stock_basic 40203 → 品种源失败、退出码非 0（部分成功不伪装 0）")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 5,
              "品种失败时日历不丢（仍 5 行，独立事务已落库）")
        check("OK trade_calendar" in out and "+5" in out,
              "日志明确「trade_calendar 已写 5 行」且单独报出")
        MockTS.basic_40203 = False

        print("== 5e trade_cal 失败(SSE 40203) + stock_basic 成功 → 品种落库、日历0、非0 ==")
        import shutil
        root5e = tempfile.mkdtemp(prefix="meta-seed-5e-")
        run_py_migrate(root5e)
        MockTS.cal_sse_40203 = True
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END], env, root5e)
        check(rc == 1 and "FAIL trade_calendar" in out and "限频" in out,
              "trade_cal(SSE) 40203 → 日历源失败、退出码非 0")
        check(db_query(root5e, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 0,
              "日历失败时 trade_calendar 0 行（不伪造）")
        check(db_query(root5e, "SELECT COUNT(*) FROM meta_symbol")[0][0] == 5,
              "日历失败时品种独立落库（5 行，不因日历源失败而丢）")
        check("OK meta_symbol" in out and "+5" in out,
              "日志明确「meta_symbol 已写 5 行」且单独报出")
        MockTS.cal_sse_40203 = False
        shutil.rmtree(root5e, ignore_errors=True)

        print("== 5f SSE trade_cal 缺列(code=0) + stock_basic 成功 → data 级失败、品种落库 ==")
        root5f = tempfile.mkdtemp(prefix="meta-seed-5f-")
        run_py_migrate(root5f)
        MockTS.cal_sse_missing_cols = True
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END], env, root5f)
        check(rc == 1 and "FAIL trade_calendar" in out and "列缺失" in out,
              "SSE 缺列 → 日历源 data 级失败、exit 1（S4：非 env 2、不跳过品种源）")
        check(db_query(root5f, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 0,
              "SSE 缺列时日历 0 行")
        check(db_query(root5f, "SELECT COUNT(*) FROM meta_symbol")[0][0] == 5,
              "SSE 缺列时品种照常落库（5 行）")
        check("OK meta_symbol" in out and "+5" in out,
              "SSE 缺列时日志明确「meta_symbol 已写 5 行」")
        MockTS.cal_sse_missing_cols = False
        shutil.rmtree(root5f, ignore_errors=True)

        print("== 5g --st-file 不存在 + 两源成功 → 只告警跳过覆盖、品种照常落库 ==")
        root5g = tempfile.mkdtemp(prefix="meta-seed-5g-")
        run_py_migrate(root5g)
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END,
                            "--st-file", os.path.join(root5g, "no-such.txt")],
                           env, root5g)
        check(rc == 0 and "WARN" in out and "跳过人工 is_st 覆盖" in out,
              "st-file 不存在 → 告警跳过覆盖、不阻断（S5）")
        check(db_query(root5g, "SELECT COUNT(*) FROM meta_symbol")[0][0] == 5,
              "st-file 缺失时品种独立落库（5 行，不丢）")
        check(db_query(root5g, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 5,
              "st-file 缺失时日历照常落库（5 行）")
        check("OK meta_symbol" in out and "OK trade_calendar" in out,
              "st-file 缺失时双源 OK 日志同现（meta_symbol + trade_calendar）")
        shutil.rmtree(root5g, ignore_errors=True)


        print("== 6 缺令牌 → exit 2 ==")
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END],
                           {"TUSHARE_API_BASE": base}, root)  # 无 TUSHARE_TOKEN
        check(rc == 2 and "环境不足" in out, "缺 TUSHARE_TOKEN → exit 2（环境不足明示）")

        print("== 7 省配额：本地已覆盖 → 跳过请求；--force 重拉 ==")
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END], env, root)
        check(rc == 0 and "跳过 TuShare 请求省配额" in out
              and "SSE 主数据" not in out,
              "本地日历已完整覆盖 → 不发 trade_cal 请求（rc=0）")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 5,
              "跳过路径日历行数不变（5）")
        check(db_query(root, "SELECT COUNT(*) FROM meta_symbol")[0][0] == 5,
              "跳过路径仍补 meta_symbol（stock_basic 照常拉）")
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END, "--force"],
                           env, root)
        check(rc == 0 and "SSE 主数据" in out and "跳过 TuShare 请求省配额" not in out,
              "--force 强制重拉（发请求）")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 5,
              "force 重拉后行数不涨（幂等 OR REPLACE）")

        print("== 8 覆盖判据防洞（workbuddy 复审负例）==")
        # 构造：区间外多行 + 区间内删一天 → 全表计数够但区间有洞，
        # 必须判「未覆盖」并发请求（旧判据 COUNT>=span 会误判已覆盖）
        import sqlite3 as _sq
        _c = _sq.connect(os.path.join(root, "data", "market.db"))
        _c.execute("DELETE FROM trade_calendar WHERE date='2026-01-03'")
        _c.executemany("INSERT INTO trade_calendar VALUES (?, 0, 'sh')",
                       [("2026-01-06",), ("2026-01-07",), ("2026-01-08",),
                        ("2026-01-09",), ("2026-01-10",)])
        _c.commit(); _c.close()
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END], env, root)
        check(rc == 0 and "SSE 主数据" in out
              and "跳过 TuShare 请求省配额" not in out,
              "区间内有洞（缺01-03）→ 判未覆盖、发请求补洞")
        hole = db_query(root, "SELECT COUNT(*) FROM trade_calendar "
                              "WHERE date='2026-01-03'")
        check(hole[0][0] == 1, "补洞成功（01-03 重新入库，is_open 从 mock=0）")

        print("== 9 --cal-from-index 索引派生日历 + --skip-calendar ==")
        env_tx = dict(env)
        env_tx["TX_KLINE_API_BASE"] = base
        db_root = os.path.join(root, "data", "market.db")
        _c = _sq.connect(db_root)
        _c.execute("DELETE FROM trade_calendar")
        _c.commit(); _c.close()
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END,
                            "--cal-from-index"], env_tx, root)
        check(rc == 0 and "derived_from_index" in out,
              "索引派生日志注明 derived_from_index")
        cal = db_query(root, "SELECT date, is_trading_day FROM trade_calendar "
                             "ORDER BY date")
        check([c for c, _ in cal] == ["2026-01-01", "2026-01-02", "2026-01-03",
                                      "2026-01-04", "2026-01-05"],
              "区间全自然日落库（含非交易日，口径同 TuShare）")
        check(dict(cal).get("2026-01-02") == 1 and dict(cal).get("2026-01-05") == 1,
              "有 bar 的日子 → 交易日=1")
        check(dict(cal).get("2026-01-01") == 0 and dict(cal).get("2026-01-03") == 0,
              "缺 bar 的日子 → 0（非交易日可判，R-3c 真判据）")
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END,
                            "--cal-from-index"], env_tx, root)
        check(rc == 0 and db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 5,
              "派生日历重放幂等（行数不涨）")
        # --skip-calendar：清空日历后只补品种
        _c = _sq.connect(db_root)
        _c.execute("DELETE FROM trade_calendar")
        _c.commit(); _c.close()
        rc, out = run_seed(["--start", CAL_START, "--end", CAL_END,
                            "--skip-calendar"], env, root)
        check(rc == 0 and "--skip-calendar" in out,
              "--skip-calendar 跳过日历（不调 TuShare trade_cal）")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 0,
              "--skip-calendar 日历不动（0 行）")
        check(db_query(root, "SELECT COUNT(*) FROM meta_symbol")[0][0] == 5,
              "--skip-calendar 仍补 meta_symbol（5 品种）")

        # 门禁 #43 真 high 两条（openclaw 20:45）：派生边界不许造假 0
        print("== 9b 派生边界①：--start 早于首 bar 超 10 天 → exit 2 ==")
        _c = _sq.connect(db_root)
        _c.execute("DELETE FROM trade_calendar")
        _c.commit(); _c.close()
        rc, out = run_seed(["--start", "20251201", "--end", CAL_END,
                            "--cal-from-index"], env_tx, root)
        check(rc == 2 and "环境不足：派生日历" in out and "首 bar 2026-01-02" in out,
              "start 早于首 bar（未截断但空档 32 天）→ exit 2，不静默写 0")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 0,
              "exit 2 时日历一行不写（不留假 0）")

        print("== 9c 派生边界②：--end 晚于末 bar → WARN 且只写到 last_bar ==")
        rc, out = run_seed(["--start", CAL_START, "--end", "20260115",
                            "--cal-from-index"], env_tx, root)
        check(rc == 0 and "WARN 派生日历仅覆盖到 2026-01-05" in out,
              "end 晚于末 bar → WARN 明示盘前/盘中止于上一交易日")
        cal = db_query(root, "SELECT date, is_trading_day FROM trade_calendar "
                             "ORDER BY date")
        check([c for c, _ in cal] == ["2026-01-01", "2026-01-02", "2026-01-03",
                                      "2026-01-04", "2026-01-05"],
              "只写到 last_bar（01-05），01-06~01-15 不落库、不写 0")
        check(dict(cal).get("2026-01-03") == 0,
              "区间内无 bar 的周末仍正确写 0（不清空有效判定）")

        print("== 9d 覆盖校验不被 count=min(800,…) 骗过 ==")
        _c = _sq.connect(db_root)
        _c.execute("DELETE FROM trade_calendar")
        _c.commit(); _c.close()
        MockTS.tx_wide_bars = True
        try:
            rc, out = run_seed(["--start", "20200101", "--end", "20261210",
                                "--cal-from-index"], env_tx, root)
        finally:
            MockTS.tx_wide_bars = False
        check(rc == 2 and "数据被截断" in out,
              "请求 7 年但 tx 只给 count=800 根 → exit 2（不静默截断成假 0）")
        check(db_query(root, "SELECT COUNT(*) FROM trade_calendar")[0][0] == 0,
              "截断场景日历一行不写（cover 判未覆盖，--force 可救）")
    finally:
        srv.shutdown()
        import shutil
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"结果：{len(_fails)} 项失败——" + "；".join(_fails[:5]))
        return 1
    print("结果：全过")
    return 0


def run_py_migrate(root):
    os.makedirs(os.path.join(root, "data"), exist_ok=True)
    p = subprocess.run([sys.executable, os.path.join(repo_root(), "scripts",
                        "migrate.py"), "--db",
                        os.path.join(root, "data", "market.db")],
                       capture_output=True, text=True,
                       env={**os.environ, "REPO_ROOT": root})
    return p.returncode, (p.stdout or "") + (p.stderr or "")


if __name__ == "__main__":
    sys.exit(main())
