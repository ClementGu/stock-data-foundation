# 使用说明（v1.0.0）

本文是 **日常操作手册**：装什么、怎么跑、每个脚本干什么、出错怎么判。设计原理见 `docs/design-v5.md`，任务拆解见 `docs/wbs.md`。

## 1. 这是什么

`stock-data-foundation` 做一件事：把云端权威行情库的**当日增量行**同步到本地只读副本，个人数据（自选/交易/回测/笔记）放在独立 `personal.db`，只单向备份出去。**不含任何交易指令**。

两个库、两个方向：

- `market.db`：行情（云端权威，本地只读）。
- `personal.db`：个人数据（本地权威，单向备份到载体，绝不反向写回）。

## 2. 环境要求

- **Python ≥ 3.14**：核心脚本用标准库 `compression.zstd` 处理分片，低于 3.14 会打印「环境不足」并 exit 2（CI 与本地都用 3.14；脚本用 `PYTHON_BIN` 指定解释器）。
- SQLite 3.35+（需要 `VACUUM INTO` 与 `WITHOUT ROWID`）。
- 不需要第三方依赖；`selfcheck` 的契约校验用 PyYAML，缺了会显式报错而不是静默跳过。

## 3. 环境变量（不写死路径）

| 变量 | 用途 | 缺省/说明 |
|---|---|---|
| `REPO_ROOT` | 仓库根 | 不设则用脚本所在目录回溯 |
| `MARKET_DB` | 行情库路径 | 必填或由 `REPO_ROOT` 推导 |
| `PERSONAL_DB` | 个人库路径 | 同上 |
| `BACKUP_DIR` | 备份目录 | 备份/演练用 |
| `DRILL_DIR` | 演练报告目录 | `drill.py` 用，产物 `run/<date>/drill.json` |
| `DRILL_OPERATOR_APPID` | 演练操作人标识 | 写进报告，便于审计 |
| `PKG_DIR` | 待校验/待应用的包目录 | 不设则用默认收包位置 |
| `LOCK_TIMEOUT_S` | 抢锁等待秒数 | 缺省 30；测试里会调小 |
| `PYTHON_BIN` | 指定解释器 | 测试脚本用 |
| `TUSHARE_TOKEN` | 第二数据源令牌 | 只从环境读；缺失一律 exit 2，不静默降级 |

**环境不足一律 exit 2 并打印「环境不足：…」，不会静默跳过或填默认值。**

## 4. 第一次使用

```bash
cd <repo>
python3 scripts/migrate.py --db "$MARKET_DB"                  # 建行情库（0001/0002/0004/0005）
python3 scripts/migrate.py --db "$PERSONAL_DB" --scope personal # 建个人库（0003）
python3 scripts/selfcheck.py                                  # 期望 OK selfcheck
bash tests/run_core.sh                                        # 期望 ALL PASS
```

两个库是**独立文件**，脚本从不 ATTACH 混写；行情侧连接一律 `PRAGMA query_only=ON`。

首次使用还需填元信息表（`trade_calendar` / `meta_symbol`，否则 R-3b/R-3c 走 degraded）：

```bash
export TUSHARE_TOKEN=<令牌>        # 只从环境读，缺失 exit 2
python3 scripts/seed_meta.py        # 默认近两年日历 + 上市品种；幂等可重放
```

注意：`trade_calendar` 实际为 **SSE 单源**（PK=date 单列 + TuShare 免费档 trade_cal 1次/小时），SZSE 仅做交叉校验、绝不落库；本地已完整覆盖目标区间时自动跳过请求省配额（`--force` 强制重拉），将来升积分再恢复双源。

## 5. 日常同步（一条链）

顺序固定，任一步非 0 就停链告警，**不静默续跑**：

所有步骤都要 `--date`（交易日，`YYYY-MM-DD`），日期决定这次同步哪一天的数据；收发包落在相对目录（`inbox/<date>`、`outbox/pkg/<date>`、`staged/<date>`），不需要额外环境变量。

