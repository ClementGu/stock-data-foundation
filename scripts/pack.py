#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pack.py — C4 出包 + 第 1 关 check1（设计 §3.1/§3.2/§4，openclaw M1-3 派单）。

读 staged/<date>/kline.ndjson（可选 factor/restatement），写 outbox/pkg/<date>/：
  kline.ndjson.zst   compression.zstd 压缩（Python ≥3.14 stdlib，不引新依赖）
  manifest.json     §3.2 全字段 + sign 防篡改
  checksums.txt     每个数据文件 sha256
  suspect.jsonl     第 1 关不过项（降级模式同样落盘，不静默）

manifest 要点（§3.2）：
  schema_version 整数 10000（1.0.0，MAJOR*10000+MINOR*100+PATCH，禁字符串比较）；
  generator.owner_app_id 由 env CLOUD_OWNER_APPID 注入（不写死）；
  kline 统计 rows/sum_amount_cents/sum_volume/min_date/max_date（整数分求和，P0-3）；
  schema_hash 与 migrate.py 同算法（对目标库 sqlite_master 确定性排序后 sha256），
  仅同版本完整性自检用，不跨版本比较（P0-2）；
  sign = sha256(去掉 sign 字段的 manifest 规范化串)。
  缺字段/缺 sha 直接拒出包。

第 1 关 check1（SOURCE_CROSSCHECK，设计 §4）：
  mode=none（默认）：云端无交叉源 → **降级**为连续性 + 异常值检查：
    连续性：OHLC>0、high≥max(open,close)、low≤min(open,close)、volume≥0、amount≥0；
    异常值：日内振幅 (high-low)/low > 50%、|close/open-1| > 30%、
            volume==0 但 high≠low（无成交却有价差）[口径推断，PR 中列明待 openclaw 确认]。
  结果写 run/<date>/c4_check1.json：check1=degraded（不得静默当 pass），
  suspect 明细写 outbox/pkg/<date>/suspect.jsonl。

