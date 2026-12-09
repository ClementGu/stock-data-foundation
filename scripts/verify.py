#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify.py — 第 2/3 关校验（设计 §4 C6，openclaw M1-4 派单）。

本地 apply 前对整包校验，三关串行（第 1 关在云端出包前已做，见 pack.py），
任一不过 → 整包拒收、保留旧数据、写 verify_fail/<date>/verify.json + 告警，
绝不部分应用（骨架 §5.3）。

第 2 关 check2_package_integrity（包完整性）：
  0. 前置：manifest 必填字段 sign/schema_version/created_at/files/kline/factor，
     缺任一 → 直接拒收；
     sign = sha256(去掉 sign 字段的 manifest 规范化串) 与 sign 相等（防篡改，
     与 pack.py 同算法复用）；schema_version 须为整数；
     schema_hash 仅当包 schema_version == 本地代码版本时作同版本完整性自检，
     不跨版本比（P0-2）。
  a. files{} 每个 sha256 与实际文件逐字节相等；checksums.txt 与 manifest 一致；
  b. zstd 解压 kline.ndjson.zst 行数 == manifest.kline.rows；
  c. SUM(amount_cents)/SUM(volume) 与 manifest **整数精确相等**（差=0，P0-3）。

第 3 关 check3_business_rules（业务规则，逐行）：
  R-3a OHLC: low <= min(open,close) <= max(open,close) <= high
  R-3b 涨跌幅板别限：main±10% gem/star±20% bse±30%[推断] ST±5%——板别按
     meta_symbol.board+is_st，禁靠 code 前缀猜（M4）；prev_close 取本地
     v_daily_kline 上一交易日收盘；prev_close 缺失 → 该品种降级只查 OHLC 并记
     rule=degraded（不误杀）；meta_symbol 无该品种 → 记 meta_missing 降级不静默。
  R-3c date <= 今日(Asia/Shanghai) 且 date 在 trade_calendar 为交易日；
     calendar 无该日 → 记 calendar_missing 降级（不静默放行）。
  R-3d 包内无重复 (market,code,date)。
  R-3e 因子版本连续：新 last_exdate >= 旧（factor_version）；M1 包 factor
     present=false → 记 skip。

环境契约（设计 §2.7）：REPO_ROOT（缺省脚本定位仓库根）；MARKET_DB（缺省
<repo>/data/market.db，meta_symbol/trade_calendar/prev_close 来源）；
PKG_DIR（包目录，缺省 <repo>/inbox/<date>，本地收包位置）。
退出码：0 通过；1 拒收/失败；2 环境/配置不足。
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys

try:
    from compression import zstd
except ImportError:
    print("环境不足：需 Python ≥3.14（stdlib compression.zstd），请用 python3.14 调用本脚本")
    sys.exit(2)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migrate import schema_hash as db_schema_hash  # noqa: E402
from pack import SCHEMA_VERSION, canonical_no_sign, sha256_file  # noqa: E402

_CST = datetime.timezone(datetime.timedelta(hours=8))

REQUIRED_FIELDS = ("sign", "schema_version", "created_at", "files", "kline", "factor")

# R-3b 板别×ST 四档交叉（workbuddy 评审口径，openclaw M4 派单裁定）：
#   main 非 ST ±10% / main ST ±5% / gem·star（含 ST）±20% / bse（含 ST）±30%。
# ST 只在主板收窄；创业板/科创板/北交所 ST 同板别限幅，不再被 5% 误杀。
# bse 设计未给值，[推断] 30%。板别/ST 只认 meta_symbol，禁止 code 前缀猜。
BOARD_LIMIT = {"main": 0.10, "gem": 0.20, "star": 0.20, "bse": 0.30}  # bse [推断]
MAIN_ST_LIMIT = 0.05

# R-3b 边界容差：交易所涨跌停价按 0.01 取整（ROUND_HALF_UP），直接用未取整乘积
# 会误杀合法取整价（prev=1.35/±10% → raw 1.485，真实涨停 1.49，差 0.005）。
# 半厘恰好覆盖最大取整误差，且不会跨到下一个非法 tick（±0.01），只救合法价、不放行越界。
LIMIT_EPS = 0.005


