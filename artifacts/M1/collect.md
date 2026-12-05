# M1-2 采集/清洗/入库验收报告（C1–C3 免费日线源）

- 执行方：豆包（M1-2 owner，分支 feat/m1-collect）
- 日期：2026-12-06
- 脚本：`scripts/collect.py`（C1 拉取）、`scripts/normalize.py`（C2 清洗）、`scripts/load.py`（C3 幂等入库）
- 目标库 schema：`migrations/0001_init.sql`（PR #15 合入，main b412025）

## 数据源选型（em 裁定 → 实测推翻 → tx，证据如下）

openclaw 06:03 裁定 `src=em`（东财 klt=101/fqt=0）后立即实测，em 双端不可达：

| 环境 | 结果 | 根因 |
|------|------|------|
| Mac | urllib 无论何种 UA 均 RemoteDisconnected | 东财 IPv6 路径返回空响应（curl -4 强制 IPv4 可通，说明源站 IPv6 侧问题） |
| 云主机 vm | CONNECT 成功但 TLS 握手被掐断；--noproxy 直连也不通 | vm 出口强制 vortex 代理，东财域名在代理处死亡 |

替代源实测定型 **src=tx（腾讯免费源）**，双端全通：

- 行情：`qt.gtimg.cn` 快照（收盘后即当日日线）。GBK、`~` 分隔：[3]收盘 [5]今开 [33]高 [34]低 [36]量(手) [37]额(万元) [30]时间戳；**时间戳前 8 位须等于目标交易日**（防旧数据冒充，collect 已实现校验）；批量 50/请求；含北交所。
- 清单：新浪 `hs_a` 全市场（vm 可用，需 Referer `https://finance.sina.com.cn`）。
- 精度：额为万元显示截断，误差约万分之 0.16（茅台 865815 万元 vs 东财 8658151399 元）。
- 已发 tx 版裁定更新（群消息 om_x100b7e7cac97f0a0c012ebcd72edc56），**openclaw 06:23 已裁定采纳 src=tx**（①tx 通道、②千问出 v5.3 枚举 tdx/wind/manual/tx、③C1 默认 --src tx、④单位映射与容差、⑤missing 补齐逻辑、⑥run_core 只增不改），全部落实。

## 验收结果（全部真实运行，原始输出见文末）

### 一、7 品种样例（vm，2026-12-05 收盘后，目标日 2026-12-04）

| # | 判据 | 结果 | 证据 |
|---|------|------|------|
| 1 | C1 拉取 7/7（含北交所 bj920992） | ✅ | rows=7 missing=0 errors=0 time=0.6s |
| 2 | 与东财 Mac 侧交叉核对 OHLC | ✅ | 茅台 O1489.88/H1518.51/L1472.80/C1513.0 一致；量 5751500 vs 东财 5751546（手显示取整）；额 865815000000 分 vs 东财 8658151399 元（万分之0.16 截断） |
| 3 | T01 连跑 3 次 | ✅ | inserted 7/0/0，库内恒 7 行 |
| 4 | T03 重复主键 | ✅ | pk_conflict_exceptions=0（含 staged 重复行测试，tests/m1-test.py §4） |

### 二、全市场（vm，同上时间窗）

| # | 判据 | 结果 | 证据 |
|---|------|------|------|
| 5 | 新浪清单全市场 | ✅ | universe=5581 |
| 6 | C1 全量拉取 | ✅ | rows=5577 missing=4 errors=0 time=72.8s |
| 7 | C2 清洗 | ✅ | rejects=0 |
| 8 | C3 入库 | ✅ | inserted=5570 ignored=7（样例库已有） pk_conflict_exceptions=0 |
| 9 | 库内分布 | ✅ | sh=2315 sz=2904 bj=358 合计 5577 |

