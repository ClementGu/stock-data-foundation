#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""seed_meta.py — 填 trade_calendar / meta_symbol（openclaw 派单 M1-meta-seed，目标 v1.1.0）。

背景：collect 三通道只产 kline 行，两表无采集通道 → R-3c/R-3b 走 degraded 形同虚设。
本脚本用 TuShare 补：
  trade_cal：SSE 主数据（必须成功）+ SZSE 交叉校验（尽力而为）→ trade_calendar。
    免费档 trade_cal 限频 1次/小时：SSE 40203 → exit 1（提示 1 小时后重跑，
    脚本幂等）；SZSE 40203 → WARN 跳过校验、以 SSE 为准（两所 A 股交易日历
    一致是市场事实，校验是防御性的，不阻断首填）。
    trade_calendar 实际为 SSE 单源（PK=date 单列 + 免费档 1次/小时），
    SZSE 仅校验、绝不落库；将来升积分再恢复双源。
    省配额：本地已完整覆盖目标区间时跳过请求（--force 强制重拉）。
  --cal-from-index：日历改用 tx 腾讯 sh000001 指数日线派生（derived_from_index，
  有 bar 即交易日，不耗 TuShare 配额）；--skip-calendar：只补 meta_symbol 不碰日历。
  stock_basic（上市中 L）→ meta_symbol

口径（openclaw 04:05 派单）：
  · board 只认 stock_basic.market 字段映射：主板→main、创业板→gem、科创板→star、
    北交所→bse；映射不出的值打印 code+原值并 exit 2，绝不默认 main（禁 code 前缀猜）。
  · is_st 用源字段 name 是否含 "ST" 判定（*ST/S*ST 同判）；--st-file 人工覆盖，
    覆盖来源写进输出日志。
  · 幂等可重放：INSERT OR REPLACE 按主键，重复跑行数不涨；只动这两张表，不碰 daily_kline。

