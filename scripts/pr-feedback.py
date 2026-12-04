#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把一次评审的 findings 变成 PR 上的三个动作（与评审引擎无关，谁产出 findings 都能用）。

  1) REQUEST_CHANGES review —— 有 critical/high 时发，真能挡住合并
  2) 幂等评论 —— 正文首行 `<!-- <source> -->`，有旧的就 PATCH 覆盖，正文 @ 作者
  3) 飞书群消息 —— 配了 LARK_WEBHOOK_URL 才发（可选 LARK_SECRET 加签）

为什么不做「通过就 APPROVE」：GITHUB_TOKEN 发出的 approve 不计入 required approvals，
bot 自动 approve 等于伪造人工门；通过时只留评论，approve 永远留给人。

输入契约（--findings 指向的 JSON）：
  {
    "source": "codereview",              # 可选，决定评论标记，默认 codereview
    "verdict": "blocked",                # 可选，blocked/pass，缺省按有无 critical/high 推断
    "summary": "一句话结论",              # 可选
    "sha": "abc1234",                    # 可选
    "comments": [{"path": "a.py", "start_line": 42, "severity": "high",
                  "category": "bug", "content": "问题描述"}]
  }
  severity 只认 critical/high 为「必须修复」，其余进提示级；字段缺失按 ? 渲染，不丢条目。

环境变量：
  GH_TOKEN / REPO(owner/name) / PR(数字) / SERVER(默认 https://github.com)
  LARK_WEBHOOK_URL / LARK_SECRET(可选，飞书自定义机器人加签)
  CODE_REVIEW_BLOCK_SEVERITIES(默认 critical,high)

退出码：0 全部完成或按权限跳过；1 有非权限类失败（这类要看得见，不能被静默吞掉）。
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request

MAX_BODY = 65000          # GitHub 评论硬上限 65536，留余量
MAX_LIST = 25             # 单档最多列 25 条，避免正文爆掉


def env(key, default=""):
    return (os.environ.get(key) or default).strip()


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def one_line(text, limit=400):
    """压成单行：评论正文里的换行会截断 markdown 列表项。"""
    return " ".join(str(text or "").split())[:limit]


def api_base(server):
    s = (server or "https://github.com").rstrip("/")
    return "https://api.github.com" if s.endswith("github.com") else s + "/api/v3"


class Client:
    def __init__(self, token, base):
        self.token = token
        self.base = base

    def call(self, method, path, payload=None):
        """返回 (status, obj)。401/403 直接抛 HTTPError 交给调用方判「没权限」。"""
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "code-review-feedback",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        code, body = 0, ""
        for attempt in (1, 2, 3):
            req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read().decode("utf-8") or "null"
                    try:
                        return resp.status, json.loads(raw)
                    except Exception:
                        return resp.status, {"raw": raw[:400]}
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise
                try:
                    body = e.read().decode("utf-8", "replace")[:400]
                except Exception:
                    body = ""
                code = e.code
                if e.code == 429 or 500 <= e.code < 600:
                    time.sleep(2 * attempt)
                    continue
                return code, {"message": body}
            except Exception as e:                       # 网络抖动 / 超时
                code, body = 0, str(e)[:400]
                time.sleep(2 * attempt)
        return code, {"message": body}


def lark_push(url, secret, text):
    """飞书自定义机器人：无 secret 直接发；有 secret 按官方加签规则带 timestamp/sign。"""
    payload = {"msg_type": "text", "content": {"text": text}}
    if secret:
        ts = str(int(time.time()))
        string_to_sign = "%s\n%s" % (ts, secret)
        digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        payload["timestamp"] = ts
        payload["sign"] = base64.b64encode(digest).decode()
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        obj = json.loads(raw)
    except Exception:
        obj = {"raw": raw[:200]}
    # 飞书成功是 code=0；非 0 要报出来，不能当成功
    if isinstance(obj, dict) and obj.get("code") not in (0, None):
        raise RuntimeError("Lark 返回 code=%s msg=%s" % (obj.get("code"), obj.get("msg")))
    return obj


def build_comment(source, author, findings, hard, soft, pr, repo, server, check, run_id):
    total_hard = len(hard)
    verdict = str(findings.get("verdict") or ("blocked" if total_hard else "pass")).lower()
    title = "CodeReview：待修改 ❌" if total_hard else "CodeReview：已通过 ✅"
    run_url = "%s/%s/actions/runs/%s" % (server.rstrip("/"), repo, run_id) if run_id else ""

    L = ["<!-- %s -->" % source, "## " + title, ""]
    if author:
        L.append("@%s 这条评审有需要你处理的问题。" % author)
        L.append("")
    L.append("> 由 `%s` 自动维护：**同一条评论会被覆盖更新**，不会重复刷屏。"
             "本评论不代表合并许可，approve 仍由人给。" % check)
    L.append("")
    if findings.get("summary"):
        L.append("**结论**：%s" % one_line(findings["summary"], 500))
        L.append("")
    L.append("| 项 | 值 |")
    L.append("| --- | --- |")
    L.append("| 结论 | `%s` |" % verdict)
    L.append("| 必须修复 | **%d** 条 |" % total_hard)
    L.append("| 提示级 | %d 条 |" % len(soft))
    if findings.get("sha"):
        L.append("| 提交 | `%s` |" % str(findings["sha"])[:7])
    if run_url:
        L.append("| 运行 | [%s](%s) |" % (run_id, run_url))
    L.append("")

    if hard:
        L.append("### 必须修复（%d 条）" % total_hard)
        L.append("")
        for i, c in enumerate(hard[:MAX_LIST], 1):
            L.append("%d. `%s:%s` **[%s/%s]** %s" % (
                i, c.get("path") or "?", c.get("start_line") or "?",
                c.get("severity") or "?", c.get("category") or "-",
                one_line(c.get("content"))))
        L.append("")
        if total_hard > MAX_LIST:
            L.append("… 另有 %d 条，见 run 日志。" % (total_hard - MAX_LIST))
            L.append("")

    if soft:
        L.append("<details><summary>提示级 %d 条（不阻断合并）</summary>" % len(soft))
        L.append("")
        for c in soft[:MAX_LIST]:
            L.append("- `%s:%s` [%s/%s] %s" % (
                c.get("path") or "?", c.get("start_line") or "?",
                c.get("severity") or "?", c.get("category") or "-",
                one_line(c.get("content"), 240)))
        if len(soft) > MAX_LIST:
            L.append("- … 另有 %d 条" % (len(soft) - MAX_LIST))
        L.append("")
        L.append("</details>")
        L.append("")

    if total_hard:
        L.append("修完再 push，本评论会自动更新；必须修复归零后才会转为「已通过」，"
                 "approve 需要人给。")
    else:
        L.append("本轮没有问题。**approve 不在这里给**——合并许可仍由人审后批准。")
    L.append("")
    L.append("---")
    L.append("<sub>PR #%s · `%s`｜机器评审只做提示与拦截，不代表代码合格。</sub>" % (pr, check))

    body = "\n".join(L)
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY - 80] + "\n\n…（正文过长已截断）\n"
    return title, body