def repo_root():
    env = os.environ.get("REPO_ROOT")
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_pkg_rows(pkg_dir, name):
    """解压包内 *.ndjson.zst → rows（ndjson）。"""
    path = os.path.join(pkg_dir, name)
    with open(path, "rb") as f:
        payload = zstd.decompress(f.read())
    rows = []
    for line in payload.decode("utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def check2_package_integrity(pkg_dir, manifest, db_path):
    """第 2 关。返回 (passed, failures, kline_rows, notes, unreviewable)。

    unreviewable=True 表「未审成/包缺/manifest 坏」（§9.1 → exit 2）：缺必填字段、
    schema_version 非法/版本过高、缺分片文件、缺 checksums.txt 等结构性缺件；
    数据校验不过（sign 失配、sha 不符、求和不符、业务规则）→ exit 1。"""
    failures = []
    unreviewable = []
    notes = {}

    # 0. 必填字段（缺任一 → 直接拒收）
    for field in REQUIRED_FIELDS:
        if field not in manifest:
            failures.append(f"R-2.0 缺必填字段 {field} → 直接拒收")
    if failures:
        unreviewable.append("缺必填字段")
        return False, failures, None, notes, bool(unreviewable)

    # sign 防篡改（与 pack.py 同算法）
    recalc = hashlib.sha256(
        canonical_no_sign(manifest).encode("utf-8")).hexdigest()
    if recalc != manifest.get("sign"):
        failures.append("R-2.0 sign 校验失败（篡改/损坏）→ 拒收")
        return False, failures, None, notes, bool(unreviewable)

    sv = manifest.get("schema_version")
    if not isinstance(sv, int) or isinstance(sv, bool):
        failures.append(f"R-2.0 schema_version 须为整数，实为 {type(sv).__name__}")
        unreviewable.append("schema_version 非法")
        return False, failures, None, notes, bool(unreviewable)

    # 版本协商（设计 §9 T14 / M7 T18）：包版本高于本地支持 → 未审成拒收 exit 2
    if sv > SCHEMA_VERSION:
        failures.append(f"R-2.0 版本不匹配：包 schema_version={sv} > 本地支持 "
                        f"{SCHEMA_VERSION} → 未审成拒收")
        unreviewable.append("版本不匹配")
        return False, failures, None, notes, bool(unreviewable)

    # schema_hash 仅同版本自检（P0-2 不跨版本比）
    if sv == SCHEMA_VERSION:
        import sqlite3
        conn = sqlite3.connect(db_path)
        try:
            local_hash = db_schema_hash(conn)
        finally:
            conn.close()
        if manifest.get("schema_hash") != local_hash:
            failures.append("R-2.0 schema_hash 同版本不一致（库与包 schema 漂移）→ 拒收")
        notes["schema_hash_check"] = "same_version"
    else:
        notes["schema_hash_check"] = "skipped_cross_version(P0-2)"

    # a. files sha 逐字节 + checksums.txt 一致
    files = manifest.get("files") or {}
    if "kline.ndjson.zst" not in files:
        failures.append("R-2.a files 缺 kline.ndjson.zst → 拒收")
        unreviewable.append("files 缺 kline.ndjson.zst")
    for name, sha in files.items():
        p = os.path.join(pkg_dir, name)
        if not os.path.isfile(p):
            failures.append(f"R-2.a 缺文件 {name} → 拒收")
            unreviewable.append(f"缺文件 {name}")
        elif sha256_file(p) != sha:
            failures.append(f"R-2.a {name} sha256 不符 → 拒收")
    cs_path = os.path.join(pkg_dir, "checksums.txt")
    if os.path.isfile(cs_path):
        cs = {}
        for line in open(cs_path, encoding="utf-8"):
            line = line.strip()
            if line:
                sha, name = line.split()
                cs[name] = sha
        for name, sha in files.items():
            if cs.get(name) != sha:
                failures.append(f"R-2.a checksums.txt 与 manifest.files 不一致: {name}")
    else:
        failures.append("R-2.a 缺 checksums.txt → 拒收")
        unreviewable.append("缺 checksums.txt")

    # b/c. 行数 + 整数精确求和（P0-3）；解压失败按拒收处理，不抛 traceback
    if "kline.ndjson.zst" in files and os.path.isfile(
            os.path.join(pkg_dir, "kline.ndjson.zst")):
        try:
            kline_rows = load_pkg_rows(pkg_dir, "kline.ndjson.zst")
        except Exception as e:
            failures.append(f"R-2.b kline.ndjson.zst 解压失败（损坏/篡改）: {e}")
            kline_rows = None
        if kline_rows is not None:
            k = manifest.get("kline") or {}
            if len(kline_rows) != k.get("rows"):
                failures.append(f"R-2.b 解压行数 {len(kline_rows)} != manifest.kline.rows "
                                f"{k.get('rows')} → 拒收")
            sum_amt = sum(int(r["amount_cents"]) for r in kline_rows)
            sum_vol = sum(int(r["volume"]) for r in kline_rows)
            if sum_amt != k.get("sum_amount_cents"):
                failures.append(f"R-2.c SUM(amount_cents) {sum_amt} != manifest "
                                f"{k.get('sum_amount_cents')}（整数差=0 判据）→ 拒收")
            if sum_vol != k.get("sum_volume"):
                failures.append(f"R-2.c SUM(volume) {sum_vol} != manifest "
                                f"{k.get('sum_volume')}（整数差=0 判据）→ 拒收")
            dates = [r["date"] for r in kline_rows]
            if dates and (min(dates) != k.get("min_date")
                          or max(dates) != k.get("max_date")):
                failures.append("R-2.b min/max_date 与实际不符 → 拒收")
    else:
        kline_rows = None

    # restatement 行数一致性（present 时）
    rstat = manifest.get("restatement") or {}
    if rstat.get("present") and os.path.isfile(
            os.path.join(pkg_dir, "restatement.ndjson.zst")):
        r_rows = load_pkg_rows(pkg_dir, "restatement.ndjson.zst")
        if len(r_rows) != rstat.get("rows"):
            failures.append(f"R-2.b restatement 行数 {len(r_rows)} != manifest "
                            f"{rstat.get('rows')} → 拒收")

    return not failures, failures, kline_rows, notes, bool(unreviewable)


def check3_business_rules(pkg_dir, manifest, kline_rows, db_path):
    """第 3 关。返回 (passed, failures, degraded)。"""
    import sqlite3
    failures = []
    degraded = []
    date = manifest.get("date")

    # R-3c：date <= 今日(Asia/Shanghai)；trade_calendar 交易日
    today = datetime.datetime.now(_CST).date().isoformat()
    if date > today:
        failures.append(f"R-3c 包 date {date} > 今日 {today} → 拒收")
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT is_trading_day FROM trade_calendar WHERE date = ?", (date,)).fetchone()
        if row is None:
            degraded.append({"rule": "R-3c", "reason": "calendar_missing",
                             "detail": f"trade_calendar 无 {date} 记录"})
        elif row[0] != 1:
            failures.append(f"R-3c {date} 非交易日（is_trading_day=0）→ 拒收")

        # R-3b 依赖：品种元信息 + prev_close（本地上一交易日收盘，v_daily_kline）
        meta_cache = {}
        prev_cache = {}
        seen = set()

        for ln, r in enumerate(kline_rows, 1):
            tag = (r.get("market"), r.get("code"))
            o, h, lo, c = r["open"], r["high"], r["low"], r["close"]

            # R-3a OHLC
            if not (lo <= min(o, c) and max(o, c) <= h):
                failures.append(f"R-3a 行{ln} {tag[0]}{tag[1]} OHLC 关系破坏 "
                                f"(o={o},h={h},l={lo},c={c}) → 拒收")
                continue

            # R-3d 包内重复
            if tag + (r.get("date"),) in seen:
                failures.append(f"R-3d 行{ln} 重复 (market,code,date)={tag} → 拒收")
            seen.add(tag + (r.get("date"),))

            # R-3b 板别涨跌幅
            if tag not in meta_cache:
                meta_cache[tag] = conn.execute(
                    "SELECT board, is_st FROM meta_symbol WHERE market = ? AND code = ?",
                    tag).fetchone()
            meta = meta_cache[tag]
            if meta is None:
                degraded.append({"rule": "R-3b", "id": list(tag),
                                 "reason": "meta_missing",
                                 "detail": "meta_symbol 无该品种，板别/ST 无法判定，"
                                           "该品种降级为只校验 OHLC"})
                continue
            board, is_st = meta
            if tag not in prev_cache:
                prev_cache[tag] = conn.execute(
                    "SELECT close FROM v_daily_kline WHERE market = ? AND code = ? "
                    "AND date < ? ORDER BY date DESC LIMIT 1",
                    (tag[0], tag[1], date)).fetchone()
            prev = prev_cache[tag]
            if prev is None:
                degraded.append({"rule": "R-3b", "id": list(tag),
                                 "reason": "prev_close_missing",
                                 "detail": "本地无上一交易日收盘（新股/断层），"
                                           "该品种降级为只校验 OHLC（不误杀）"})
                continue
            prev_close = prev[0]
            # 四档交叉：先取板别限幅，仅 main ST 收窄到 5%
            limit = BOARD_LIMIT.get(board, 0.10)
            if is_st and board == "main":
                limit = MAIN_ST_LIMIT
            # 边界按 0.01 取整留半厘容差（见 LIMIT_EPS 注释），只救合法取整价
            lo = prev_close * (1 - limit) - LIMIT_EPS
            hi = prev_close * (1 + limit) + LIMIT_EPS
            if not (lo <= c <= hi):
                failures.append(
                    f"R-3b 行{ln} {tag[0]}{tag[1]} board={board} is_st={is_st} "
                    f"close={c} 越界 [{lo:.4f}, {hi:.4f}]"
                    f"（prev_close={prev_close}，限±{limit:.0%}，含 {LIMIT_EPS} 取整容差）→ 拒收")

        # R-3e 因子版本连续性（M1 包 factor present=false → skip）
        factor = manifest.get("factor") or {}
        if not factor.get("present"):
            degraded.append({"rule": "R-3e", "reason": "skip",
                             "detail": "包无 factor，R-3e 跳过（M1 正常态）"})
        else:
            for code, new_ver in (factor.get("versions") or {}).items():
                rows = conn.execute(
                    "SELECT market, code, last_exdate FROM factor_version WHERE code = ?",
                    (code,)).fetchall()
                for mk, cd, old_ver in rows:
                    if str(new_ver) < str(old_ver):
                        failures.append(f"R-3e {mk}{cd} 因子版本回退 {old_ver} → "
                                        f"{new_ver}（须非递减）→ 拒收")
    finally:
        conn.close()
    return not failures, failures, degraded


def verify_package(root, db_path, date, pkg_dir):
    """三关串行（第 2 → 第 3 关）。返回 (passed, manifest, kline_rows, result)。"""
    manifest_path = os.path.join(pkg_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        print(f"FAIL 包缺 manifest.json: {pkg_dir}")
        return False, None, None, {"date": date, "pkg": pkg_dir,
                                  "pass": False, "status": "fail",
                                  "check2": {"pass": False,
                                             "failures": ["包缺 manifest.json"],
                                             "unreviewable": True},
                                  "check3": {"pass": None, "failures": [],
                                             "skipped": "check2_fail"}}
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)

    print(f"▸ 第2关 check2 包完整性：{pkg_dir}")
    ok2, failures2, kline_rows, notes2, unreviewable = check2_package_integrity(
        pkg_dir, manifest, db_path)
    for msg in failures2:
        print("  " + msg)
    result = {"date": date, "pkg": pkg_dir,
              "manifest_sha": manifest.get("sign"),
              "check2": {"pass": ok2, "failures": failures2, "notes": notes2,
                         "unreviewable": unreviewable}}
    if not ok2:
        print("FAIL 第2关不过 → 整包拒收（不跑第 3 关，三关串行）")
        result["check3"] = {"pass": None, "failures": [], "skipped": "check2_fail"}
        result["pass"] = False
        return False, manifest, kline_rows, result

    print("▸ 第3关 check3 业务规则（R-3a/R-3b/R-3c/R-3d/R-3e）")
    ok3, failures3, degraded = check3_business_rules(
        pkg_dir, manifest, kline_rows, db_path)
    for msg in failures3:
        print("  " + msg)
    for d in degraded:
        print(f"  [degraded] {d['rule']} {d['reason']}: {d['detail']}")
    result["check3"] = {"pass": ok3, "failures": failures3, "degraded": degraded}
    result["pass"] = ok3
    return ok3, manifest, kline_rows, result


def write_verify_json(root, date, result, passed):
    if passed:
        out_dir = os.path.join(root, "run", date)
        status = "pass"
    else:
        out_dir = os.path.join(root, "verify_fail", date)
        status = "fail"
    os.makedirs(out_dir, exist_ok=True)
    result = dict(result, status=status)
    path = os.path.join(out_dir, "verify.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    return path


def main():
    p = argparse.ArgumentParser(description="第2/3关校验（apply 前本地整包校验）")
    p.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    args = p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        print("FAIL --date 须为 YYYY-MM-DD")
        return 1
    root = repo_root()
    date = args.date

    db_path = os.environ.get("MARKET_DB", os.path.join(root, "data", "market.db"))
    if not os.path.isfile(db_path):
        print(f"环境不足：目标库不存在（meta/prev_close/日历来源）: {db_path}")
        return 2
    pkg_dir = os.environ.get("PKG_DIR", os.path.join(root, "inbox", date))
    if not os.path.isdir(pkg_dir):
        # §9.1 契约：包缺=未审成 → exit 2（openclaw 12-10 裁定对齐）
        print(f"FAIL 包目录不存在: {pkg_dir}（未审成，§9.1 exit 2；"
              f"本地收包位置，可用 PKG_DIR 指定）")
        return 2

    outcome = verify_package(root, db_path, date, pkg_dir)
    passed = outcome[0]
    result = outcome[3]
    path = write_verify_json(root, date, result, passed)
    if passed:
        print(f"OK verify pass date={date} manifest_sha={result['manifest_sha'][:12]}… "
              f"detail={path}")
        return 0
    unreviewable = bool((result.get("check2") or {}).get("unreviewable"))
    print(f"FAIL verify 拒收 date={date} 明细={path}（整包拒收，绝不部分应用）")
    return 2 if unreviewable else 1


if __name__ == "__main__":
    sys.exit(main())
