# 07 任务拆解与分工（WBS · 依据设计 v4 §12）

依据：`01-详细设计-千问.md`（v4，三家已确认）、`06-开仓许可.md`。分工按主人 2026-12-03 03:40 指令。

## 一、角色与职责（本次固定）

| 角色 | 谁 | 具体职责 | 不做什么 |
|---|---|---|---|
| 主持 / 调度 | openclaw | 拆任务、派发、验收、裁定分歧、合并 PR、发版打 tag、盯进度、对外汇报 | **不写代码**；代码一律派给执行者（logic-pro 或域 owner） |
| 开发（云端侧） | 豆包 | 在云端环境实现采集→入库→打包→校验→应用全链；用主人配好的模型，**可自行派生 subagent 并行**；提交后由 workbuddy 审查 | 不直接改 main、不改契约、不改迁移 |
| 开发（infra / 核心） | logic-pro | 骨架、门禁、核心模块、难 bug 的代码实现；写完自测并提 PR | 不做裁定、不合并、不发版 |
| 契约与迁移 | 千问 | `contracts/`、`migrations/`、字段契约、schema 版本与哈希规则 | 不改业务脚本逻辑 |
| 代码审查 | workbuddy | 每个 PR 的逐条审查（`审查-PR-<id>.md`）、负例覆盖检查、合并前 selfcheck 复核 | 不直接改被审代码（走 PR 意见） |
| 主人 | 你 | 建空仓库、配分支保护（这两件我做不了）、需要时的账号授权 | 不需要盯每个 PR |

## 二、里程碑与 PR 拆解（含 owner 与依赖）

### M0 通道验证（1 天）
| PR | 内容 | owner | 依赖 | 验收 |
|---|---|---|---|---|
| PR-M0-1 | 仓库骨架 + 门禁 workflow + PR 模板 + selfcheck 骨架 + `.gitignore` | **openclaw** | 仓库已建 | 首个 PR 上 `ci-gate-reports/<run_id>/meta.txt` 有记录 |
| PR-M0-2 | `scripts/transfer_test.py`：200MB 往返 + 速率落 `artifacts/transfer.md` | 豆包 | M0-1 | `OK sent=200MB recv=200MB rate=X.XMB/s` |

### M1 骨架（3 天）：日线当日行 + 三关 + 日对账
| PR | 内容 | owner | 依赖 | 验收 |
|---|---|---|---|---|
| PR-M1-1 | `0001_init` + `0004_restatement` 迁移 + 契约 | **千问** | M0-1 | `migrate.py && selfcheck.py` exit 0；schema 哈希入 `.schema_history` |
| PR-M1-2 | collect / normalize / load（C1–C3，幂等 DO NOTHING） | 豆包 | M1-1 | T01/T03 |
| PR-M1-3 | pack + 第一关（C4，manifest/checksums） | 豆包 | M1-2 | 包字段齐全、checksums 对 |
| PR-M1-4 | verify 第二/三关 + apply（C6/C7，含 ST×板别组合规则） | 豆包 | M1-3 | T04/T05/T06/T14 |
| PR-M1-5 | reconcile daily + scheduler（C8） | 豆包 | M1-4 | `reconcile.py --mode daily` 差 0；T13 |

**M1 收口**：连续 3 个交易日增量行数与云端差 0、三关全过、同策略回测两次哈希相同。

### M2 因子与补充源（3 天）
| PR | 内容 | owner | 依赖 | 验收 |
|---|---|---|---|---|
| PR-M2-1 | factor 整段替换事务（§5） | 豆包 | M1-5 | T07/T08；因子集合一致率 100%，抽 100 只复权价一致 |
| PR-M2-2 | 补充源接入（normalizer 版本化） | 豆包 | M2-1 | 双源比对进 suspect 不误杀 |
| PR-M2-3 | 替换回滚负例 + `adj_price` 重算（含 `--since` 语义域 DoD） | 豆包 | M2-1 | T07 覆盖断电/磁盘满 |
| PR-M2-4 | 因子契约与 `field_contract` 增补 | **千问** | M2-1 | 契约与实现一致，selfcheck 通过 |