```bash
D=2026-12-10
python3 scripts/collect.py   --date $D   # 采集原始数据
python3 scripts/normalize.py --date $D   # 规范化（补充源版本化）
python3 scripts/load.py      --date $D   # 入库（幂等：DO NOTHING）
python3 scripts/pack.py      --date $D   # 打包 + 第一关（manifest/checksums/sign）
python3 scripts/verify.py    --date $D   # 第二、三关（完整性 + 业务规则）
python3 scripts/apply.py     --date $D   # 应用（单事务；同包重跑 → 幂等跳过）
python3 scripts/reconcile.py --date $D --mode daily   # 日对账，差额应为 0
```

或一步串起来：

```bash
python3 scripts/run_day.py --date $D
```

## 6. 退出码契约（凭这个判问题）

| 脚本 | 0 | 1 | 2 |
|---|---|---|---|
| `verify.py` | 三关全过 | 数据问题（越界/签名不符/校验不过） | 环境或未审成（包/分片缺、版本不匹配、库缺） |
| `apply.py` | 应用成功或幂等跳过 | 数据问题（行被拒） | 环境（锁超时/磁盘/回滚） |
| `reconcile.py` | 差额 0 | 数据不一致（出工单） | 环境（读不到一端库） |

细则见 `docs/exit-codes.md`。

## 7. 个人库、备份与恢复演练

```bash
python3 scripts/backup.py --snap market,personal   # 双库快照（VACUUM INTO 优先，降级 .backup）
python3 scripts/backup_personal.py                  # 个人库专用，失败重试 3 次
python3 scripts/drill.py                            # 恢复演练：只读源库，比对完整性与行数/聚合
```

- **单向**：只允许「本地 → 备份载体」。`--reverse` 一律 exit 2，绝不反向写回。
- 备份保留最近 7 份 `market-*.db`；`personal-*.db` 不被清理策略触碰。
- 抢不到写锁（30s）→ 跳过本次 + WARN + exit 0，不阻塞同步。
- `drill.py` 默认 `--compare live`（当天备份后演练，行数/聚合差必须 0）；历史快照用 `--compare none`（只判 integrity）。`--restore-to` 指向业务库本身会 exit 2。

## 8. 涨跌幅校验口径（R-3b）

只看 `meta_symbol.board` + `is_st`，**不靠代码前缀猜**：

- 主板 ±10%；主板 ST ±5%
- 创业板 / 科创板（含 ST）±20%
- 北交所（含 ST）±30%
- `prev_close` 取本地上一交易日收盘；取不到（新股/断层）→ 该品种降级为「只校验 OHLC」，记 `rule=degraded`，不误杀

## 9. 常见问题

| 现象 | 判断 |
|---|---|
| `环境不足：目标库不存在` exit 2 | `MARKET_DB`/`PERSONAL_DB` 指错或库没建，先 migrate |
| `FAIL 包目录不存在…（未审成，§9.1 exit 2）` | `PKG_DIR` 指错，或包没落地；属环境问题不是数据问题 |
| `sign 校验失败` | 包被改过（含同时改 manifest 里的 sha），拒收是对的 |
| `版本不匹配` exit 2 | 包 `schema_version` 高于本地支持，先升本地再应用 |
| `获取 market.lock 超时` exit 2 | 有别的进程占着写锁；本次零部分写入，可重试 |
| reconcile 差额非 0 | 数据不一致，按工单查；不要重灌整库 |

## 10. 提交与发版

- 提交前：`python3 scripts/selfcheck.py` + `bash tests/run_core.sh` 必须全过。
- PR 正文必须含三栏：**改了什么 / 怎么验 / 回滚**（CI 有门禁检查，判据取自 base 分支的可信副本）。
- 合并需 `ocr 质量门禁` 三绿 + 人工审查通过；合并在 bot 身份下执行并回读四项硬指标。
- 发版：`CHANGELOG.md` 的 Unreleased 改成版本号与日期，然后 `git tag -a vX.Y.Z -m ...` 并推送。

## 11. 版本

当前：**v1.0.0**（2026-12-10）。变更记录见 `CHANGELOG.md`。