#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pack.py — C4 出包 + 第 1 关 check1（设计 §3.1/§3.2/§4，openclaw M1-3 派单）。

读 staged/<date>/kline.ndjson（权威通道）+ staged/<date>/kline_tushare.ndjson
（tushare 补充源，分文件见 openclaw 00:53 裁定；可选 factor/restatement），
写 outbox/pkg/<date>/：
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


# --- 双源比对（派单 M2-2 / 设计 §13 B10）：tx vs tushare，只记录不改数 --------
# 两套计数、两套阈值，不得合并（openclaw 00:36 裁定）：
#   同源 suspects（连续性/异常值）      → >50 或 >1% 阻断整包（既有口径，零削弱）
#   跨源 dual_suspects（精度差/单条差异）→ 不参与 blocked；量大且面广
#     （绝对数 > DUAL_DRIFT_ABS 且占可比对 > DUAL_DRIFT_RATIO）才判
#     「源疑似整体漂移」独立不出包，与单条精度差分开。
DUAL_CLOSE_LIMIT = 0.005     # close 相对差 > 0.5% → suspect（只记录）
DUAL_AMOUNT_LIMIT = 0.0005   # amount 相对差 > 0.05%（B10 跨源容差）→ suspect（只记录）
DUAL_DRIFT_ABS = 200         # 跨源差异绝对数（与占比同时超才算整体漂移）
DUAL_DRIFT_RATIO = 0.05      # 跨源差异占可比对比例（>5% 且绝对数>200 → 漂移）
_SRC_PRIORITY = {"tx": 0, "tushare": 1, "tdx": 2, "manual": 2}  # 多源择优（tx 权威）


def dual_source_compare(rows):
    """同 (market,code) 的 tx vs tushare 行比对 → (suspects, compared)。

    close |Δ|/tx > 0.5% 或 amount_cents |Δ|/tx > 0.05% → 该品种进 suspect
    （只记录不改数，单条差异不整包拒收——WBS 第 39 行「不误杀」）。
    tushare 补缺行（tx 无对手）不比对。返回 suspect 明细与可比对数。
    """
    tx = {(r.get("market"), r.get("code")): r for r in rows if r.get("src") == "tx"}
    ts = {(r.get("market"), r.get("code")): r for r in rows if r.get("src") == "tushare"}
    suspects, compared = [], 0
    for key in sorted(set(tx) & set(ts)):
        x, t = tx[key], ts[key]
        compared += 1
        tag = list(key)
        if x["close"] > 0 and abs(t["close"] - x["close"]) / x["close"] > DUAL_CLOSE_LIMIT:
            suspects.append({
                "id": tag, "reason": "双源 close 差异",
                "detail": f"|Δ|/tx={abs(t['close'] - x['close']) / x['close']:.4%}"
                          f" > {DUAL_CLOSE_LIMIT:.2%}",
                "tx_close": x["close"], "tushare_close": t["close"]})
        if (x["amount_cents"] > 0
                and abs(t["amount_cents"] - x["amount_cents"]) / x["amount_cents"]
                > DUAL_AMOUNT_LIMIT):
            suspects.append({
                "id": tag, "reason": "双源 amount 差异",
                "detail": f"|Δ|/tx={abs(t['amount_cents'] - x['amount_cents']) / x['amount_cents']:.4%}"
                          f" > {DUAL_AMOUNT_LIMIT:.3%}（B10 跨源容差）",
                "tx_amount_cents": x["amount_cents"],
                "tushare_amount_cents": t["amount_cents"]})
    return suspects, compared