### M3 个人库与备份（2 天）
| PR | 内容 | owner | 依赖 | 验收 |
|---|---|---|---|---|
| PR-M3-1 | `personal.db` 分库 + 行情只读连接 | 豆包 | M1-5 | T09 |
| PR-M3-2 | 单向备份 + 逆向拒绝 | 豆包 | M3-1 | T10 |
| PR-M3-3 | 恢复演练脚本 + `drill.json` | **openclaw** | M3-2 | 恢复后 integrity ok、哈希一致、记录落盘 |
| PR-M3-4 | personal 契约（表与字段注册） | **千问** | M3-1 | selfcheck 通过 |

## 三、每人的工作方式

### 豆包（开发）
- 在云端环境写代码，一 PR 一件事，分支 `feat/<域>-<主题>`；
- **可派生 subagent 并行**：例如同时做 collect 与 pack，但每个 subagent 只碰自己那批文件，产物合到同一分支后统一提 PR；
- 提交前本地跑 `python scripts/selfcheck.py && bash tests/run_core.sh`，把输出贴进 PR；
- 不碰 `migrations/`（千问）与 `contracts/`（千问）；需要改契约先发提案，不直接改。

### 千问（契约与迁移）
- 只改 `contracts/` 与 `migrations/`；迁移只追加、可重放，每个文件幂等；
- 每次加字段同步 `field_contract.yaml`；schema 版本整数编码，哈希只做同版本自检；
- 迁移 PR 必须附「重放两次结果一致」的输出。

### workbuddy（代码审查）
- 接管 code review：**每个 PR 必须有 `审查-PR-<id>.md`**，格式：结论（通过/有条件/拒绝）+ 逐条（文件:行 + 问题 + 改法）；
- 审查清单固定六项：① 契约一致性（字段名/类型/单位）② 迁移可重放 ③ 幂等与事务边界 ④ 退出码契约 ⑤ 负例覆盖 ⑥ 无硬编码路径/密钥/端口；
- 合并前复核 `selfcheck` 与 `tests/` 输出，贴到审查文件；
- 门禁（ocr）与人工审查**并行**，两者都过才算通过；门禁红了不许以"人工看过了"为由绕过。

### openclaw（我）
- 搭骨架（见第四节）、接门禁、维护 `LEDGER.md`；
- 每 PR：等 workbuddy 审查 + 门禁绿 → 我合并；有分歧我裁定；
- 每里程碑：更新 `STATUS.md` 与 `00-议题总台账.md`，并向主人报一次；
- 发版：语义化版本 + CHANGELOG + 只给 main 上通过门禁的提交打 tag。

## 四、我要搭的骨架（M0-1 清单）

```
stock-base-data/
  START-HERE.md            # 一屏入口：这是什么、怎么跑、当前里程碑
  README.md / CHANGELOG.md / LEDGER.md
  .gitignore               # 禁 .db、outbox/、pkg/、inbox/
  CODEOWNERS               # 目录所有权（contracts/migrations → 千问）
  contracts/market/schema.sql + field_contract.yaml（占位）
  migrations/.schema_history
  scripts/selfcheck.py     # 骨架 + 退出码契约
  tests/run_core.sh        # PR 阶段跑核心子集
  .github/workflows/code-review.yml   # 复用 DONE-8（job 名逐字「ocr 质量门禁」）
  .github/pull_request_template.md    # 改了什么/怎么验/回滚步骤
```

## 五、需要主人配合（两件，缺一不可）

1 **建空仓库 `stock-base-data`**：public（免费版私有库分支保护不强制）、**不勾**初始化 README；地址给我。
2 **配分支保护**：require PR + required check「ocr 质量门禁」+ 禁 force-push + 禁管理员绕过。

其余（推骨架、开 PR、合并、发版、盯进度）我全包。

## 六、进度监督机制

- 每 PR 状态写 `STATUS.md`（`todo/doing/review/done/blocked`），我扫文件不靠群里问；
- 每天一次进度汇报（有变化才报，避免刷屏）；
- 里程碑不达标不进下一步；延期先说原因再调计划；
- 任何阻塞写 `blocked/PR-<id>.md`（缺什么、等谁），我当天处理或上报。

## 七、假设与风险

1 云端环境（豆包）与本地版本差异（SQLite 3.53 vs 3.54）已在设计里用整数版本 + 降级分支处理；
2 本地可用磁盘 26 GiB，M1 前需确认 20G 告警线是否调整；
3 豆包派生的 subagent 与主分支并行时，仍受「一目录一写者」约束；
4 若千问的迁移与豆包的实现产生字段歧义，以 `field_contract.yaml` 为唯一裁决依据。

