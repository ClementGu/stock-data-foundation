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
  # M1-2 C1-C3 回归：单位换算 + tdx .day 解析 + T01/T03 幂等（设计 §9）
  python3 tests/m1-test.py || { echo "FAILED: tests/m1-test.py"; exit 1; }
  # M1-3 pack 回归：manifest/sign/checksums/zstd/check1 降级（设计 §3.2/§4；须 python3.14，无则显式 SKIP）
  python3 tests/pack-test.py || { echo "FAILED: tests/pack-test.py"; exit 1; }
fi

case "$rc" in
  0) echo "ALL PASS"; exit 0 ;;
  1) echo "FAILED"; exit 1 ;;
  2) echo "FAILED"; exit 2 ;;
  *) echo "FAILED"; exit 1 ;;
esac