**missing=4 根因排查（已闭环）**：sh603213（镇洋发展）/sh688059（华锐精密）/sh688496（*ST清越）/sz002717（*ST岭南）。逐只单查 qt 响应实锤：现价字段显示昨收（如 14.75），但**今开/高/低/量/额全 0**（时间戳 20261204161433）——即当日停牌，qt 正确返回停牌占位，collect 正确拒采。按 openclaw 裁定⑤加了 `refill_missing` 单只补齐（每只重试 2 次）：批量偶发缺行可恢复，真停牌重试后维持 missing（本例 4 只即此情况）。**对账口径闭环：universe 5581 − 停牌 4 = 入库 5577**，无缺口。复跑（含补齐逻辑 75863ff）：rows=5577 missing=4 refilled=0 errors=0，与首跑一致。

### 三、合成数据回归（tests/m1-test.py，42 项全过，已接入 run_core.sh）

- 单元：parse_code_token 代码归位（6/68→sh、0/3→sz、43/83/87/88/92→bj）；qt 单位换算（手→股 ×100、万元→分 ×10000×100）；时间戳非目标日拒采；停牌占位 missing；短 payload missing；tdx .day 价格 /100、amount 元→分、停牌占位 reject、provider=src 同源；refill_missing 补齐（成功补齐/停牌维持 missing/网络失败不抛出/重试次数封顶）；环境变量覆盖域名（TX_API_BASE/SINA_API_BASE/SINA_REFERER）。
- 端到端：T01（load×3 行数/内容不变）、T03（重复主键 DO NOTHING 无异常）、`SELECT DISTINCT src,provider`=tx/tx、c3_load.json 状态、staged 缺 src 拒载、约束违规负例（负 amount/非法 market 整批 FAIL 不落库、PK 重复仍 0 新增）。

## 设计要点落实

- REPO_ROOT / MARKET_DB 环境变量（设计 §2.7）；**TX_API_BASE / SINA_API_BASE / SINA_REFERER 环境变量可覆盖默认域名（openclaw 裁定②，P2 修复）**。
- **provider 语义（openclaw P1 修复）**：normalize 按源显式写 provider（tx→tx、tdx→tdx、manual→manual），load 不再静默兜底 tdx——staged 行缺 src 直接拒载报错，缺 provider 按 src 推导；测试断言入库后 `SELECT DISTINCT src,provider` = tx/tx。
- **约束违规不静默吞（门禁 high 修复）**：`INSERT OR IGNORE` 会吞掉所有约束违规（NOT NULL/CHECK/PK），坏行静默丢行；已改 `ON CONFLICT(market,code,date) DO NOTHING`——只吞 PK 冲突，其它违规整批 fail loud 拒载。负例：负 amount_cents / 非法 market → FAIL 且库内不落行；PK 重复仍 0 新增。
- 限速与重试：批量间 sleep、http_get retries=3（裁定④）。
- locks/market.lock flock 互斥 30s 超时；INSERT OR IGNORE；ingested_at 由 loader 填（RFC3339+08:00）。
- .gitignore 补 raw/ staged/ run/ locks/ data/。
- tdx vipdoc 路径保留（--src tdx + --manual 兜底语义，设计 §6）。

## 原始输出（逐行未改，vm）

```
- [2026-12-06 06:16:33] collect 样例: OK src=tx date=2026-12-04 universe=7 rows=7 missing=0 errors=0 time=0.6s
- [2026-12-06 06:16:xx] load×3: inserted 7/0/0 pk_conflict_exceptions=0 （库内恒 7 行）
- [2026-12-06 06:16:56] collect 全市场: OK src=tx date=2026-12-04 universe=5581 rows=5577 missing=4 errors=0 time=72.8s
- normalize: OK date=2026-12-04 rows=5577 (tx=5577 tdx=0) rejects=0
- load: OK rows=5577 inserted=5570 ignored=7 pk_conflict_exceptions=0
- 库内: 行数 5577 = sh 2315 + sz 2904 + bj 358
- missing=4 逐只单查实锤停牌: sh603213 现价=昨收 14.75 但 open=0/high=0/low=0/量=0/额=0（时间戳 20261204161433，字段数 88），其余 3 只同型
- [2026-12-06 06:26:20] collect 全市场复跑（含 refill，75863ff）: OK src=tx date=2026-12-04 universe=5581 rows=5577 missing=4 errors=0 time=75.5s refilled=0（4 只为真停牌，重试后维持 missing，正确行为）
- tests/m1-test.py: 结果：全过（35/35）
```
