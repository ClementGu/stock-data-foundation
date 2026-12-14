# Changelog

本项目所有值得记录的变更都在此文件。遵循语义化版本（MAJOR.MINOR.PATCH）。

## [1.2.0] - 2026-12-14

品种生命周期协调层落地：registry / universe / canon 归一口径、审计表、alias 映射与禁删红线，收口 #49 P0 四条。

### Added

- 品种生命周期协调层：`0006_symbol_lifecycle.sql` 新建 `symbol_registry` / `symbol_alias` / `symbol_tag` / `source_coverage`，归一视图 `v_symbol_canon`（递归 CTE 折叠多跳 alias）、唯一 universe 出口 `v_universe_listed`；`scripts/build_registry.py` 幂等重建 registry（#50）。
- `0007_symbol_status_audit.sql`：`symbol_status_audit` 独立审计表，记录 registry 重建与状态变更（P0-1 #52）。
- `0008_symbol_alias_seed.sql`：权威 alias 种子 `sz.300114 → sz.302132`（`reason=code_change`、`source=manual`、`effective_from=2025-02-17`，`INSERT OR IGNORE` 幂等）（P0-4 #53）。
- 禁删红线：`scripts/lint_no_delete.py`（tokenize 词法版）+ `delete-basis.json` 禁删依据基线（#54）；对 `daily_kline` / `symbol_registry` 无依据 DELETE 拦截退出 1，依据读 origin/main 基线并严格校验（P0-3 #53）。

### Changed

- `backfill_tdx.is_stock` 前缀白名单改为运行时取数（不再硬编码），`seed_meta` 双源写入拆独立事务（#51）。

### Verified

- alias 归一实测：`sz.300114` 3421 根 → renamed；`sz.302132` 0 根（映射后按继承旧 bar 判 suspended，不进 universe）。
- 差集 A（有行情、无登记）≈347 只，只标 status/kind、不物理清行，经 universe 出口剔除。
- universe 只出 `listed` 正股（`suspended` / `renamed` 不进）。
- 禁删 lint：M1–M18 矩阵 + schema/引号组合全过，真实仓库自扫 RC=0；run_core 全链 ALL PASS。

## [1.1.0] - 2026-12-10

真实数据填入前置：`trade_calendar` / `meta_symbol` 采集通道上线，并补掉派生日历的三个高危口径问题。

### Added

- 新增 `scripts/seed_meta.py`：TuShare `trade_cal` / `stock_basic` 入库（`--start/--end`、幂等、`--st-file` 人工覆盖、字段按接口返回的 `fields` 动态索引）。
- `--cal-from-index`：tx `sh000001` 指数日线派生日历（标注 `derived_from_index`），不依赖 TuShare 配额；TuShare 可取时仍以官方日历为准并交叉校验。
- `--skip-calendar` / `--force`：分别用于只填品种、强制重拉。
- 新增 `tests/meta-seed-test.py`（T 系列），接入 `run_core`。

### Fixed

- **日历派生不再写假 0**：只落 bar 覆盖到的区间，边界外不落行；`start` 早于首 bar 或请求被 `min(800,…)` 截断 → `exit 2`，一行不写。
- **`end > last_bar`（盘前/盘中的今天、未来日期）**：只写到 `last_bar`，其后不落库，`calendar_covered` 据此判未覆盖，`--force` 可补。
- **SZSE 畸形成功响应**（`code==0` 但缺 `cal_date/is_open`）不再误判为「两所不一致」阻断，改为 WARN「本次仅 SSE 单源」。
- **TuShare 返回列序**：`fields=""` 时 `items` 列序与文档不一致，原按位置取列会把 `market` 读成行业缩写；改为按返回 `fields` 动态索引（calendar / stock_basic 全部接口）。

### Verified