环境契约（设计 §2.7，不写死路径）：REPO_ROOT / MARKET_DB 推导库路径；
TUSHARE_TOKEN 令牌（只从环境读，缺失 exit 2「环境不足」）；
TUSHARE_API_BASE 可覆盖（测试 mock 用，openclaw 裁定②同款）。
退出码（§9.1）：0 成功；1 数据异常（后端 code≠0 原样报 / 两所日历不一致 / 0 行）；
2 环境不足（无令牌 / 无库 / 网络重试全失败 / 字段缺）。
"""
import argparse
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

TUSHARE_API_BASE = os.environ.get("TUSHARE_API_BASE", "https://api.tushare.pro")
TX_KLINE_API_BASE = os.environ.get("TX_KLINE_API_BASE",
                                   "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get")
REQ_TIMEOUT = 30
HTTP_UA = "Mozilla/5.0 (compatible; stock-seedmeta/1.0)"

# board 映射（openclaw 派单第 2 条：只认 stock_basic.market，未知值 exit 2）
BOARD_MAP = {"主板": "main", "创业板": "gem", "科创板": "star", "北交所": "bse"}
TS_EXCHANGE = {"SSE": "sh", "SZSE": "sz", "BSE": "bj"}   # trade_cal 交易所 → 本地枚举
TS_SUFFIX = {".SH": "sh", ".SZ": "sz", ".BJ": "bj"}      # ts_code 后缀 → market


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ts_post(api_name, token, params, retries=3):
    """TuShare Pro REST：POST JSON → (code, msg, data)。3 次重试（2s/5s 退避）。

    与 collect.py ts_post 同口径：网络全失败抛 RuntimeError；code≠0（含
    40203 限频）原样返回给调用方按场景决策（SSE 主数据→失败，SZSE 校验→可跳过）。
    """
    payload = json.dumps({"api_name": api_name, "token": token,
                          "params": params, "fields": ""}).encode("utf-8")
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                TUSHARE_API_BASE, data=payload,
                headers={"Content-Type": "application/json", "User-Agent": HTTP_UA})
            with urllib.request.urlopen(req, timeout=REQ_TIMEOUT) as r:
                resp = json.loads(r.read().decode("utf-8", "replace"))
                return int(resp.get("code", -1)), resp.get("msg"), resp.get("data") or {}
        except (urllib.error.URLError, urllib.error.HTTPError, OSError,
                json.JSONDecodeError) as e:
            last = e
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"TuShare 请求失败（{retries} 次重试后）: {api_name} 最后错误: {last}")


def ymd2iso(s):
    """TuShare YYYYMMDD → YYYY-MM-DD（list_date/cal_date 通用）。"""
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]}" if s and len(s) == 8 else s


def fetch_calendar_from_index(start, end):
    """tx 腾讯历史日线（sh000001 上证指数）派生 trade_calendar（openclaw 08:45 裁定②）。

    有 bar 的日期即交易日（is_trading_day=1），区间内其余自然日为 0——落库口径
    与 TuShare trade_cal 一致（全自然日），calendar_covered 判据同样成立。
    日志注明 derived_from_index；TuShare SSE 恢复后 --force 重跑默认模式即以
    官方日历覆盖派生行并做两所交叉校验。
    失败（网络/0 bar/区间 0 交易日）→ None（exit 1，数据异常，不伪造）。
    """
    s_iso, e_iso = ymd2iso(start), ymd2iso(end)
    span = (datetime.date.fromisoformat(e_iso)
            - datetime.date.fromisoformat(s_iso)).days + 1
    count = min(800, max(320, int(span * 1.1)))   # 两年约 490 bar，留余量
    url = f"{TX_KLINE_API_BASE}?param=sh000001,day,,,{count},qfq"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": HTTP_UA, "Referer": "https://gu.qq.com/"})
        with urllib.request.urlopen(req, timeout=REQ_TIMEOUT) as r:
            resp = json.loads(r.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError,
            json.JSONDecodeError) as e:
        print(f"FAIL tx 索引日线请求失败（sh000001）: {e} → exit 1（数据异常）")
        return None
    node = (resp.get("data") or {}).get("sh000001") or {}
    bars = node.get("qfqday") or node.get("day") or []
    days = set()
    for it in bars:
        if isinstance(it, (list, tuple)) and it and isinstance(it[0], str) \
                and len(it[0]) == 10:
            days.add(it[0])
    if not days:
        print("FAIL tx 索引日线 0 bar（sh000001）→ exit 1（数据异常，不伪造）")
        return None
    # 门禁 #43 真 high 修复①（seed_meta:101）：tx 按 count 根返回、count 被
    # min(800, ...) 封顶。请求区间早于首个 bar 时，前半段真实交易日会被静默写成 0；
    # 后半段有交易日 → n_trd>0、calendar_covered 仍判「已覆盖」，--force 也难纠正。
    #   · 拿满 count 根（=被截断）或请求起距首 bar 超 10 个自然日 → exit 2，
    #     明示派生数据不足，不许静默截断；
    #   · 未截断且边界空档 ≤10 天 → 边界确无 bar（真非交易日），按区间写 0。
    first_bar, last_bar = min(days), max(days)
    truncated = len(days) >= count
    head_gap = (datetime.date.fromisoformat(first_bar)
                - datetime.date.fromisoformat(s_iso)).days
    if s_iso < first_bar and (truncated or head_gap > 10):
        print(f"环境不足：派生日历仅取到 {len(days)} 根 bar（count={count}，"
              f"首 bar {first_bar}），请求起 {s_iso} 早出 {head_gap} 天"
              f"{'（已达 count 上限，数据被截断）' if truncated else ''}"
              f" → exit 2（需更早数据源或 TuShare trade_cal）")
        return "INSUFFICIENT"
    if e_iso > last_bar:
        # 门禁 #43 真 high 修复②（seed_meta:122）：--end 默认今天，脚本常在盘前/
        # 盘中跑，tx 尚无当天 bar；派生模式不能把「区间内无 bar」一律写 0——
        # 今天若是交易日会被锁成 0，R-3c 据此跳过真交易日。只写到 last_bar，
        # 其后不落库（缺失，不写 0 冒充）。
        print(f"WARN 派生日历仅覆盖到 {last_bar}（{last_bar} 之后 tx 尚无 bar，"
              f"盘前/盘中止于上一交易日）；请求止 {e_iso} 之后不落库，"
              f"calendar_covered 判未覆盖，不用 0 冒充")
    e_cap = min(e_iso, last_bar)
    out = []
    d = datetime.date.fromisoformat(s_iso)
    e_d = datetime.date.fromisoformat(e_cap)
    while d <= e_d:
        out.append((d.isoformat(), 1 if d.isoformat() in days else 0))
        d += datetime.timedelta(days=1)
    n_trd = sum(f for _, f in out)
    if n_trd == 0:
        print(f"FAIL 派生日历区间 {start}~{e_cap} 内 0 个交易日 → exit 1（数据异常）")
        return None
    print(f"  derived_from_index：sh000001 取到 {len(days)} bar（{first_bar}~{last_bar}）；"
          f"落库区间 {s_iso}~{e_cap} 共 {len(out)} 自然日、{n_trd} 交易日"
          f"（有 bar 即交易日，其余自然日 0）")
    return out


def fetch_calendar(token, start, end):
    """trade_cal：SSE 主数据（必须成功）+ SZSE 交叉校验（尽力而为）。

    免费档 trade_cal 限频 1 次/小时 → 两所连调必撞 40203：
    SSE 拿不到 → None（exit 1，数据异常）；
    SZSE 拿不到（限频/网络）→ 打 WARN 跳过交叉校验、以 SSE 为准（两所 A 股
    交易日一致是市场事实，校验是防御性的，不阻断首填）。
    两所都拿到且同日 is_open 不一致 → None（exit 1，数据异常不静默）。
    """
    def call(ex):
        code, msg, data = ts_post("trade_cal", token,
                                   {"exchange": ex, "start_date": start,
                                    "end_date": end})
        return code, msg, data

    code, msg, data = call("SSE")
    if code == 40203:
        print("FAIL trade_cal(SSE) 限频（免费档 1次/小时）→ exit 1；"
              "请 1 小时后重跑（本脚本幂等，重放不涨行）")
        return None
    if code != 0:
        print(f"FAIL trade_cal(SSE) 后端 code={code} msg={msg} → 原样报出，不伪造")
        return None
    # 真实后端列序不保证与文档一致（stock_basic 实测踩坑），按 fields 动态索引
    cols = data.get("fields") or []
    try:
        ci_cal = cols.index("cal_date")
        ci_open = cols.index("is_open")
    except ValueError:
        # S4（#48 复核打回）：源字段畸形属 data 级，不是 env 级；不得 sys.exit(2)
        # 跳过品种源——记本日历源失败，返回 None 交给 main 统一汇总并继续拉品种。
        print(f"FAIL trade_cal(SSE) 返回列缺失（fields={cols}，需 cal_date/is_open）"
              f" → 数据异常，日历源记为失败，继续拉品种源")
        return None
    rows = {}
    for it in (data.get("items") or []):
        d = ymd2iso(str(it[ci_cal]))
        if not d or len(it) <= ci_open or it[ci_open] not in (0, 1):
            print(f"FAIL trade_cal(SSE) 字段缺失/非法行: {it} → exit 1（数据异常）")
            return None
        rows[d] = int(it[ci_open])
    if not rows:
        print(f"FAIL trade_cal(SSE) 0 行（{start}~{end}）→ exit 1（数据异常，不静默）")
        return None

    # SZSE 交叉校验（尽力而为：免费档两所连调必限频）
    code, msg, data2 = call("SZSE")
    if code == 40203:
        print("WARN trade_cal(SZSE) 交叉校验因限频跳过（免费档 1次/小时）；"
              "本次仅 SSE 单源，以 SSE 为准，两所 A 股交易日历一致性待有配额时复跑核验")
    elif code != 0:
        print(f"WARN trade_cal(SZSE) 交叉校验失败 code={code} msg={msg}，跳过（"
              f"以 SSE 为准，不阻断）")
    else:
        cols2 = data2.get("fields") or cols
        try:
            ci_cal2, ci_open2 = cols2.index("cal_date"), cols2.index("is_open")
        except ValueError:
            cols2 = None
        szse = {}
        if cols2 is not None:
            for it in (data2.get("items") or []):
                d = ymd2iso(str(it[ci_cal2]))
                if d and len(it) > ci_open2 and it[ci_open2] in (0, 1):
                    szse[d] = int(it[ci_open2])
        if cols2 is None or not szse:
            # 门禁 #43 真 high 修复：SZSE 缺列/0 行有效数据 → 跳过交叉校验
            # （空 dict 若仍进下方循环会逐日判「不一致」→ exit 1，
            # 把「尽力而为」写成「必然失败」）；语义与 40203 分支一致
            print("WARN trade_cal(SZSE) 响应缺 cal_date/is_open 列或无有效行，"
                  "跳过交叉校验；本次仅 SSE 单源，以 SSE 为准，不阻断")
        else:
            for d in sorted(set(rows) | set(szse)):
                a, b = rows.get(d), szse.get(d)
                if a is None or b is None or a != b:
                    print(f"FAIL 两所日历不一致: {d} SSE={a} SZSE={b} → exit 1（数据异常）")
                    return None
    return sorted(rows.items())


def fetch_symbols(token):
    """stock_basic（上市中）→ [(market, code, name, board, is_st, list_date)]。

    board 未知 market 值 → 返回 None 并已打印该 code+原值（调用方 exit 2）。
    """
    code, msg, data = ts_post("stock_basic", token, {"list_status": "L"})
    if code != 0:
        print(f"FAIL stock_basic 后端 code={code} msg={msg} → 原样报出，不伪造")
        return None
    items = data.get("items") or []
    if not items:
        print("FAIL stock_basic 0 行 → exit 1（数据异常，不静默）")
        return None
    # 真实后端 fields="" 时列序与文档不一致（实测 market 列拿到的是行业缩写），
    # 按 fields 动态索引，不假设顺序
    cols = data.get("fields") or []
    need = ("ts_code", "symbol", "name", "market", "list_date")
    try:
        idx = {c: i for i, c in enumerate(cols)}
        ci = {c: idx[c] for c in need}
    except KeyError:
        print(f"环境不足：stock_basic 返回列缺失（fields={cols}，需 {need}）"
              f" → exit 2（源字段畸形）")
        return "MALFORMED"
    out, unknown = [], []
    for it in items:
        ts_code, symbol = it[ci["ts_code"]], it[ci["symbol"]]
        name, market = it[ci["name"]], it[ci["market"]]
        list_date = it[ci["list_date"]]
        suffix = ts_code[ts_code.rfind("."):] if "." in ts_code else ""
        mk = TS_SUFFIX.get(suffix)
        if mk is None or (symbol or "").strip() == "":
            print(f"环境不足：stock_basic 字段缺失/非法: {it} → exit 2（源数据畸形）")
            return "MALFORMED"
        board = BOARD_MAP.get(market)
        if board is None:
            unknown.append((ts_code, market))
            continue
        out.append((mk, symbol.strip(), name or "", board,
                    1 if "ST" in (name or "") else 0,
                    ymd2iso(list_date)))
    if unknown:
        for ts_code, market in unknown[:20]:
            print(f"FAIL 未知 board 源值: {ts_code} market={market}（映射表无此值，"
                  f"不许默认 main，按派单 exit 2）")
        print(f"FAIL 共 {len(unknown)} 个未知 market 值 → exit 2")
        return "UNKNOWN_BOARD"
    return out


def load_st_overrides(path):
    """--st-file：每行「market code is_st」（空白分隔，# 注释）→ {(market,code):(0/1,行号)}。

    行号随值返回，供覆盖时打印「第几行覆盖了哪个 code」可审计（openclaw 04:20 裁定）。
    """
    overrides = {}
    with open(path, encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            s = line.split("#", 1)[0].split()
            if not s:
                continue
            if len(s) != 3 or s[0] not in ("sh", "sz", "bj") or s[2] not in ("0", "1"):
                print(f"WARN --st-file 第 {ln} 行格式须为「market code 0|1」，"
                      f"该行跳过、不阻断（S5 同口径）: {line.strip()!r}")
                continue
            overrides[(s[0], s[1])] = (int(s[2]), ln)
    return overrides


def calendar_covered(db_path, start, end):
    """本地 trade_calendar 是否完整覆盖目标区间（省配额判定，openclaw 04:20 裁定③）。

    判据（04:35 修订，workbuddy 复审发现的洞漏洞）：**区间内**计数
    `COUNT(*) WHERE date BETWEEN start AND end` == 自然日跨度才算覆盖——
    PK=date 保证每日至多一行，区间行数==自然日数 ⇔ 区间内逐日都有行、无洞。
    旧版用全表 COUNT>=span 会被「区间外有行 + 区间内缺日」误判已覆盖，
    一旦首填后有洞就永远补不回来（正是 R-3c 降级成因）。
    查询异常一律按未覆盖处理（宁可烧一次配额，不静默跳过）。
    """
    import sqlite3
    s, e = ymd2iso(start), ymd2iso(end)
    if not (len(s) == 10 and len(e) == 10):
        return False
    try:
        conn = sqlite3.connect(db_path)
        n = conn.execute(
            "SELECT COUNT(*) FROM trade_calendar WHERE date >= ? AND date <= ?",
            (s, e)).fetchone()[0]
        conn.close()
    except sqlite3.Error:
        return False
    span = (datetime.date.fromisoformat(e) - datetime.date.fromisoformat(s)).days + 1
    return n >= span


def main():
    p = argparse.ArgumentParser(
        description="填 trade_calendar / meta_symbol（TuShare trade_cal + stock_basic）")
    p.add_argument("--start", default=None, help="日历起 YYYYMMDD（缺省=今天-2年）")
    p.add_argument("--end", default=None, help="日历止 YYYYMMDD（缺省=今天）")
    p.add_argument("--st-file", default=None,
                   help="人工覆盖 is_st：每行「market code 0|1」，# 注释")
    p.add_argument("--force", action="store_true",
                   help="强制重拉 trade_cal（默认本地已完整覆盖目标区间时跳过请求省配额）")
    p.add_argument("--cal-from-index", action="store_true",
                   help="日历改用 tx 腾讯 sh000001 指数日线派生（derived_from_index，"
                        "不耗 TuShare 配额；有 bar 即交易日）")
    p.add_argument("--skip-calendar", action="store_true",
                   help="只补 meta_symbol，不碰 trade_calendar（分开验证用）")
    args = p.parse_args()

    token = os.environ.get("TUSHARE_TOKEN")
    if not token:
        print("环境不足：TUSHARE_TOKEN 未设置（令牌只从环境读，不写死）")
        return 2
    today = datetime.date.today()
    end = args.end or today.strftime("%Y%m%d")
    start = args.start or (today.replace(year=today.year - 2)).strftime("%Y%m%d")

    root = repo_root()
    db_path = os.environ.get("MARKET_DB", os.path.join(root, "data", "market.db"))
    if not os.path.isfile(db_path):
        print(f"环境不足：目标库不存在（先跑 migrate.py）: {db_path}")
        return 2

    # 两源各自独立事务、各自落库、各自返回码（#48）：一源失败不得丢弃另一源
    # 已成功结果；部分成功最终退出码取「更严重」的源（env=2 优先于 data=1）。
    import sqlite3
    cal = None
    cal_fail = None   # (level, msg)：level 2=环境不足 / 1=数据异常
    cal_skipped = False   # 本次主动跳过日历（--skip-calendar / 本地已覆盖省配额）
    syms = None
    sym_fail = None
    n_cal_written = 0
    n_sym_written = 0
    n_over = 0

    # 1) 日历（SSE 单源落库 + SZSE 交叉校验尽力而为 / tx 索引派生兜底）
    if args.skip_calendar:
        cal_skipped = True
        print("▸ --skip-calendar：本次不碰 trade_calendar，只补 meta_symbol")
    elif args.cal_from_index:
        print("▸ trade_calendar 由 tx 指数日线派生（sh000001，derived_from_index；"
              "TuShare SSE 恢复后 --force 重跑默认模式即以官方日历覆盖并交叉校验）")
        try:
            cal = fetch_calendar_from_index(start, end)
        except RuntimeError as e:
            print(f"环境不足：{e}")
            cal_fail = (2, str(e))
        if cal_fail is None and cal == "INSUFFICIENT":
            cal_fail = (2, "派生日历被截断/不覆盖请求起点")  # 派生数据不足，不许静默截断
        elif cal_fail is None and cal is None:
            cal_fail = (1, "派生日历返回空")
    elif not args.force and calendar_covered(db_path, start, end):
        cal_skipped = True
        print(f"▸ 本地 trade_calendar 已完整覆盖 {start}~{end}，"
              f"跳过 TuShare 请求省配额（--force 可强制重拉），只补 meta_symbol")
    else:
        print(f"▸ trade_cal SSE 主数据 {start}~{end}（SZSE 交叉校验尽力而为；"
              f"trade_calendar 实际为 SSE 单源——PK=date 单列 + 免费档 1次/小时，"
              f"SZSE 仅校验、绝不落库，将来升积分再恢复双源）")
        try:
            cal = fetch_calendar(token, start, end)
        except RuntimeError as e:
            print(f"环境不足：{e}")
            cal_fail = (2, str(e))
        if cal_fail is None and cal is None:
            cal_fail = (1, "trade_cal 拉取失败（见上方 FAIL/WARN）")

    # 1.5) 日历独立事务落库（拉取成功即落库，不等品种源）
    if cal is not None and cal_fail is None:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            cur = conn.cursor()
            cur.executemany(
                "INSERT OR REPLACE INTO trade_calendar "
                "(date, is_trading_day, exchange) VALUES (?, ?, 'sh')",
                cal)
            conn.commit()
            n_cal_written = len(cal)
        except sqlite3.Error as e:
            conn.rollback()
            print(f"FAIL trade_calendar 写库失败：{e}")
            cal_fail = (2, f"写库失败 {e}")
        finally:
            conn.close()

    # 2) 品种元信息（独立拉取，独立于日历源）
    print("▸ stock_basic list_status=L（上市中）")
    try:
        syms = fetch_symbols(token)
    except RuntimeError as e:
        print(f"环境不足：{e}")
        sym_fail = (2, str(e))
    if sym_fail is None and syms == "UNKNOWN_BOARD":
        sym_fail = (2, "未知 board 源值")      # 派单第 2/5 条：映射表无此值 → exit 2
    elif sym_fail is None and syms == "MALFORMED":
        sym_fail = (2, "源字段畸形")           # 派单第 2/5 条：源字段畸形 → exit 2
    elif sym_fail is None and syms is None:
        sym_fail = (1, "stock_basic 后端失败或 0 行")  # 后端 code≠0 / 0 行 → 数据异常

    # 3) --st-file 人工覆盖（在源判定之后、品种落库之前）
    st_over = {}
    if args.st_file:
        if not os.path.isfile(args.st_file):
            # S5：可选人工覆盖文件缺席，不得让已成功拉到的品种作废；只告警跳过覆盖。
            print(f"WARN --st-file 不存在，跳过人工 is_st 覆盖（品种照常落库）: "
                  f"{args.st_file}")
        else:
            st_over = load_st_overrides(args.st_file)
            print(f"▸ st-file 覆盖来源: {args.st_file}（{len(st_over)} 条，人工覆盖优先于"
                  f"name 含 ST 判定）")

    # 3.5) 品种独立事务落库（含 st-file 覆盖；不因日历源失败而跳过）
    if syms is not None and sym_fail is None:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            cur = conn.cursor()
            rows = []
            for mk, code, name, board, is_st, list_date in syms:
                if (mk, code) in st_over:
                    val, ln = st_over[(mk, code)]
                    is_st, n_over = val, n_over + 1
                    print(f"  st-file 第 {ln} 行覆盖 {mk} {code} → is_st={val}"
                          f"（人工覆盖优先于 name 含 ST 判定）")
                rows.append((mk, code, name, board, is_st, list_date))
            cur.executemany(
                "INSERT OR REPLACE INTO meta_symbol "
                "(market, code, name, board, is_st, list_date) VALUES (?, ?, ?, ?, ?, ?)",
                rows)
            conn.commit()
            n_sym_written = len(rows)
        except sqlite3.Error as e:
            conn.rollback()
            print(f"FAIL meta_symbol 写库失败：{e}")
            sym_fail = (2, f"写库失败 {e}")
        finally:
            conn.close()

    # 4) 幂等自证 + 汇总（只读连接；写库已各自提交）
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        n_cal = cur.execute("SELECT COUNT(*) FROM trade_calendar").fetchone()[0]
        n_sym = cur.execute("SELECT COUNT(*) FROM meta_symbol").fetchone()[0]
        n_trd = cur.execute("SELECT COUNT(*) FROM trade_calendar "
                            "WHERE is_trading_day=1").fetchone()[0]
        n_st = cur.execute("SELECT COUNT(*) FROM meta_symbol WHERE is_st=1").fetchone()[0]
        boards = dict(cur.execute("SELECT board, COUNT(*) FROM meta_symbol "
                                  "GROUP BY board ORDER BY board").fetchall())
        touched = cur.execute("SELECT COUNT(*) FROM daily_kline").fetchone()[0] \
            if cur.execute("SELECT name FROM sqlite_master "
                           "WHERE type='table' AND name='daily_kline'").fetchone() else 0
    finally:
        conn.close()

    # 5) 各源结果分别报出：SKIP / A 已写 N 行 / B 失败原因（#48 要求的可区分日志）
    if cal_skipped:
        print(f"SKIP trade_calendar（本次跳过，表内共 {n_cal} 行，其中交易日 {n_trd}）")
    elif cal_fail:
        print(f"FAIL trade_calendar 本次未写入日历（原因：{cal_fail[1]}）")
    else:
        print(f"OK trade_calendar +{n_cal_written}（表内共 {n_cal} 行，其中交易日 {n_trd}）")
    if sym_fail:
        print(f"FAIL meta_symbol 本次未写入品种（原因：{sym_fail[1]}）")
    else:
        print(f"OK meta_symbol +{n_sym_written}（表内共 {n_sym} 行；st-file 覆盖 {n_over} 条）")
    if not cal_fail and not sym_fail:
        print(f"  board 分布: {json.dumps(boards, ensure_ascii=False)}"
              f"（is_st=1 共 {n_st}）")
    if touched:
        print(f"  （daily_kline 未动，仍 {touched} 行）")
    else:
        print("  （daily_kline 未动，0 行）")

    # 6) 退出码：全成功 0；部分成功/全失败非 0，env(2) 优先于 data(1)
    if cal_fail or sym_fail:
        if (cal_fail and cal_fail[0] == 2) or (sym_fail and sym_fail[0] == 2):
            return 2
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
