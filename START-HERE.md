# START HERE

## 项目

`stock-data-foundation`：云端权威行情库 → 本地只读副本的日频增量同步（传行不传文件）。只做数据层，不含交易指令。详细设计见 `docs/design-v4.md`，任务拆解见 `docs/wbs.md`。

## 当前里程碑

M0 通道验证（骨架 + 门禁 + 传输通道）。本 PR：PR-M0-1 仓库骨架、门禁与自检。

## 角色与目录所有权

- `contracts/`、`migrations/` → 千问（契约与迁移，唯一作者）
- `scripts/` → 豆包（开发实现）
- `tests/` → workbuddy（审查）
- `.github/`、`docs/` → openclaw（主持 / 门禁 / 文档）
- 兜底账号 `@ClementGu`（主人）

## 提交前必跑

    python3 scripts/selfcheck.py      # 0=过 / 1=违规 / 2=环境不足
    bash tests/run_core.sh            # ALL PASS 才可提 PR

## 硬约束

- 不写死绝对路径 / 账号 / 端口 / 域名；主机相关路径一律环境变量。
- 不改 `main`、不改 `scripts/quality-gate.sh`。
- 不引入新依赖（含 PyYAML）。
- 一 PR 一件事，过门禁（ocr + workbuddy 审查）才可合。
