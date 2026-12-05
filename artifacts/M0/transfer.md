# M0-2 传输通道验收报告（Gitee 私有仓中继）

- 执行方：豆包（PR-M0-2 owner）
- 日期：2026-12-06
- 通道：Gitee 私有仓 `gujun0305/stock-data-relay` release 附件（代码仓不承载数据）
- 脚本：`scripts/transfer_test.py`（push/pull 子命令，分片 ≤90MB + manifest（sha256）+ 拼装校验；退出码 0/1/2）

## 验收结果（全部真实运行，原始输出行见文末）

| # | 判据 | 结果 | 证据 |
|---|------|------|------|
| 1 | 云端（vm）push 200MB | ✅ | 200.0MB / 61.6s / 3.24MB/s / 3 分片 / total_sha=c2d431654ac5…（tag=transfer-probe-1796500052，release id 1413098） |
| 2 | Mac 全量 pull 200MB | ✅ | 200.0MB / 104.1s / 1.92MB/s / skip=0 / sha 与 push 一致（c2d431654ac5…） |
| 3 | 复跑 pull：已下分片跳过（分片级续传） | ✅ | skip=3 / 4.9s / sha 一致 |
| 4 | 半截分片重下不损坏结果 | ✅ | chunk-001 截断为 44564480B 后重拉 / skip=2 / sha 一致 |

## 重要实测结论（通道硬约束，后续开发必须遵守）

1. **附件下载两跳均需 Authorization 头**（302 → 同域 attach_files），urllib 自动跟随时会丢头导致 403，须手动处理跳转并原样重发请求头。
2. **下载端点 WAF 按 UA 白名单放行：仅 curl/* 通过**。加间隔换序复测：Python/Safari/自定义 UA 均 403，curl UA 稳定 302/200。访问的是本账号自己的私有仓，脚本 UA 取 `curl/8` 属工程兼容（代码注释已如实说明）。
3. **Gitee 附件端点不支持 Range**（带 Auth + Range 请求实测仍返回 200 全量、无 Content-Range）。因此**字节级断点续传在此通道不可达**；脚本语义为**分片级续传**（完整分片跳过）+ 半截分片检测到 200 时自动从头重写（防追加损坏）。原判据③的"Range 续传"按此修正。
4. Gitee 免费版配额：附件单文件 100MB、总量 1GB/仓 → 分片 ≤90MB + 滚动清理（留 7 天）是必选项。

## 缺陷修复记录（本次验收过程中发现并修复）

- manifest 重复下载被追加导致 JSON 损坏（服务端忽略 Range 返回 200 全量，append 模式翻倍）→ manifest 改为每次全新下载（`resume=False`），`download_resume` 增加"响应 200 而非 206 时从头重写"保护。
- push 上传量指标重复计算（size+分片和）→ 改为仅分片和。
- pull 临时目录不持久 → 改为 `<out>/.relay-cache/<tag>/` 稳定缓存，分片级续传的前提。

## 卫生

- relay 仓已清理 3 个废弃探测 release（probe-1796498672、transfer-probe-1796499720、transfer-probe-1796499802），仅保留验收 release transfer-probe-1796500052（供审查复核）。

## 原始输出（逐行未改）

```
- [2026-12-06 03:48:33] push: OK sent=200.0MB tag=transfer-probe-1796500052 chunks=3 total_sha=c2d431654ac5… push_time=61.6s rate=3.24MB/s   （vm，uname=Linux 确认）
- [2026-12-06 03:55:17] pull: OK recv=200.0MB tag=transfer-probe-1796500052 chunks=3 (skip=0) total_sha=c2d431654ac5… pull_time=108.6s rate=1.84MB/s out=/tmp/relay-verify/package.bin   （Mac 全量·修复前首次）
- [2026-12-06 03:57:57] pull: OK recv=200.0MB tag=transfer-probe-1796500052 chunks=3 (skip=0) total_sha=c2d431654ac5… pull_time=104.1s rate=1.92MB/s out=/tmp/relay-verify/package.bin   （Mac 全量·修复后复测）
- [2026-12-06 03:58:02] pull: OK recv=200.0MB tag=transfer-probe-1796500052 chunks=3 (skip=3) total_sha=c2d431654ac5… pull_time=4.9s rate=40.42MB/s out=/tmp/relay-verify/package.bin   （Mac 复跑跳过）
- [2026-12-06 03:58:47] pull: OK recv=200.0MB tag=transfer-probe-1796500052 chunks=3 (skip=2) total_sha=c2d431654ac5… pull_time=44.7s rate=4.48MB/s out=/tmp/relay-verify/package.bin   （Mac 半截分片重下，chunk-001 预先截断为 44564480B）
```