def authoritative_rows(rows):
    """权威行集合（派单 M2-2「主表单权威行」）：同 (market,code,date) 多源
    行择优选 src（tx 权威 > tushare > tdx/manual）；同 src 的重复行**保留**——
    重复属 C2 缺陷，须由本地关 R-3d 包内重复拒收兜底，本步不静默吞行。
    与 C3 load 的 PK DO NOTHING 行为一致（normalize 保证 tx 行在前）。

    返回 (权威行列表, filled_by_supplementary 清单)：清单逐 code 记录
    「主源 tx 无、次源 tushare 补位」的行（openclaw 00:22 裁定：显式留痕，
    不许静默先到先得；主源恢复供给后人工确认是否换回）。
    """
    best, has_tx = {}, set()
    for r in rows:
        key = (r.get("market"), r.get("code"), r.get("date"))
        pri = _SRC_PRIORITY.get(r.get("src"), 3)
        if r.get("src") == "tx":
            has_tx.add(key)
        if key not in best or pri < best[key]:
            best[key] = pri
    out = []
    for r in rows:
        key = (r.get("market"), r.get("code"), r.get("date"))
        if _SRC_PRIORITY.get(r.get("src"), 3) == best[key]:
            out.append(r)
    filled = [{"market": k[0], "code": k[1], "provider": "tushare", "date": k[2]}
              for k in sorted(best) if k not in has_tx and best[k] == 1]
    return out, filled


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
    if mode not in ("none", "tdx", "dual"):
        print(f"FAIL SOURCE_CROSSCHECK 非法: {mode}（none|tdx|dual）")
        return 1
    if mode == "tdx":
        print("FAIL M1 未接 tdx 交叉源（云端无当日源文件），请 SOURCE_CROSSCHECK=none 走降级")
        return 1

    # 输入
    kline_rows = load_staged_rows(root, date, "kline.ndjson")
    if not kline_rows:
        print(f"FAIL 没有可出包数据: staged/{date}/kline.ndjson 不存在或为空（先跑 collect+normalize）")
        return 1
    # B 分文件适配（A 合入 1bc1a03 后 staged 按源分文件）：tushare 补充源行
    # 独立落 kline_tushare.ndjson（只供双源比对与补缺），权威文件永不被并入
    ts_rows = load_staged_rows(root, date, "kline_tushare.ndjson") or []
    factor_rows = load_staged_rows(root, date, "factor.ndjson")
    restatement_rows = load_staged_rows(root, date, "restatement.ndjson")

    # 权威行（tx 优先去重，tushare 补缺；与 C3 load PK 行为一致）——
    # 连续性检查/出包/manifest 均按权威行；双源比对按两文件合并全行
    # （tx vs tushare 各自为证）；纯 tx 场景 ts_rows 为空、行为与 M1 完全一致
    all_rows = kline_rows + ts_rows
    auth_rows, filled_sup = authoritative_rows(all_rows)
    has_tushare = bool(ts_rows)
    if has_tushare and mode == "none":
        mode = "dual"  # staged 有第二源行即自动升级比对（不静默放弃交叉校验）
        print("▸ 检测到 tushare 补充源行：SOURCE_CROSSCHECK 自动升级 dual")

    # 第 1 关——两套计数分开（openclaw 00:36）：同源 suspects 参与阻断；
    # 跨源 dual_suspects 只记录落盘，除非量大且面广（整体漂移）才独立不出包
    suspects = check1_degraded(auth_rows)
    dual_suspects, compared = [], 0
    dual_blocked = False
    if mode == "dual":
        dual_suspects, compared = dual_source_compare(all_rows)
        dual_blocked = (compared > 0 and len(dual_suspects) > DUAL_DRIFT_ABS
                        and len(dual_suspects) / compared > DUAL_DRIFT_RATIO)
        print(f"▸ 双源比对（tx vs tushare）：可比对 {compared} 对，差异 suspect "
              f"{len(dual_suspects)} 项（只记录不改数、不参与同源阻断；"
              f"绝对数>{DUAL_DRIFT_ABS} 且占比>{DUAL_DRIFT_RATIO:.0%} 才判整体漂移）")
    blocked = len(suspects) > 50 or len(suspects) > 0.01 * len(auth_rows)
    dual_meta = ({"compared": compared, "suspects": len(dual_suspects),
                  "close_limit": DUAL_CLOSE_LIMIT, "amount_limit": DUAL_AMOUNT_LIMIT,
                  "drift_abs_limit": DUAL_DRIFT_ABS, "drift_ratio_limit": DUAL_DRIFT_RATIO,
                  "drift_blocked": dual_blocked,
                  "auto_upgraded": not os.environ.get("SOURCE_CROSSCHECK")}
                 if mode == "dual" else None)
    check1_meta = {"check1": "dual" if mode == "dual" else "degraded", "mode": mode,
                    "rows": len(auth_rows), "staged_rows": len(all_rows),
                    "dual_source": dual_meta,
                    "suspects": len(suspects), "blocked": blocked}
    print(f"▸ 第1关 check1（{mode}）：同源 suspect {len(suspects)} 项（>50 或 >1% 阻断）"
          f"（跨源 {len(dual_suspects)} 项只记录）")

    # C4 阻断（设计 §6）：同源 suspect > 50 或 > 1% → 不发包；跨源整体漂移
    # （量大且面广）→ 独立不出包告警。两者都清包目录、明细落 suspect.jsonl
    if blocked or dual_blocked:
        reason = ("blocked_check1" if blocked else "blocked_dual_drift")
        pkg_dir = os.path.join(root, "outbox", "pkg", date)
        os.makedirs(pkg_dir, exist_ok=True)
        with open(os.path.join(pkg_dir, "suspect.jsonl"), "w", encoding="utf-8") as f:
            for s in suspects + dual_suspects:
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
            json.dump({"status": reason, "date": date,
                        "suspects": len(suspects),
                        "dual_suspects": len(dual_suspects)}, f,
                      ensure_ascii=False, indent=2)
        if blocked:
            print(f"FAIL 第1关阻断：同源 suspect {len(suspects)} 项 > 50 或 > 当日 1%"
                  f"（权威行 {len(auth_rows)} 行）→ 不发包，包目录已清理（设计 §6 C4）")
        else:
            print(f"FAIL 双源整体漂移：跨源 suspect {len(dual_suspects)} 项 "
                  f"（可比对 {compared} 对，绝对数>{DUAL_DRIFT_ABS} 且占比>"
                  f"{DUAL_DRIFT_RATIO:.0%}）→ 源疑似整体漂移，不出包告警（独立判据，"
                  f"与单条精度差分开）")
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
    # 包内容 = 权威行（tx 优先 + tushare 补缺；与 C3 load 落库结果一致，
    # 双源比对证据留在 suspect.jsonl 与 c4_check1.json，不随包传输）
    payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in auth_rows)
               + "\n").encode("utf-8")
    out_kline = os.path.join(pkg_dir, "kline.ndjson.zst")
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

    # kline 统计（P0-3 整数分求和；按权威行）
    sum_amt = sum(int(r["amount_cents"]) for r in auth_rows)
    sum_vol = sum(int(r["volume"]) for r in auth_rows)
    dates = [r["date"] for r in auth_rows]
    srcs = sorted({r.get("src") for r in auth_rows})

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "date": date,
        "created_at": now_rfc3339(),
        "tz": "Asia/Shanghai",
        "generator": {"role": "cloud", "owner": "豆包工作", "owner_app_id": owner_app_id},
        "kline": {"present": True, "rows": len(auth_rows),
                  "srcs": srcs,
                  "filled_by_supplementary": filled_sup,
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
        for s in suspects + dual_suspects:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")

    # run/<date>/ 状态（与 c1/c3 同模式）
    run_dir = os.path.join(root, "run", date)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "c4_check1.json"), "w", encoding="utf-8") as f:
        json.dump(check1_meta, f, ensure_ascii=False, indent=2)
    with open(os.path.join(run_dir, "c4_pack.json"), "w", encoding="utf-8") as f:
        json.dump({"status": "ok", "date": date, "files": sorted(files),
                   "rows": len(auth_rows), "staged_rows": len(kline_rows),
                   "filled_by_supplementary": filled_sup,
                   "suspects": len(suspects), "dual_suspects": len(dual_suspects)},
                  f, ensure_ascii=False, indent=2)

    print(f"OK date={date} rows={len(auth_rows)} files={sorted(files)} "
          f"sign={manifest['sign'][:12]}… out=outbox/pkg/{date}")
    print(f"  check1={check1_meta['check1']} 同源 suspects={len(suspects)}"
          f" 跨源 dual_suspects={len(dual_suspects)}（明细 suspect.jsonl 已落盘）")
    if filled_sup:
        print(f"  filled_by_supplementary={len(filled_sup)}（次源补缺逐 code 清单已落 "
              f"c4_pack.json 与 manifest；主源恢复后需人工确认是否换回）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
