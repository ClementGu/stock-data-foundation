# LEDGER（留痕台账）

## 格式（每行一条，追加，勿删改历史行）

    <RFC3339 时间> | <域> | <类型> | <摘要> | <当事人>

- 域：infra / market / personal / docs / contracts / migrations / ci
- 类型：decision（裁定）/ change（变更）/ migration（迁移）/ rollback（回滚）/ note（备注）

## 记录

    2026-12-03T04:43:00+08:00 | infra | change | 建仓库骨架、门禁与自检（PR-M0-1） | openclaw
    2026-12-14T19:31:37+08:00 | migrations | change | 0006 生命周期层 + 0007 symbol_status_audit + 0008 alias 种子 + P0-3 禁删红线（v1.2.0） | 豆包
