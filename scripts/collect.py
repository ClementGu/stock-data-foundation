#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""collect.py — C1 拉取（设计 §6）：把当日行情落到 raw/<D>/，不做清洗（那是 C2 的事）。

数据源（--src）：
  tx   腾讯免费行情（默认）：qt.gtimg.cn 批量快照——OHLC/成交量(手)/成交额(万元)，
       响应带 yyyymmddHHMMSS 时间戳，collect 校验时间戳与目标交易日一致（防隔夜旧数据
       冒充当日）。收盘后运行时快照即当日日线（M1 范围=当日行，设计 §6「交易日收盘后」）。
       品种清单：--codes 文件 或 --all（新浪 getHQNodeData hs_a 全市场，含北交所）。
       选型依据（实测，见 artifacts/M1/collect.md）：云端出口代理对东财域名 TLS 断裂，
       腾讯/新浪两域在云、Mac 两端全通。
  tdx  通达信 vipdoc（设计 §6 C1 的人工兜底路径）：不解析（解析在 normalize），
       仅校验 raw/<D>/vipdoc/**/lday/*.day 存在并登记清单。
  tushare  TuShare Pro（M2-2 补充源，设计 §2.6-8 三元组）：纯 urllib POST，
       daily(trade_date=) 一次拉全市场当日日线；adj_factor 同日复权因子只采集
       落 raw/（复权重算属 M2-3，本源不碰 adj_price）。令牌只读 TUSHARE_TOKEN，
       缺失 exit 2「环境不足」；后端 code≠0 原样报错误码，不伪造不静默。

环境契约（设计 §2.7）：REPO_ROOT 环境变量，缺省用脚本定位的仓库根；
TX_API_BASE / SINA_API_BASE / SINA_REFERER / TUSHARE_API_BASE 环境变量可覆盖
默认域名（openclaw 裁定②）。
输出：raw/<D>/tx/kline.ndjson（一行一 JSON：market/code/name/date/OHLC/
volume(股)/amount_cents(分)）+ run/<D>/c1_collect.json 状态。
退出码：0 成功；1 失败；2 环境/配置不足。
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

# openclaw 裁定②：不写死域名，环境变量可覆盖（TX_API_BASE / SINA_API_BASE / SINA_REFERER）
TX_QT_URL = os.environ.get("TX_API_BASE", "https://qt.gtimg.cn/q=")
SINA_LIST_URL = (os.environ.get("SINA_API_BASE",
                  "https://vip.stock.finance.sina.com.cn")
                 + "/quotes_service/api/"
                 "json_v2.php/Market_Center.getHQNodeData")
TUSHARE_API_BASE = os.environ.get("TUSHARE_API_BASE", "https://api.tushare.pro")
REQ_TIMEOUT = 30
HTTP_UA = "Mozilla/5.0 (compatible; stock-collect/1.0)"
SINA_REFERER = os.environ.get("SINA_REFERER", "https://finance.sina.com.cn")
BATCH = 50          # qt.gtimg.cn 每请求品种数
PAGE = 100          # 新浪清单每页品种数
SLEEP = 0.3         # 请求间隔（免费接口限速保护）
TS_MARKET = {"SH": "sh", "SZ": "sz", "BJ": "bj"}  # ts_code 后缀 → market


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def http_get(url, retries=3, referer=None):
    """GET 返回 bytes；3 次重试（2s/5s 退避），全失败抛 RuntimeError。"""
    last = None
    for attempt in range(retries):
        try:
            headers = {"User-Agent": HTTP_UA}
            if referer:
                headers["Referer"] = referer
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=REQ_TIMEOUT) as r:
                return r.read()
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
            last = e
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"请求失败（{retries} 次重试后）: {url} 最后错误: {last}")


def parse_code_token(tok):
    """'sh600519' / '600519' / 'sz000001' → (market, code)；非法返回 None。"""
    tok = tok.strip().lower()
    m = re.fullmatch(r"(sh|sz|bj)?([0-9]{6})", tok)
    if not m:
        return None
    prefix, code = m.group(1), m.group(2)
    if not prefix:
        if code.startswith(("60", "68")):
            prefix = "sh"
        elif code.startswith(("43", "83", "87", "88", "92")):
            prefix = "bj"
        else:
            prefix = "sz"
    return prefix, code


def fetch_sina_universe():
    """新浪 hs_a 全市场清单 → [symbol(如 bj920000)]；空列表=失败。"""
    out, page = [], 1
    while True:
        body = http_get(
            SINA_LIST_URL + "?" + urllib.parse.urlencode({
                "page": page, "num": PAGE, "sort": "symbol", "asc": 1,
                "node": "hs_a", "symbol": "", "_s_r_a": "page"}),
            referer=SINA_REFERER)
        try:
            rows = json.loads(body.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return out if out else []
        if not rows:
            break
        for r in rows:
            sym = str(r.get("symbol") or "")
            if re.fullmatch(r"(sh|sz|bj)[0-9]{6}", sym):
                out.append(sym)
        if len(rows) < PAGE:
            break
        page += 1
        time.sleep(SLEEP)
    return out


def parse_qt_response(body, date):
    """qt.gtimg.cn GBK 响应 → (rows, missing, errors)。

    字段（~分隔）：1名 2码 3现价 4昨收 5今开 33高 34低 36量(手) 37额(万元) 30时间戳。
    时间戳前 8 位须等于目标交易日（收盘后快照才作数），否则记 stale 不采。
    """
    rows, missing, errors = [], [], []
    for chunk in body.decode("gbk", "replace").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        sym = chunk.split("=", 1)[0].split("_")[-1].strip()
        m = re.fullmatch(r"(sh|sz|bj)([0-9]{6})", sym)
        if not m:
            continue
        market, code = m.group(1), m.group(2)
        payload = chunk.split("=", 1)[1].strip().strip('"')
        parts = payload.split("~")
        if len(parts) < 40:
            missing.append(sym)  # 无数据/退市占位
            continue
        try:
            ts = parts[30]
            if not ts.startswith(date.replace("-", "")):
                errors.append(f"{sym}: 快照时间戳 {ts[:8]} != {date}（旧数据，拒采）")
                continue
            row = {
                "market": market, "code": code, "name": parts[1], "date": date,
                "open": float(parts[5]), "high": float(parts[33]),
                "low": float(parts[34]), "close": float(parts[3]),
                "volume": int(round(float(parts[36]) * 100)),         # 手 → 股
                "amount_cents": int(round(float(parts[37]) * 10000 * 100)),  # 万元 → 分
            }
            if row["open"] <= 0 or row["close"] <= 0:
                missing.append(sym)  # 停牌占位
                continue
            rows.append(row)
        except (ValueError, IndexError) as e:
            errors.append(f"{sym}: 解析失败 {e}")
    return rows, missing, errors


def refill_missing(missing, date, log=print):
    """批量缺行品种单只补拉（openclaw 裁定⑤）：每只重试 2 次。

    返回 (补齐行, 仍缺失)。停牌/退市占位单只重试后仍缺 → 维持 missing，
    交给日对账口径暴露。网络全失败不抛出，按仍缺失处理。
    """
    rows, still = [], []
    for sym in missing:
        got = None
        for _attempt in range(2):
            try:
                body = http_get(TX_QT_URL + sym)
            except RuntimeError:
                time.sleep(SLEEP)
                continue
            r_rows, _m, _e = parse_qt_response(body, date)
            if r_rows:
                got = r_rows[0]
                break
            time.sleep(SLEEP)
        if got:
            rows.append(got)
            log(f"  补齐 {sym}（单只重试成功）")
        else:
            still.append(sym)
        time.sleep(SLEEP)
    return rows, still


def cmd_tx(cfg, args):
    date = args.date
    ymd = date.replace("-", "")
    if args.codes:
        syms = []
        with open(args.codes, "r", encoding="utf-8") as f:
            for line in f:
                tok = parse_code_token(line)
                if tok:
                    syms.append(tok[0] + tok[1])
                elif line.strip():
                    print(f"WARN 无法解析代码行: {line.strip()}")
        if not syms:
            print("FAIL codes 文件里没有有效代码")
            return 1
    else:
        print("▸ 拉取全市场清单（新浪 hs_a）…")
        syms = fetch_sina_universe()
        if not syms:
            print("FAIL 全市场清单拉取失败")
            return 1
        if args.limit:
            syms = syms[:args.limit]
    raw_dir = os.path.join(cfg["root"], "raw", date, "tx")
    os.makedirs(raw_dir, exist_ok=True)
    out_file = os.path.join(raw_dir, "kline.ndjson")
    rows, missing, errors = [], [], []
    t0 = time.time()
    for i in range(0, len(syms), BATCH):
        batch = syms[i:i + BATCH]
        body = http_get(TX_QT_URL + ",".join(batch))
        b_rows, b_missing, b_errors = parse_qt_response(body, date)
        rows += b_rows
        missing += b_missing
        errors += b_errors
        done = min(i + BATCH, len(syms))
        if done % 500 == 0 or done == len(syms):
            print(f"  进度 {done}/{len(syms)} 已取 {len(rows)}")
        time.sleep(SLEEP)
    # openclaw 裁定⑤：批量缺行品种单只补拉（qt 批量响应偶发缺行，重试可恢复）
    _refill_rows, missing = refill_missing(missing, date)
    _refilled = len(_refill_rows)
    rows += _refill_rows
    with open(out_file, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    dt = time.time() - t0
    write_stage_status(cfg, date, "c1_collect", {
        "src": "tx", "status": "ok" if rows else "empty",
        "duration_ms": int(dt * 1000), "rows": len(rows),
        "universe": len(syms), "missing": len(missing),
        "errors": len(errors), "out": rel(cfg, out_file),
        "refilled": _refilled,
    })
    print(f"OK src=tx date={date} universe={len(syms)} rows={len(rows)} "
          f"missing={len(missing)} errors={len(errors)} time={dt:.1f}s out={rel(cfg, out_file)}")
    if errors:
        print(f"WARN {len(errors)} 条拒采/失败：{errors[:5]}{'…' if len(errors) > 5 else ''}")
    return 0 if rows else 1


def cmd_tdx(cfg, args):
    date = args.date
    vip = os.path.join(cfg["root"], "raw", date, "vipdoc")
    found = []
    for dirpath, _dirnames, filenames in os.walk(vip):
        for fn in filenames:
            if fn.endswith(".day"):
                found.append(os.path.join(dirpath, fn))
    if not found:
        print(f"FAIL vipdoc 下没有 .day 文件（应放 {rel(cfg, vip)}/…/lday/，见设计 §6 C1 兜底）")
        return 1
    manifest = os.path.join(cfg["root"], "raw", date, "tdx", "manifest.json")
    os.makedirs(os.path.dirname(manifest), exist_ok=True)
    with open(manifest, "w", encoding="utf-8") as f:
        json.dump({"date": date, "files": [rel(cfg, p) for p in sorted(found)]},
                  f, ensure_ascii=False, indent=2)
    write_stage_status(cfg, date, "c1_collect", {
        "src": "tdx", "status": "ok", "files": len(found),
        "out": rel(cfg, manifest),
    })
    print(f"OK src=tdx date={date} day_files={len(found)} manifest={rel(cfg, manifest)}")
    return 0


def ts_post(api_name, token, params, retries=3):
    """TuShare Pro REST：POST JSON → (code, msg, data)。3 次重试（2s/5s 退避）。

    data = {"fields": [...], "items": [[...], ...]}；网络全失败抛 RuntimeError。
    code≠0（权限/积分不足）不在此抛，原样返回给调用方报出（禁止伪造）。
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


def ts_rows_to_kline(data, date, limit=None):
    """daily 接口 data → 契约同构行（market/code/date/OHLC/volume 股/amount_cents 分）。

    单位（派单 M2-2）：open/high/low/close 元；vol 手→股 ×100；
    amount 千元→分 ×100000；trade_date YYYYMMDD → YYYY-MM-DD。
    停牌行（接口不提供）天然缺行；vol/amount 空 → 拒采记 errors。
    """
    fields = data.get("fields") or []
    items = data.get("items") or []
    idx = {f: i for i, f in enumerate(fields)}
    need = ("ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount")
    for f in need:
        if f not in idx:
            return [], [f"后端响应缺字段 {f}（fields={fields}）"]
    rows, errors = [], []
    ymd = date.replace("-", "")
    if limit:
        items = items[:limit]
    for it in items:
        try:
            m = re.fullmatch(r"([0-9]{6})\.(SH|SZ|BJ)", str(it[idx["ts_code"]]).upper())
            if not m:
                errors.append(f"ts_code 非法: {it[idx['ts_code']]}")
                continue
            code, suf = m.group(1), m.group(2)
            if str(it[idx["trade_date"]]) != ymd:
                errors.append(f"{code}: trade_date {it[idx['trade_date']]} != {date}")
                continue
            o, h = float(it[idx["open"]]), float(it[idx["high"]])
            low, c = float(it[idx["low"]]), float(it[idx["close"]])
            if not (o > 0 and h > 0 and low > 0 and c > 0):
                continue  # 停牌/占位 0 值行：不采不误报
            rows.append({
                "market": TS_MARKET[suf], "code": code, "date": date,
                "open": o, "high": h, "low": low, "close": c,
                "volume": int(round(float(it[idx["vol"]]) * 100)),        # 手 → 股
                "amount_cents": int(round(float(it[idx["amount"]]) * 100000)),  # 千元 → 分
            })
        except (ValueError, TypeError, IndexError) as e:
            errors.append(f"{it[idx['ts_code']]}: 解析失败 {e}")
    return rows, errors


def cmd_tushare(cfg, args):
    date = args.date
    token = os.environ.get("TUSHARE_TOKEN")
    if not token:
        print("FAIL 环境不足：未设置 TUSHARE_TOKEN（TuShare Pro 令牌，注册 "
              "tushare.pro 获取；按派单 M2-2 缺令牌必须 exit 2，不静默不空跑）")
        return 2
    ymd = date.replace("-", "")
    raw_dir = os.path.join(cfg["root"], "raw", date, "tushare")
    os.makedirs(raw_dir, exist_ok=True)
    t0 = time.time()
    # ① daily 全市场当日行（一次请求；接口说明：交易日 15-16 点入库）
    code, msg, data = ts_post("daily", token, {"trade_date": ymd})
    if code != 0:
        print(f"FAIL TuShare daily 后端错误 code={code} msg={msg}（权限/积分不足按"
              f"派单原样报出，不伪造数据）")
        return 1
    rows, errors = ts_rows_to_kline(data, date, limit=args.limit)
    out_file = os.path.join(raw_dir, "kline.ndjson")
    with open(out_file, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    # ② adj_factor 当日全市场复权因子（只采集落 raw/，重算属 M2-3）
    time.sleep(SLEEP)
    af_code, af_msg, af_data = ts_post("adj_factor", token, {"trade_date": ymd})
    af_file = os.path.join(raw_dir, "adj_factor.ndjson")
    af_rows = 0
    if af_code != 0:
        # daily 已成功先落盘；adj_factor 权限不足（2000 积分起）原样报错退出
        print(f"WARN TuShare adj_factor 后端错误 code={af_code} msg={af_msg}"
              f"（只采集失败：按派单原样报出，不伪造；复权重算属 M2-3）")
    else:
        af_idx = {f: i for i, f in enumerate(af_data.get("fields") or [])}
        with open(af_file, "w", encoding="utf-8") as f:
            for it in af_data.get("items") or []:
                f.write(json.dumps({
                    "ts_code": it[af_idx["ts_code"]],
                    "trade_date": it[af_idx["trade_date"]],
                    "adj_factor": it[af_idx["adj_factor"]],
                }, ensure_ascii=False) + "\n")
                af_rows += 1
    dt = time.time() - t0
    write_stage_status(cfg, date, "c1_collect", {
        "src": "tushare", "status": "ok" if rows else "empty",
        "duration_ms": int(dt * 1000), "rows": len(rows),
        "errors": len(errors), "adj_factor_rows": af_rows,
        "adj_factor_status": "ok" if af_code == 0 else f"backend_error:{af_code}",
        "out": rel(cfg, out_file),
    })
    print(f"OK src=tushare date={date} rows={len(rows)} errors={len(errors)} "
          f"adj_factor={af_rows}{'(backend_error)' if af_code != 0 else ''} "
          f"time={dt:.1f}s out={rel(cfg, out_file)}")
    if errors:
        print(f"WARN {len(errors)} 条拒采：{errors[:5]}{'…' if len(errors) > 5 else ''}")
    return 0 if rows else 1


def rel(cfg, path):
    return os.path.relpath(path, cfg["root"])


def write_stage_status(cfg, date, stage, payload):
    run_dir = os.path.join(cfg["root"], "run", date)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, stage + ".json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def main():
    p = argparse.ArgumentParser(description="C1 拉取：当日行情 → raw/<D>/")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    p.add_argument("--src", choices=["tx", "tdx", "tushare"], default="tx",
                   help="数据源：tx=腾讯免费行情（默认）/ tdx=本地 vipdoc / "
                        "tushare=TuShare Pro 补充源（M2-2）")
    p.add_argument("--codes", default=None,
                   help="品种清单文件（每行一个，如 sh600519；tx 源用；缺省=全市场）")
    p.add_argument("--limit", type=int, default=None, help="全市场模式下限制品种数（冒烟用；tushare=截取响应前 N 行）")
    args = p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    cfg = {"root": repo_root()}
    try:
        if args.src == "tx":
            return cmd_tx(cfg, args)
        if args.src == "tushare":
            return cmd_tushare(cfg, args)
        return cmd_tdx(cfg, args)
    except RuntimeError as e:
        print(f"FAIL {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
