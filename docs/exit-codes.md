# 脚本退出码契约（verify / apply / reconcile）

> 来源：设计 §9.1（design-v5.md）。本文档把契约落成仓库内可查的表，
> 门禁/对账/调度据此判定；回归锁定在 `tests/exit-code-test.py`（M6）。

## 统一语义

| 脚本 | 0 | 1 | 2 |
|---|---|---|---|
| `verify.py` | 三关全过 | 数据问题（校验不过/越界） | 环境/未审成（包缺/manifest 坏） |
| `apply.py` | 应用成功 | 数据问题（行违规被拒） | 环境失败（锁/磁盘/rollback） |
| `reconcile.py` | 差额=0 | 数据不一致（出工单） | 环境（读不到一端库） |

约定：

- 非 0 一律 **fail-closed**：任何非 0 都视为失败，不静默放过。
- `run_day.py` 任一步非 0 → **停链 + 告警**，不静默续跑（对齐准则 7）。
- 环境不足（库缺/依赖缺等）→ exit 2 并打印「环境不足」字样明示，不与数据问题混淆。

## 实现现状对照（M6 落地时核过，供裁定）

| 情形 | 契约 | 实现 | 状态 |
|---|---|---|---|
| verify：库缺（MARKET_DB 不存在） | 2 | 2 | 一致 |
| verify：数据越界（R-3b 等三关不过） | 1 | 1 | 一致 |
| apply：库缺 | 2 | 2 | 一致 |
| apply：verify 不过拒收 | 1 | 1 | 一致 |
| reconcile：库缺（daily/noop/db-export） | 2 | 2 | 一致 |
| reconcile：差额≠0 | 1 | 1 | 一致 |
| verify：**包目录缺** | 2（未审成） | 2 | 已对齐（openclaw 12-10 裁定，随本单改为 return 2 + 文案「未审成」；verify-test 第 1 节断言同步改 2） |
| apply：包目录缺 | （表未列） | 1（上游未出包，拒收不动库） | 与 verify 不同口径：apply 的 2=锁/磁盘/rollback，包缺按「verify 未过拒收」归 1（§9.1 表未列，维持现状） |

## T16：禁 `SELECT *`（大小写不敏感）

- 范围：`scripts/` 与 `contracts/`（`tests/` 不在此列）。
- 检查：剥离注释后匹配 `(?i)\bselect\s+\*\b`，命中即违规（exit 1）。
- 锁定：`tests/exit-code-test.py` 第 4 节（含临时目录负例自测，检查器本身能抓到坏文件）。
