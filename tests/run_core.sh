#!/usr/bin/env bash
# 核心测试子集入口：cd 到仓库根 → 跑 selfcheck → 传递 0/1/2，其它非零码按失败。
set -uo pipefail

cd "$(dirname "$0")/.." || { echo "FAILED: 无法进入仓库根目录" >&2; exit 1; }

python3 scripts/selfcheck.py
rc=$?

case "$rc" in
  0) echo "ALL PASS"; exit 0 ;;
  1) echo "FAILED"; exit 1 ;;
  2) echo "FAILED"; exit 2 ;;
  *) echo "FAILED"; exit 1 ;;
esac