环境契约（设计 §2.7）：REPO_ROOT（缺省脚本定位仓库根）；MARKET_DB（缺省
<repo>/data/market.db，schema_hash 来源）；SOURCE_CROSSCHECK（none|tdx，默认 none，
M1 仅实现 none 降级路径，tdx 待云端有源后接）；CLOUD_OWNER_APPID（generator 标识）。
退出码：0 成功；1 失败；2 环境/配置不足。
"""
import argparse
import datetime
import hashlib
import json
import os
import sys

try:
    from compression import zstd
except ImportError:
    print("环境不足：需 Python ≥3.14（stdlib compression.zstd），请用 python3.14 调用本脚本")
    sys.exit(2)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migrate import schema_hash as db_schema_hash  # noqa: E402

SCHEMA_VERSION = 10000  # 1.0.0：MAJOR*10000+MINOR*100+PATCH（P0-2 整数）
_CST = datetime.timezone(datetime.timedelta(hours=8))

# 第 1 关降级口径（SOURCE_CROSSCHECK=none；[推断] 待 openclaw 确认）
AMP_LIMIT = 0.50      # 日内振幅 (high-low)/low 上限
CHANGE_LIMIT = 0.30   # |close/open - 1| 上限


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def now_rfc3339():
    return datetime.datetime.now(_CST).isoformat(timespec="seconds")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_no_sign(manifest):
    """去 sign 字段的规范化串（排序键 + 紧分隔，判稳）。"""
    m = {k: v for k, v in manifest.items() if k != "sign"}
    return json.dumps(m, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def check1_degraded(rows):
    """降级模式第 1 关：连续性 + 异常值。返回 (suspects, stats)。"""
    suspects = []
    for ln, r in enumerate(rows, 1):
        o, h, low, c = r["open"], r["high"], r["low"], r["close"]
        vol, amt = r["volume"], r["amount_cents"]
        tag = r.get("market"), r.get("code")
        if min(o, h, low, c) <= 0 or h < max(o, c) or low > min(o, c):
            suspects.append({"line": ln, "id": tag, "reason": "OHLC 连续性破坏"})
            continue
        if vol < 0 or amt < 0:
            suspects.append({"line": ln, "id": tag, "reason": "量/额为负"})
            continue
        if low > 0 and (h - low) / low > AMP_LIMIT:
            suspects.append({"line": ln, "id": tag,
                             "reason": f"日内振幅 {((h - low) / low):.2%} > {AMP_LIMIT:.0%}"})
        elif o > 0 and abs(c / o - 1) > CHANGE_LIMIT:
            suspects.append({"line": ln, "id": tag,
                             "reason": f"日内涨跌 {abs(c / o - 1):.2%} > {CHANGE_LIMIT:.0%}"})
        elif vol == 0 and h != low:
            suspects.append({"line": ln, "id": tag, "reason": "零成交量却有价差"})
    return suspects


def load_staged_rows(root, date, name):
    path = os.path.join(root, "staged", date, name)
    if not os.path.isfile(path):
        return None
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def main():
    p = argparse.ArgumentParser(description="C4 出包 + 第 1 关 check1")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    args = p.parse_args()

    import re
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    root = repo_root()
    date = args.date

    # 环境前置
    owner_app_id = os.environ.get("CLOUD_OWNER_APPID")
    if not owner_app_id:
        print("环境不足：CLOUD_OWNER_APPID 未设置（generator 标识，env 注入不写死）")
        return 2
    db_path = os.environ.get("MARKET_DB", os.path.join(root, "data", "market.db"))
    if not os.path.isfile(db_path):
        print(f"环境不足：目标库不存在（schema_hash 来源）: {db_path}")
        return 2
    mode = os.environ.get("SOURCE_CROSSCHECK", "none")
    if mode not in ("none", "tdx"):
        print(f"FAIL SOURCE_CROSSCHECK 非法: {mode}（none|tdx）")
        return 1
    if mode == "tdx":
        print("FAIL M1 未接 tdx 交叉源（云端无当日源文件），请 SOURCE_CROSSCHECK=none 走降级")
        return 1

    # 输入
    kline_rows = load_staged_rows(root, date, "kline.ndjson")
    if not kline_rows:
        print(f"FAIL 没有可出包数据: staged/{date}/kline.ndjson 不存在或为空（先跑 collect+normalize）")
        return 1
    factor_rows = load_staged_rows(root, date, "factor.ndjson")
    restatement_rows = load_staged_rows(root, date, "restatement.ndjson")

    # 第 1 关（降级）——不得静默当 pass
    suspects = check1_degraded(kline_rows)
    blocked = len(suspects) > 50 or len(suspects) > 0.01 * len(kline_rows)
    check1_meta = {"check1": "degraded", "mode": mode, "rows": len(kline_rows),
                    "suspects": len(suspects), "blocked": blocked}
    print(f"▸ 第1关 check1（{mode} 降级：连续性+异常值）：suspect {len(suspects)} 项 "
          f"（meta check1=degraded，不冒充 pass）")

    # C4 阻断（设计 §6）：suspect > 50 或 > 当日 1% → 不发包、告警、清理已写出的包
    if blocked:
        pkg_dir = os.path.join(root, "outbox", "pkg", date)
        os.makedirs(pkg_dir, exist_ok=True)
        with open(os.path.join(pkg_dir, "suspect.jsonl"), "w", encoding="utf-8") as f:
            for s in suspects:
                f.write(json.dumps(s, ensure_ascii=False) + "\n")
        # 清理已写出的包文件（防旧包/半成品被误用）
        for stale in ("kline.ndjson.zst", "factor.ndjson.zst",
                      "restatement.ndjson.zst", "manifest.json", "checksums.txt"):
            p = os.path.join(pkg_dir, stale)
            if os.path.isfile(p):
                os.remove(p)
        run_dir = os.path.join(root, "run", date)
        os.makedirs(run_dir, exist_ok=True)
        with open(os.path.join(run_dir, "c4_check1.json"), "w", encoding="utf-8") as f:
            json.dump(check1_meta, f, ensure_ascii=False, indent=2)
        with open(os.path.join(run_dir, "c4_pack.json"), "w", encoding="utf-8") as f:
            json.dump({"status": "blocked_check1", "date": date,
                        "suspects": len(suspects)}, f, ensure_ascii=False, indent=2)
        print(f"FAIL 第1关阻断：suspect {len(suspects)} 项 > 50 或 > 当日 1%"
              f"（{len(kline_rows)} 行）→ 不发包，包目录已清理（设计 §6 C4）")
        return 1

    # schema_hash（与 migrate 同算法，同版本自检）
    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        shash = db_schema_hash(conn)
    finally:
        conn.close()

    # 出包目录
    pkg_dir = os.path.join(root, "outbox", "pkg", date)
    os.makedirs(pkg_dir, exist_ok=True)

    # zstd 压缩（compression.zstd bytes API；单日 ndjson MB 量级，内存压可行）
    src_kline = os.path.join(root, "staged", date, "kline.ndjson")
    out_kline = os.path.join(pkg_dir, "kline.ndjson.zst")
    with open(src_kline, "rb") as f:
        payload = f.read()
    with open(out_kline, "wb") as f:
        f.write(zstd.compress(payload))

    files = {"kline.ndjson.zst": sha256_file(out_kline)}
    if factor_rows is not None:
        out_f = os.path.join(pkg_dir, "factor.ndjson.zst")
        with open(os.path.join(root, "staged", date, "factor.ndjson"), "rb") as fi:
            fp = fi.read()
        with open(out_f, "wb") as fo:
            fo.write(zstd.compress(fp))
        files["factor.ndjson.zst"] = sha256_file(out_f)
    if restatement_rows is not None:
        out_r = os.path.join(pkg_dir, "restatement.ndjson.zst")
        with open(os.path.join(root, "staged", date, "restatement.ndjson"), "rb") as fi:
            rp = fi.read()
        with open(out_r, "wb") as fo:
            fo.write(zstd.compress(rp))
        files["restatement.ndjson.zst"] = sha256_file(out_r)

    if len(files) != 1 + (factor_rows is not None) + (restatement_rows is not None):
        print("FAIL 出包文件数与预期不符（缺 sha 拒出包）")
        return 1

    # kline 统计（P0-3 整数分求和）
    sum_amt = sum(int(r["amount_cents"]) for r in kline_rows)
    sum_vol = sum(int(r["volume"]) for r in kline_rows)
    dates = [r["date"] for r in kline_rows]

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "date": date,
        "created_at": now_rfc3339(),
        "tz": "Asia/Shanghai",
        "generator": {"role": "cloud", "owner": "豆包工作", "owner_app_id": owner_app_id},
        "kline": {"present": True, "rows": len(kline_rows),
                  "sum_amount_cents": sum_amt, "sum_volume": sum_vol,
                  "min_date": min(dates), "max_date": max(dates)},
        "factor": ({"present": True, "rows": len(factor_rows),
                    "codes": [r.get("code") for r in factor_rows],
                    "versions": {r.get("code"): r.get("version") for r in factor_rows}}
                   if factor_rows is not None else {"present": False, "rows": 0}),
        "restatement": ({"present": True, "rows": len(restatement_rows)}
                        if restatement_rows is not None else {"present": False, "rows": 0}),
        "files": files,
        "schema_hash": shash,
    }
    manifest["sign"] = hashlib.sha256(
        canonical_no_sign(manifest).encode("utf-8")).hexdigest()

    with open(os.path.join(pkg_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    with open(os.path.join(pkg_dir, "checksums.txt"), "w", encoding="utf-8") as f:
        for name, sha in sorted(files.items()):
            f.write(f"{sha}  {name}\n")

    with open(os.path.join(pkg_dir, "suspect.jsonl"), "w", encoding="utf-8") as f:
        for s in suspects:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")

    # run/<date>/ 状态（与 c1/c3 同模式）
    run_dir = os.path.join(root, "run", date)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "c4_check1.json"), "w", encoding="utf-8") as f:
        json.dump(check1_meta, f, ensure_ascii=False, indent=2)
    with open(os.path.join(run_dir, "c4_pack.json"), "w", encoding="utf-8") as f:
        json.dump({"status": "ok", "date": date, "files": sorted(files),
                   "rows": len(kline_rows), "suspects": len(suspects)},
                  f, ensure_ascii=False, indent=2)

    print(f"OK date={date} rows={len(kline_rows)} files={sorted(files)} "
          f"sign={manifest['sign'][:12]}… out=outbox/pkg/{date}")
    print(f"  check1=degraded suspects={len(suspects)}（suspect.jsonl 已落盘）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
