# Changelog

本项目所有值得记录的变更都在此文件。遵循语义化版本（MAJOR.MINOR.PATCH）。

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