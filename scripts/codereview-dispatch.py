#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OCR 通过后派发 CodeReview（由 WorkBuddy 接收，转给 SillyGirl-bot）。

职责只有一件事：门禁绿了才把「这个 PR 的这个 sha 可以审了」告诉 WorkBuddy。
串行顺序由 workflow 的 needs 保证，这里不轮询、不判断门禁结论真假。

为什么不自己审：CodeReview 由 WorkBuddy 控制 SillyGirl-bot 完成，含 pass 后的 APPROVE。
审批要落在 bot 自己的身份上才计入 required approvals（GITHUB_TOKEN 的 approve 一律不计），
所以这一步只派发、不代审、不代批。

契约（POST，JSON）：
    {
      "event":   "ocr_passed",
      "repo":    "owner/name",
      "pr":      12,
      "sha":     "<head sha>",
      "base":    "main",
      "author":  "<PR 作者登录名>",
      "run_id":  "123456",
      "run_url": "https://github.com/o/n/actions/runs/123456",
      "gate":    {"check": "ocr 质量门禁", "verdict": "pass|na"}
    }
接收方应按 (repo, pr, sha) 去重——同一 sha 重跑会重复派发。

环境变量：
    WORKBUDDY_REVIEW_WEBHOOK   必填（secret）。未配置直接报错，不静默跳过。
    WORKBUDDY_REVIEW_TOKEN     可选。配了就带 Authorization: Bearer。
    REPO / PR / SHA / BASE / AUTHOR / RUN_ID / SERVER / VERDICT

退出码：0 派发成功或按设计跳过（na）；1 失败（配置缺失 / 接收方非 2xx）。

用法：
    python3 scripts/codereview-dispatch.py --dry-run
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

CHECK_NAME = "ocr 质量门禁"


def env(name, default=""):
    v = os.environ.get(name)
    return default if v is None else v.strip()


def build_payload():
    server = env("SERVER", "https://github.com").rstrip("/")
    repo = env("REPO")
    run_id = env("RUN_ID")
    return {
        "event": "ocr_passed",
        "repo": repo,
        "pr": int(env("PR") or 0),
        "sha": env("SHA"),
        "base": env("BASE") or "main",
        "author": env("AUTHOR"),
        "run_id": run_id,
        "run_url": "%s/%s/actions/runs/%s" % (server, repo, run_id) if run_id else "",
        "gate": {"check": CHECK_NAME, "verdict": env("VERDICT") or "pass"},
    }


def validate(p):
    missing = [k for k in ("repo", "pr", "sha") if not p.get(k)]
    if missing:
        print("::error::派发参数缺失：%s（这是 workflow 接线问题，不是接收方问题）"
              % ", ".join(missing))
        return False
    if "/" not in p["repo"]:
        print("::error::REPO 必须是 owner/name，实际为 %r" % p["repo"])
        return False
    return True


def post(url, token, payload, retries=1):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer %s" % token
    last = ""
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode("utf-8", "replace")[:200]
                return True, r.status, body
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last = "HTTP %s %s" % (e.code, detail)
            # 4xx 除了 429 都不重试：重试也只会拿到同一个拒绝
            if e.code != 429 and e.code < 500:
                return False, e.code, detail
        except Exception as e:  # 网络层
            last = "%s: %s" % (type(e).__name__, e)
        if attempt < retries:
            print("::warning::派发失败（%s），%d 秒后重试一次" % (last, 3))
            time.sleep(3)
    return False, 0, last


def main(argv=None):
    ap = argparse.ArgumentParser(description="OCR 通过后派发 CodeReview")
    ap.add_argument("--dry-run", action="store_true", help="只打印 payload，不发请求")
    ap.add_argument("--url", default="", help="覆盖 WORKBUDDY_REVIEW_WEBHOOK（测试用）")
    a = ap.parse_args(argv)

    payload = build_payload()

    # verdict=na：没有可审的改动，审了也是空 diff。跳过而不是报错。
    if payload["gate"]["verdict"] == "na":
        print("▸ 门禁结论为 na（无可审改动），不派发 CodeReview")
        return 0

    if not validate(payload):
        return 1

    url = a.url or env("WORKBUDDY_REVIEW_WEBHOOK")
    if a.dry_run:
        print("▸ dry-run，不发送。目标：%s" % (url or "<未配置>"))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if not url:
        print("::error::未配置 WORKBUDDY_REVIEW_WEBHOOK。没有它 CodeReview 永远不会启动，"
              "PR 会一直卡在缺 approve 上。请在仓库 Settings → Secrets 里补上，"
              "地址由 WorkBuddy 侧提供。")
        return 1

    ok, status, detail = post(url, env("WORKBUDDY_REVIEW_TOKEN"), payload)
    if not ok:
        print("::error::派发 CodeReview 失败（%s）。这个 PR 不会有人审，也就不会有人 approve；"
              "修好接收方或 secret 后重跑本 job 即可。" % (detail or status))
        return 1

    print("▸ 已派发 CodeReview：PR #%s sha=%s（HTTP %s）"
          % (payload["pr"], payload["sha"][:7], status))
    if detail:
        print("  接收方回执：%s" % detail)
    return 0


if __name__ == "__main__":
    sys.exit(main())