def build_review_body(title, hard, check):
    lines = [title, "", "共 %d 条 critical/high 需要修复（明细见对话区评论）。" % len(hard), ""]
    for c in hard[:5]:
        lines.append("- `%s:%s` %s" % (c.get("path") or "?", c.get("start_line") or "?",
                                       one_line(c.get("content"), 160)))
    if len(hard) > 5:
        lines.append("- … 另有 %d 条" % (len(hard) - 5))
    lines.append("")
    lines.append("<sub>由 %s 自动提交；机器评审的 REQUEST_CHANGES 需要在修复后重新评审才会解除。</sub>" % check)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--findings", required=True, help="评审结果 JSON 路径")
    ap.add_argument("--source", default="", help="评论标记来源，默认取 findings.source 或 codereview")
    ap.add_argument("--check", default="", help="展示用的评审名，默认 CodeReview")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不调任何 API")
    args = ap.parse_args()

    findings = load_json(args.findings)
    if not findings:
        print("::error::读不到评审结果：%s" % args.findings)
        return 1

    source = (args.source or findings.get("source") or "codereview").strip()
    check = args.check or "CodeReview"
    block_sevs = {s.strip().lower() for s in env("CODE_REVIEW_BLOCK_SEVERITIES", "critical,high").split(",") if s.strip()}
    comments = [c for c in (findings.get("comments") or []) if isinstance(c, dict)]
    hard = [c for c in comments if str(c.get("severity") or "").lower() in block_sevs]
    soft = [c for c in comments if str(c.get("severity") or "").lower() not in block_sevs]

    repo, pr = env("REPO"), env("PR")
    token, server = env("GH_TOKEN"), env("SERVER", "https://github.com")
    run_id = env("RUN_ID")
    title, body = build_comment(source, "", findings, hard, soft, pr or "?", repo or "?", server, check, run_id)

    if args.dry_run:
        print("=" * 60)
        print("[review body] 只有存在必须修复项才提交 REQUEST_CHANGES\n")
        print(build_review_body(title, hard, check) if hard else "(no review: 无 critical/high)")
        print("=" * 60)
        print("[comment body]\n")
        print(body)
        print("=" * 60)
        print("[lark] %s" % ("会推" if env("LARK_WEBHOOK_URL") else "未配置 LARK_WEBHOOK_URL，跳过"))
        return 0

    if not (pr.isdigit() and repo and "/" in repo and token):
        print("::warning::缺少 REPO/PR/GH_TOKEN，跳过 PR 上的动作（评审结果见 step 日志）")
        return 0

    api = Client(token, api_base(server))
    failures = []
    author = ""
    head_sha = ""

    # 0) 拿作者（用于 @）和 head sha（用于「同一提交不重复发 review」）
    try:
        st, pull = api.call("GET", "/repos/%s/pulls/%s" % (repo, pr))
        if st == 200 and isinstance(pull, dict):
            author = ((pull.get("user") or {}).get("login") or "")
            head_sha = ((pull.get("head") or {}).get("sha") or "")
    except urllib.error.HTTPError as e:
        print("::warning::读 PR 信息失败 HTTP %s（继续，只是少了 @作者 / sha 去重）" % e.code)

    # 0.5) 找出本 bot 还挂着 CHANGES_REQUESTED 的 review
    ours = []
    try:
        st, arr = api.call("GET", "/repos/%s/pulls/%s/reviews?per_page=100" % (repo, pr))
        if st == 200 and isinstance(arr, list):
            for r in arr:
                login = ((r.get("user") or {}).get("login") or "")
                if login.endswith("[bot]") and (r.get("state") or "").upper() == "CHANGES_REQUESTED":
                    ours.append(r)
    except urllib.error.HTTPError as e:
        print("::warning::读 review 列表失败 HTTP %s（继续，可能重复发 review）" % e.code)

    # 1) 有问题 → REQUEST_CHANGES；没问题 → 撤销自己之前的 REQUEST_CHANGES。
    #    绝不发 APPROVE：GITHUB_TOKEN 的 approve 不计入 required approvals，发了等于伪造人工门。
    if hard:
        try:
            same_sha = [r for r in ours if head_sha and r.get("commit_id") == head_sha]
            if same_sha:
                print("▸ 同一提交已有 CHANGES_REQUESTED，不重复发 review（避免刷屏）")
            else:
                st, res = api.call("POST", "/repos/%s/pulls/%s/reviews" % (repo, pr), {
                    "event": "REQUEST_CHANGES",
                    "body": build_review_body(title, hard, check),
                })
                if st in (200, 201):
                    print("▸ 已提交 REQUEST_CHANGES review：%s" % ((res or {}).get("html_url") or ""))
                else:
                    failures.append("REQUEST_CHANGES HTTP %s %s" % (st, res))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print("::warning::没有发 review 的权限（fork PR 只读 token / 未开 pull-requests: write）——已跳过 review")
            else:
                failures.append("REQUEST_CHANGES HTTP %s" % e.code)
    else:
        print("▸ 无 critical/high：不发 review（approve 由人给）")
        # 撤销自己不撤销，「必须修复归零但 review 仍挂着」会让 PR 永远合不了
        for r in ours:
            try:
                st, res = api.call("PUT", "/repos/%s/pulls/%s/reviews/%s/dismissals" % (repo, pr, r.get("id")),
                                   {"message": "必须修复项已归零，%s 撤销本轮的 change request" % check})
                if st == 200:
                    print("▸ 已撤销此前的 CHANGES_REQUESTED（review %s）" % r.get("id"))
                else:
                    failures.append("撤销 review %s HTTP %s %s" % (r.get("id"), st, res))
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    print("::warning::没有撤销 review 的权限——旧的 change request 需要人工 dismiss")
                else:
                    failures.append("撤销 review %s HTTP %s" % (r.get("id"), e.code))

    # 2) 幂等评论
    title, body = build_comment(source, author, findings, hard, soft, pr, repo, server, check, run_id)
    try:
        found, page = None, 1
        while page <= 10 and found is None:
            st, arr = api.call("GET", "/repos/%s/issues/%s/comments?per_page=100&page=%d" % (repo, pr, page))
            if st != 200 or not isinstance(arr, list):
                failures.append("读评论 HTTP %s %s" % (st, arr))
                break
            for c in arr:
                login = ((c.get("user") or {}).get("login") or "")
                if ("<!-- %s -->" % source) in (c.get("body") or "") and login.endswith("[bot]"):
                    found = c
                    break
            if len(arr) < 100:
                break
            page += 1
        if found:
            st, res = api.call("PATCH", "/repos/%s/issues/comments/%s" % (repo, found.get("id")), {"body": body})
            action = "更新"
        else:
            st, res = api.call("POST", "/repos/%s/issues/%s/comments" % (repo, pr), {"body": body})
            action = "新建"
        if st in (200, 201):
            print("▸ 已%s PR #%s 的评审评论：%s" % (action, pr, (res or {}).get("html_url") or ""))
        else:
            failures.append("写评论 HTTP %s %s" % (st, res))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            print("::warning::没有评论写权限——已跳过评论")
        else:
            failures.append("评论 HTTP %s" % e.code)

    # 3) 飞书群
    lark_url = env("LARK_WEBHOOK_URL")
    if lark_url:
        head = "%s｜%s #%s" % (title, repo, pr)
        brief = "\n".join("- %s:%s %s" % (c.get("path") or "?", c.get("start_line") or "?",
                                          one_line(c.get("content"), 120)) for c in hard[:5])
        pr_url = "%s/%s/pull/%s" % (server.rstrip("/"), repo, pr)
        text = "%s\n%s\n%s" % (head, brief or "无必须修复项", pr_url)
        try:
            lark_push(lark_url, env("LARK_SECRET"), text)
            print("▸ 已推飞书群")
        except Exception as e:
            failures.append("飞书推送失败：%s" % e)
    else:
        print("▸ 未配置 LARK_WEBHOOK_URL，跳过飞书")

    if failures:
        for f in failures:
            print("::error::%s" % f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