- 真实 seed：`trade_calendar` 731 行（486 交易日）/ `meta_symbol` 5583 品种（main 3194 / gem 1412 / star 619 / bse 358，ST 196）；`daily_kline` 零改动。
- 真实小包 verify：无 `calendar_missing`、无 `meta_missing`，R-3c/R-3b 走真判据（仅剩 prev_close 单日缺失与无 factor 的正常降级）。

## [1.0.0] - 2026-12-10

首个正式版本：日频增量同步 / 三关校验 / 因子整段替换 / 个人库与单向备份 / 恢复演练 / 门禁与回归测试全套落地。

### Added

- 仓库骨架、门禁 workflow（`ocr 质量门禁` / 回写 / CodeReview）与 PR 模板（PR-M0-1）。
- 传输通道验证脚本与速率记录（PR-M0-2）。
- `migrations/0001_init`、`0004_restatement`（视图 `v_daily_kline`）与行情字段契约（PR-M1-1）。
- collect / normalize / load（幂等 DO NOTHING）（PR-M1-2）。
- pack + 第一关（manifest / checksums / sign）（PR-M1-3）。
- verify 第二三关 + apply（含 R-3b 板别×ST 涨跌幅、`LIMIT_EPS` 取整容差）（PR-M1-4）。
- reconcile 日对账与调度链 `run_day.py`（PR-M1-5）。
- `factor_version` 整段替换（单事务）、补充源 TuShare 接入（令牌只读 `TUSHARE_TOKEN`，缺失 exit 2）（PR-M2-1/2/3）。
- 因子与复权契约、`adj_price` 重算与 `--since` 语义（PR-M2-4）。
- `personal.db` 分库（`0003_personal.sql`）、行情只读连接 `query_only=ON`（PR-M3-1）。
- 单向备份（`VACUUM INTO` 优先 / `.backup` 降级、锁超时跳过不阻塞、保留 7 份）、`--reverse` 拒绝（PR-M3-2）。
- 恢复演练 `drill.py`（integrity / 行数 / 聚合比对，`--restore-to` 硬闸门、`--compare live|none`）（PR-M3-3）。
- personal 字段契约 `contracts/personal/field_contract.yaml`（PR-M3-4）。
- 契约 PK 校验修复：`yaml.safe_load` 逐表校验「该表 `primary_key` ⊆ 该表 `fields`」，纳入 personal 契约（PR #33/#35）。
- 契约 PK 负例回归 `tests/contract-pk-test.py`（五例，`--strict` 常驻 `run_core`）。
- R-3b 板别×ST 四档修正：主板 10% / 主板 ST 5% / 创业·科创（含 ST）20% / 北交所（含 ST）30%，修正「ST 一律 5%」误杀（M4）。
- PR 正文三栏门禁：`scripts/check_pr_body.py` + CI 接线（判据从 base 分支可信副本取，取不到判红）+ 防回退断言（M5）。
- 三脚本退出码契约成文 `docs/exit-codes.md` + 回归 `tests/exit-code-test.py`；`verify.py` 包缺对齐 exit 2；T16 `SELECT *` 检查大小写不敏感并覆盖 `contracts/`（M6）。
- 四条负例 T17–T20：sign 篡改（含改数据并同步改 files sha）、版本高拒、并发锁零部分写入、半包拒收；配套补版本协商与锁超时 exit 2（M7）。
- 使用说明 `docs/USAGE.md`。

### Changed

- `verify.py` 退出码分类：环境/未审成 → 2，数据问题 → 1，全过 → 0。
- `apply.py` 锁超时由 1 改为 2，并支持 `LOCK_TIMEOUT_S` 覆盖。
- 备份与演练统一走环境契约（`REPO_ROOT`/`MARKET_DB`/`PERSONAL_DB`/`BACKUP_DIR`/`DRILL_DIR`），不写死路径。

### Security

- 门禁判据不可被 PR 自带：门禁脚本与正文判据均从 base 分支可信副本执行，取不到判红。
- 契约 PK 校验此前三处假绿（只查首表 / 不读 personal / 字段跨表并集）已修复并有回归锁死。

## [Unreleased]

（下一版本改动写这里）