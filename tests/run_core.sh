#!/usr/bin/env bash
# 核心测试子集入口：cd 到仓库根 → 跑 selfcheck → 传递 0/1/2，其它非零码按失败。
set -uo pipefail

cd "$(dirname "$0")/.." || { echo "FAILED: 无法进入仓库根目录" >&2; exit 1; }

python3 scripts/selfcheck.py
rc=$?

# 门禁豁免的自测单独跑：它要抽出 quality-gate.sh 里的判定块，和 selfcheck 的职责不重合。
if [ "$rc" = "0" ]; then
  python3 tests/ocr-waiver-test.py || { echo "FAILED: tests/ocr-waiver-test.py"; exit 1; }
  # 评审脚本的回归（假 GitHub + 假 LLM，进程内起服务，秒级）
  python3 tests/code-review-test.py || { echo "FAILED: tests/code-review-test.py"; exit 1; }
  # workflow 必须是合法 YAML：块标量被顶格行截断时 GitHub 直接不注册，且不报警
  python3 tests/workflow-yaml-test.py || { echo "FAILED: tests/workflow-yaml-test.py"; exit 1; }
  # migrate.py 回归：历史跟 DB 走 + 重放幂等 + 漂移/损坏 fail-closed（openclaw P1）
  python3 tests/migrate-test.py || { echo "FAILED: tests/migrate-test.py"; exit 1; }
  # M3: check_contract 逐表 PK 负例回归（修复后 --strict 应全绿，任一红→exit 1）
  python3 tests/contract-pk-test.py --strict || { echo "FAILED: tests/contract-pk-test.py --strict"; exit 1; }
  # M1-2 C1-C3 回归：单位换算 + tdx .day 解析 + T01/T03 幂等（设计 §9）
  python3 tests/m1-test.py || { echo "FAILED: tests/m1-test.py"; exit 1; }
  # M1-3 pack 回归：manifest/sign/checksums/zstd/check1 降级（设计 §3.2/§4）。
  # 须 Python ≥3.14（stdlib compression.zstd）；PYTHON_BIN 可覆盖，
  # 缺省先试 python3、失败再找 python3.14，都没有 → rc=2 环境不足（不静默 SKIP，openclaw 06:58 裁定）。
  if [ -z "${PYTHON_BIN:-}" ]; then
    if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)' 2>/dev/null; then
      PYTHON_BIN=python3
    elif command -v python3.14 >/dev/null 2>&1; then
      PYTHON_BIN=python3.14
    else
      echo "FAILED: tests/pack-test.py 环境不足（需 Python ≥3.14，可用 PYTHON_BIN 指定）"
      exit 2
    fi
  fi
  "$PYTHON_BIN" tests/pack-test.py || { echo "FAILED: tests/pack-test.py"; exit 1; }
  # M1-4 verify/apply 回归：第2/3关 + apply 单事务幂等/回滚（设计 §4/§3.4）。
  # 同一 PYTHON_BIN 机制（≥3.14 才有 stdlib compression.zstd）。
  "$PYTHON_BIN" tests/verify-test.py || { echo "FAILED: tests/verify-test.py"; exit 1; }
  # M1-5 reconcile/run_day 回归：C8 三项判据 + noop 防误报 + 调度器 C5→C8 串接（设计 §6/§7.1/§7.4）。
  "$PYTHON_BIN" tests/reconcile-test.py || { echo "FAILED: tests/reconcile-test.py"; exit 1; }
  # M2-1 因子整段替换回归：§5.1 判定/§5.2 独立事务/T07 逐行回滚/T08 只读拒写/
  # 一致率 100% + 100 只复权价抽检 + §5.4 熔断 + 幂等分支补同步。
  "$PYTHON_BIN" tests/factor-swap-test.py || { echo "FAILED: tests/factor-swap-test.py"; exit 1; }
  # M2-2 补充源回归：TuShare 采集负例（缺 token exit 2 / 后端错误原样报）+
  # normalizer 版本化 + 双源比对不误杀（close 0.5% / amount 0.05% B10）+ 权威行出包。
  "$PYTHON_BIN" tests/sup-source-test.py || { echo "FAILED: tests/sup-source-test.py"; exit 1; }
  # M2-3 复权重算回归：--since=因子变更生效日（hfq 只重算 date>=D、qfq 整段）+
  # T07 扩展（断电/磁盘满/因子新价格旧显式标记）+ §5.4 熔断复用。
  "$PYTHON_BIN" tests/recompute-test.py || { echo "FAILED: tests/recompute-test.py"; exit 1; }
  # M3-1 分库回归：personal.db 分库迁移（0003_personal.sql，--scope personal）+
  # market 只读连接（query_only=ON）+ T09 写被拒负例。
  "$PYTHON_BIN" tests/personal-test.py || { echo "FAILED: tests/personal-test.py"; exit 1; }
  # M3-2 备份回归：单向快照（VACUUM INTO 优先/降级 .backup）+ 锁 30s 跳过 +
  # T10 --reverse 拒绝 + 保留 7 份清理 + backup_personal 重试/告警。
  "$PYTHON_BIN" tests/backup-test.py || { echo "FAILED: tests/backup-test.py"; exit 1; }
  # M3-3 恢复演练：快照→恢复副本 integrity/行数/关键聚合比对，结果落 run/<D>/drill.json；
  # 覆盖「副本被破坏→passed=false exit 1」「无快照→exit 2」负例。
  "$PYTHON_BIN" tests/drill-test.py || { echo "FAILED: tests/drill-test.py"; exit 1; }
  # M5 PR 正文门禁：三栏「改了什么/怎么验/回滚」纯文本判据（design-v4 §11.6）。
  python3 tests/pr-body-test.py || { echo "FAILED: tests/pr-body-test.py"; exit 1; }
  # M6 退出码契约回归：verify/apply/reconcile 三脚本×三情形（干净0/数据1/环境2，§9.1）+
  # T16 SELECT * 检查（大小写不敏感、scripts/+contracts/，剥注释，负例自测）。
  "$PYTHON_BIN" tests/exit-code-test.py || { echo "FAILED: tests/exit-code-test.py"; exit 1; }
  # M1-meta-seed 回归：seed_meta（TuShare trade_cal 两所交叉校验 + stock_basic board
  # 四映射/未知值 exit 2、is_st 判定与 st-file 覆盖、重放幂等、缺令牌 exit 2），
  # 本地 mock 后端不依赖真实令牌/网络。
  "$PYTHON_BIN" tests/meta-seed-test.py || { echo "FAILED: tests/meta-seed-test.py"; exit 1; }
  # backfill_tdx 回归：两位前缀白名单运行时取自 meta_symbol（指数 899050/899601
  # 被拒、正股通过）、meta 空表 exit 2、is_stock 空串/短码不抛（#47）。
  "$PYTHON_BIN" tests/backfill-test.py || { echo "FAILED: tests/backfill-test.py"; exit 1; }
  # #49 品种协调层：symbol_registry 的 status/kind 分类、universe 视图、幂等重建、
  # 已消失品种清理、缺表 exit 2 负例（设计书 §4/§6）。
  "$PYTHON_BIN" tests/symbol-lifecycle-test.py || { echo "FAILED: tests/symbol-lifecycle-test.py"; exit 1; }
  # P0-3 禁删红线：daily_kline / symbol_registry 的 DELETE 必须有 delete-basis.json 依据
  # （#49 v6 §2.3）；三类语义口径：注释/docstring/词边界/文案放行，SQL 表本体引用抓。
  "$PYTHON_BIN" tests/lint-no-delete-test.py || { echo "FAILED: tests/lint-no-delete-test.py"; exit 1; }
  "$PYTHON_BIN" tests/negative-test.py || { echo "FAILED: tests/negative-test.py"; exit 1; }  # M7 负例 T17-T20
fi

case "$rc" in
  0) echo "ALL PASS"; exit 0 ;;
  1) echo "FAILED"; exit 1 ;;
  2) echo "FAILED"; exit 2 ;;
  *) echo "FAILED"; exit 1 ;;
esac
