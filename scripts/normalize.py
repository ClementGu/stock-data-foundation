#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""normalize.py — C2 清洗（设计 §6）：raw/<D>/ → staged/<D>/kline.ndjson（契约行）。

输入（自动识别，有什么洗什么）：
  raw/<D>/tx/kline.ndjson   腾讯源（collect.py --src tx 产物）
  raw/<D>/vipdoc/**/lday/*.day  通达信二进制日线（人工兜底/权威源）

清洗规则（契约 contracts/market/field_contract.yaml）：
  market ∈ {sh,sz,bj}；code 6 位数字；date == 目标日；
  OHLC > 0；volume ≥ 0 整数（股）；amount_cents ≥ 0 整数（分）。
  不合规行整行进 staged/<D>/reject.jsonl（带原因），不中断。

src 通道标记（设计 v5.3 §2.6-8，openclaw 06:23 裁定：枚举 tdx/wind/manual/tx，em 本环境不可达）：
  tx 源行 → src=tx、provider=tx；
  vipdoc .day 行 → src=tdx、provider=tdx；--manual 时 → src=manual、provider=manual（设计 §6 兜底语义）。
  provider 与 src 同值由本步显式写入，C3 load 不做静默兜底。
ingested_at 由 C3 load 填（契约 source=loader），本步不写。

环境契约（设计 §2.7）：REPO_ROOT 环境变量，缺省用脚本定位的仓库根。
退出码：0 成功；1 失败；2 环境/配置不足。
"""
import argparse
import json
import os
import re
import struct
import sys

TDX_RECORD = struct.Struct("<IIIIIfII")  # date, open, high, low, close, amount, vol, reserved
_REQUIRED = ("market", "code", "date", "open", "high", "low", "close",
             "volume", "amount_cents")


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def tdx_market_of(path):
    """vipdoc 路径推断市场：sh/lday→sh，sz/lday→sz，其余按代码前缀兜底。"""
    parts = os.path.normpath(path).split(os.sep)
    if "sz" in parts:
        return "sz"
    if "sh" in parts:
        return "sh"
    return None


def validate(row, date, src):
    """契约校验：返回 (None, 原因) 或 (规范化行, None)。"""
    if not isinstance(row, dict):
        return None, "非 JSON 对象"
    for k in _REQUIRED:
        if k not in row:
            return None, f"缺字段 {k}"
    market, code = row["market"], str(row["code"])
    if market not in ("sh", "sz", "bj"):
        return None, f"market 非法: {market}"
    if not re.fullmatch(r"[0-9]{6}", code):
        return None, f"code 非法: {code}"
    if row["date"] != date:
        return None, f"日期不符: {row['date']} != {date}"
    try:
        o, h, low, c = (float(row["open"]), float(row["high"]),
                        float(row["low"]), float(row["close"]))
        vol = int(row["volume"])
        amt = int(row["amount_cents"])
    except (TypeError, ValueError) as e:
        return None, f"数值字段非法: {e}"
    if not (o > 0 and h > 0 and low > 0 and c > 0):
        return None, f"OHLC 须 > 0: {o},{h},{low},{c}"
    if h < max(o, c) or low > min(o, c):
        return None, f"OHLC 交叉矛盾: {o},{h},{low},{c}"
    if vol < 0 or amt < 0:
        return None, f"volume/amount_cents 须 ≥ 0: {vol},{amt}"
    return {"market": market, "code": code, "date": date,
            "open": o, "high": h, "low": low, "close": c,
            "volume": vol, "amount_cents": amt, "src": src, "provider": src}, None


def normalize_tx(root, date, rejects):
    """raw/<D>/tx/kline.ndjson → 契约行。"""
    src_file = os.path.join(root, "raw", date, "tx", "kline.ndjson")
    if not os.path.isfile(src_file):
        return []
    rows = []
    with open(src_file, "r", encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as e:
                rejects.append({"src": "tx", "line": ln, "reason": f"JSON 解析失败: {e}"})
                continue
            good, reason = validate(row, date, "tx")
            if good:
                rows.append(good)
            else:
                rejects.append({"src": "tx", "line": ln, "reason": reason})
    return rows


def normalize_tdx(root, date, src_tag, rejects):
    """vipdoc .day 二进制 → 契约行（只取目标日）。价格 int/100，amount float 元→分。"""
    vip = os.path.join(root, "raw", date, "vipdoc")
    if not os.path.isdir(vip):
        return []
    ymd = int(date.replace("-", ""))
    rows = []
    for dirpath, _dirs, files in os.walk(vip):
        for fn in files:
            if not fn.endswith(".day"):
                continue
            path = os.path.join(dirpath, fn)
            m = re.fullmatch(r"(?:sh|sz|bj)?(\d{6})\.day", fn)
            code = m.group(1) if m else None
            market = tdx_market_of(path)
            if not code or not market:
                rejects.append({"src": src_tag, "file": fn,
                                "reason": "文件名/路径无法推断 (market,code)"})
                continue
            try:
                with open(path, "rb") as f:
                    n = 0
                    while True:
                        buf = f.read(TDX_RECORD.size)
                        if len(buf) < TDX_RECORD.size:
                            break
                        n += 1
                        d, o, h, low, c, amt, vol, _res = TDX_RECORD.unpack(buf)
                        if d != ymd:
                            continue
                        # 过滤无效行情（退市/停牌占位 0 值）
                        if not (o and h and low and c):
                            rejects.append({"src": src_tag, "file": fn, "record": n,
                                            "reason": "OHLC 为 0（疑似停牌占位）"})
                            continue
                        rows.append({"market": market, "code": code, "date": date,
                                     "open": o / 100, "high": h / 100,
                                     "low": low / 100, "close": c / 100,
                                     "volume": vol, "amount_cents": int(round(amt * 100)),
                                     "src": src_tag, "provider": src_tag})
            except OSError as e:
                rejects.append({"src": src_tag, "file": fn, "reason": f"读取失败: {e}"})
    return rows


def main():
    p = argparse.ArgumentParser(description="C2 清洗：raw/<D>/ → staged/<D>/kline.ndjson")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    p.add_argument("--manual", action="store_true",
                   help="vipdoc 人工兜底模式：通道标记 src=manual（设计 §6）")
    args = p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    root = repo_root()
    staged = os.path.join(root, "staged", args.date)
    os.makedirs(staged, exist_ok=True)
    rejects = []
    rows = normalize_tx(root, args.date, rejects)
    tx_n = len(rows)
    rows += normalize_tdx(root, args.date, "manual" if args.manual else "tdx", rejects)
    tdx_n = len(rows) - tx_n
    with open(os.path.join(staged, "kline.ndjson"), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(os.path.join(staged, "reject.jsonl"), "w", encoding="utf-8") as f:
        for r in rejects:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"OK date={args.date} rows={len(rows)} (tx={tx_n} tdx={tdx_n}) rejects={len(rejects)} "
          f"out=staged/{args.date}/kline.ndjson")
    if not rows and not rejects:
        print("FAIL raw 目录没有任何可清洗输入（tx/kline.ndjson 与 vipdoc 均缺）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
