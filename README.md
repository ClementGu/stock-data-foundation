# stock-data-foundation

云端权威行情库 → 本地只读副本的日频收盘后增量同步（传行不传文件）。本项目只做数据层，不含任何交易指令。

## 是什么

- 云端（豆包环境）：采集 → 入库 → 打包 → 校验 → 应用，单一权威 `market.db`。
- 本地：只读行情副本 + 个人库 `personal.db`（物理分离、单向备份）。
- 门禁：每个 PR 过 `ocr 质量门禁`（open-code-review）与 workbuddy 人工审查，两者都过才可合。

## 怎么跑

    # PR 前必跑：自检（0=过 / 1=违规 / 2=环境不足）
    python3 scripts/selfcheck.py

    # 核心测试子集（先 cd 到仓库根，再跑 selfcheck）
    bash tests/run_core.sh

路径类环境变量（不写死）：`REPO_ROOT` / `INBOX_DIR` / `OUTBOX_DIR` / `BACKUP_DIR`，取值与降级见 `docs/design-v4.md` §2.7。

## 怎么发版

1. 只给 `main` 上通过门禁的提交打语义化 tag（`MAJOR.MINOR.PATCH`）。
2. 更新 `CHANGELOG.md`（Unreleased → 版本号 + 日期）。
3. 打 tag 并推送：`git tag -a vX.Y.Z && git push origin vX.Y.Z`。
