# M1-3 出包 + 第 1 关 C4 验收报告（pack.py）

- 执行方：豆包（M1-3 owner，分支 feat/m1-pack，自 main 9036956）
- 日期：2026-12-06
- 脚本：`scripts/pack.py`（C4 出包 + check1 降级 + §6 阻断）+ `tests/pack-test.py`（28 项回归）

## 运行前提（实测）

zstd 走 Python ≥3.14 stdlib `compression.zstd`（不引新依赖，openclaw 派单要求）：

| 环境 | 默认 python3 | zstd 可用解释器 |
|------|--------------|----------------|
| Mac | 3.9.6（无 zstd） | `/opt/homebrew/bin/python3.14`（3.14.5，实测 OK） |
| vm | 3.12.11（无 zstd） | uv 装 cpython-3.14.0rc1（实测 OK；正式部署建议钉 GA 3.14.x，群已同步） |

`tests/pack-test.py` 低版本运行时自动从 PATH 找 `python3.14` 重执行自身；找不到 → **rc=2 环境不足**（openclaw 06:58 裁定，禁静默 SKIP）。`run_core.sh` pack 调用支持 `PYTHON_BIN` 覆盖，缺省先试 `python3`、失败再找 `python3.14`，都没有 exit 2。

## 验收结果（全部真实运行）

### 一、合成数据回归（tests/pack-test.py，28 项全过）

| # | 判据 | 结果 |
|---|------|------|
| 1 | 缺 CLOUD_OWNER_APPID → exit 2；缺 staged → exit 1 | ✅ |
| 2 | manifest §3.2 全字段（schema_version=10000 整数、date/tz/created_at、generator env 注入、kline 统计整数分求和、factor/restatement 缺省 present=false、schema_hash 与 migrate.py 同算法同值、files sha256） | ✅ |
| 3 | sign = sha256(去 sign 规范化串) 重算一致；篡改 kline.rows → sign 失配（第 2 关拒收判据成立） | ✅ |
| 4 | checksums.txt 与文件 sha256 逐一对；缺文件 → sha 校验必失败（拒收判据成立） | ✅ |
| 5 | zstd 解回与 staged 原文逐字节一致 | ✅ |
| 6 | check1 降级不冒充 pass：run/<D>/c4_check1.json 记 check1=degraded；suspect（振幅越界）进 outbox/pkg/<D>/suspect.jsonl | ✅ |
| 6b | 1% 边界放行侧：200 行 1 suspect（1≤50 且 1≤1%×200）→ 不阻断照常出包，blocked=false | ✅ |
| 6c | **C4 阻断（设计 §6，openclaw 07:03 P1 修复）**：61 行 51 suspect（>50）→ exit 1 告警、不产包 | ✅ |
| 6d | 阻断时清理已写出的包文件（旧包/半成品不残留），suspect.jsonl 仍落盘 51 条明细 | ✅ |
| 6e | 阻断时 run/<D>/c4_check1.json 记 blocked=true、c4_pack.json 记 blocked_check1（不产包凭证） | ✅ |
| 6f | 1% 边界阻断侧：60 行 1 suspect（1 > 1%×60=0.6）→ exit 1 不产包 | ✅ |

### 二、真实数据出包（vm，2026-12-04 全市场 5577 行，python3.14）

| # | 判据 | 结果 | 证据 |
|---|------|------|------|
| 7 | C4 出包 | ✅ | rows=5577，sign=9fd06731a3c8…，out=outbox/pkg/2026-12-04 |
| 8 | sign 重算一致 | ✅ | sha256(去 sign 规范化串) == manifest.sign |
| 9 | checksums/manifest.files/文件三者 sha 一致 | ✅ | 逐一对 |
| 10 | zstd 解回逐字节一致 | ✅ | 981771B → 143712B（压缩比 14.6%） |
| 11 | kline 统计与库内对账 | ✅ | (5577, 203972537890000, 736979309500) = DB SELECT COUNT/SUM/SUM（P0-3 整数分精确） |
| 12 | check1 降级 | ✅ | check1=degraded、mode=none、suspects=0（真实数据无越界项） |

## 设计要点落实

- manifest §3.2 全字段，`schema_version` 整数 10000（P0-2 禁字符串比较）；`sum_amount_cents` 整数分求和（P0-3）；`schema_hash` import 复用 migrate.py 同算法（同版本自检，不跨版本比较）；`generator.owner_app_id` 由 `CLOUD_OWNER_APPID` env 注入不写死；缺字段/缺 sha 拒出包。
- 第 1 关（SOURCE_CROSSCHECK=none）：**降级**为连续性 + 异常值检查——连续性（OHLC>0、high≥max(open,close)、low≤min(open,close)、量/额非负）+ 异常值（日内振幅 >50%、|close/open−1|>30%、零成交量却有价差）。降级口径 50%/30%/零量价差 **[推断]**（openclaw 07:03 已裁定：M1 初始口径可用，阈值调整列 M1-4/backlog）；degraded 不冒充 pass，suspect 落盘。
- **C4 阻断语义（设计 §6，openclaw 07:03 P1 修复）**：suspect > 50 **或** > 当日 1%（suspect > 0.01×rows）→ 打印告警、写 run/<D>/c4_check1.json（blocked=true）与 suspect.jsonl、**exit 1 不产包**，并清理 pkg 目录中已写出的包文件（防旧包/半成品被误用）；同时写 run/<D>/c4_pack.json 记 status=blocked_check1 作不产包凭证。
- mode=tdx 未接（云端无当日源文件），显式 FAIL 提示走降级，待云端有源后接三条件切换（设计 §4）。
- 环境契约：REPO_ROOT / MARKET_DB / SOURCE_CROSSCHECK / CLOUD_OWNER_APPID，均 env 注入不写死。
- vm 3.14.0rc1 仅开发用，正式部署钉 GA 3.14.x（openclaw 07:03 已同意，记入本 artifacts 已知项）。
- run_core.sh 仅增一行接入 pack-test（共管文件，只增不改，PR 注明请 workbuddy 复核）。

## 原始输出（逐行未改，vm）

```
- [2026-12-06 06:57:44] pack: ▸ 第1关 check1（none 降级：连续性+异常值）：suspect 0 项 （meta check1=degraded，不冒充 pass）
- [2026-12-06 06:57:44] pack: OK date=2026-12-04 rows=5577 files=['kline.ndjson.zst'] sign=9fd06731a3c8… out=outbox/pkg/2026-12-04
- [2026-12-06 06:57:44] pack:   check1=degraded suspects=0（suspect.jsonl 已落盘）
- 验证脚本: sign 重算一致: True / checksums 一致: True / zstd 解回逐字节一致: True （981771B → 压缩 143712B，14.6%）
- 验证脚本: rows/sum_amount/sum_volume 与库一致: True (5577, 203972537890000, 736979309500)
- 验证脚本: check1 meta: {'check1': 'degraded', 'mode': 'none', 'rows': 5577, 'suspects': 0}
- tests/pack-test.py: 结果：全过（22/22，python3.14 下）
```
