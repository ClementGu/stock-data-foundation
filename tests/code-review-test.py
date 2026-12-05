#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""code-review.py 的离线回归：假 GitHub REST + 假 LLM，真跑 CLI。

覆盖：REQUEST_CHANGES / COMMENT / 行内只发在改动行 / 定位不到挪正文 /
422 降级 / mergeable=null 不合 / 409 不当成功 / 冲突不合 / 同 sha 不重发 /
bot 自己的 PR 不审 / 缺 token 报错 / 全二进制跳过。

用法：python3 tests/code-review-test.py
退出码：0 全过；1 有失败。
"""
import http.server
import json
import os
import subprocess
import sys
import threading
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "scripts", "code-review.py")
HEAD = "abc1234567890def"
PATCH = "@@ -1,3 +1,4 @@\n a\n+b\n c\n d"

fails = []


def check(name, cond, detail=""):
    if cond:
        print("PASS  %s" % name)
    else:
        print("FAIL  %s" % name)
        if detail:
            print("      %s" % str(detail)[:700])
        fails.append(name)


class St:
    def __init__(self):
        self.mode = "blocked"
        self.mergeable = True
        self.mergeable_state = "clean"
        self.merge_status = 200
        self.merge_msg = "ok"
        self.review_status = 200          # 只在带 comments 时生效
        self.existing = []                # 已有 reviews
        self.reviews = []
        self.merges = []
        self.graphql = []
        self.hits = []
        self.llm_calls = 0
        self.author = "ClementGu"
        self.files = None


st = St()


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path
        st.hits.append("GET " + p)
        if p == "/user":
            return self._send(200, {"login": "sillygirl-bot"})
        if "/pulls/12/reviews" in p:
            return self._send(200, st.existing)
        if p.endswith("/files"):
            files = st.files if st.files is not None else [
                {"filename": "a.js", "additions": 1, "deletions": 0, "patch": PATCH}]
            return self._send(200, files)
        if p.endswith("/pulls/12"):
            return self._send(200, {
                "number": 12, "state": "open", "draft": False, "title": "加个导出",
                "node_id": "PR_node_12",
                "html_url": "https://github.com/o/r/pull/12",
                "user": {"login": st.author},
                "head": {"sha": HEAD}, "base": {"ref": "main"},
                "changed_files": 1, "additions": 1, "deletions": 0,
                "mergeable": None if st.mergeable is None else (
                    st.mergeable_state != "dirty"),
                "mergeable_state": st.mergeable_state,
            })
        return self._send(404, {"message": "not found"})

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode()) if n else {}
        st.hits.append("POST " + p)

        if p == "/chat/completions":
            st.llm_calls += 1
            out = ({"verdict": "blocked", "summary": "有一个 off-by-one",
                    "comments": [
                        {"path": "a.js", "line": 2, "severity": "high",
                         "category": "bug", "content": "少算一位"},
                        {"path": "a.js", "line": 99, "severity": "low",
                         "category": "test", "content": "建议补测试"},   # hunk 之外
                    ]} if st.mode == "blocked"
                   else {"verdict": "pass", "summary": "没发现问题", "comments": []})
            content = "```json\n" + json.dumps(out) + "\n```"
            return self._send(200, {"choices": [{"message": {"content": content}}]})

        if p == "/graphql":
            st.graphql.append(body)
            return self._send(200, {"data": {"enablePullRequestAutoMerge": {
                "pullRequest": {"number": 12, "merged": False}}}})

        if p.endswith("/reviews"):
            if st.review_status >= 400 and body.get("comments"):
                return self._send(st.review_status, {
                    "message": "Validation Failed",
                    "errors": [{"resource": "PullRequestReviewComment", "field": "line"}]})
            st.reviews.append(body)
            return self._send(200, {"id": 900 + len(st.reviews)})

        return self._send(404, {"message": "not found"})

    def do_PUT(self):
        p = urllib.parse.urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode()) if n else {}
        st.hits.append("PUT " + p)
        if p.endswith("/merge"):
            st.merges.append(body)
            if st.merge_status != 200:
                return self._send(st.merge_status, {"message": st.merge_msg})
            return self._send(200, {"merged": True, "sha": "merged000",
                                    "message": "Pull Request successfully merged"})
        return self._send(404, {"message": "not found"})


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]
BASE = "http://127.0.0.1:%d" % PORT


def run(extra=None, args=None, drop=()):
    e = dict(os.environ)
    for k in ("GH_TOKEN", "REPO", "LLM_KEY", "AUTO_MERGE", "MODEL", "API_BASE",
              "LLM_BASE", "BLOCK_SEVERITIES", "MERGE_METHOD",
              "MERGE_WAIT", "MERGE_INTERVAL"):
        e.pop(k, None)
    e.update({"GH_TOKEN": "ghp_x", "REPO": "o/r", "LLM_KEY": "sk-x",
              "API_BASE": BASE, "LLM_BASE": BASE, "MODEL": "deepseek-chat"})
    for k in drop:
        e.pop(k, None)
    # 等待压到 0：否则每个「不该合」的场景都要真睡 90 秒
    e.update({"MERGE_WAIT": "0", "MERGE_INTERVAL": "0"})
    e.update(extra or {})
    p = subprocess.run([sys.executable, SCRIPT] + (args or ["--pr", "12"]),
                       capture_output=True, text=True, env=e)
    return p.returncode, (p.stdout + p.stderr)


def reset():
    global st
    st = St()


# 1 不通过
reset()
rc, out = run()
check("1 退出码 0（不通过不是错误）", rc == 0, out)
check("1 模型被调用 1 次", st.llm_calls == 1, st.llm_calls)
check("1 提交 REQUEST_CHANGES", len(st.reviews) == 1 and st.reviews[0]["event"] == "REQUEST_CHANGES",
      st.reviews)
r0 = st.reviews[0] if st.reviews else {}
check("1 行内只发落在改动行的那条",
      len(r0.get("comments", [])) == 1 and r0["comments"][0]["line"] == 2,
      r0.get("comments"))
check("1 定位不到的写进正文", "其他位置发现" in r0.get("body", "") and "a.js:99" in r0.get("body", ""),
      r0.get("body", "")[:400])
check("1 commit_id 钉住 head", r0.get("commit_id") == HEAD, r0.get("commit_id"))
check("1 不通过不合并", st.merges == [], st.merges)

# 2 通过不合并
reset()
st.mode = "pass"
rc, out = run()
check("2 提交 COMMENT", len(st.reviews) == 1 and st.reviews[0]["event"] == "COMMENT", st.reviews)
check("2 没合", st.merges == [], st.merges)
check("2 说明需 AUTO_MERGE", "AUTO_MERGE" in out, out)
check("2 说清 approve 留给 workbuddy", "workbuddy" in out, out)

# 3 通过 + 已有 APPROVED review + 合并
reset()
st.mode = "pass"
st.existing = [{"user": {"login": "workbuddy"}, "commit_id": HEAD, "state": "APPROVED"}]
rc, out = run({"AUTO_MERGE": "1"})
check("3 调了 merge", len(st.merges) == 1, st.merges)
check("3 merge 带 sha 且 squash",
      st.merges and st.merges[0].get("sha") == HEAD and st.merges[0].get("merge_method") == "squash",
      st.merges)
check("3 报已合并", "已合并" in out, out)

# 3b 通过 + 无 approved review + 不合并
reset()
st.mode = "pass"
rc, out = run({"AUTO_MERGE": "1"})
check("3b 没有 approved review 不合", st.merges == [], st.merges)
check("3b 说清 approve 留给 workbuddy", "workbuddy" in out, out)

# 4 mergeable=null
reset()
st.mode = "pass"
st.existing = [{"user": {"login": "workbuddy"}, "commit_id": HEAD, "state": "APPROVED"}]
st.mergeable = None
st.mergeable_state = "unknown"
rc, out = run({"AUTO_MERGE": "1"})
check("4 mergeable=null 时不合", st.merges == [], st.merges)
check("4 提示 null", "null" in out, out)

# 5 409 head 变了
reset()
st.mode = "pass"
st.existing = [{"user": {"login": "workbuddy"}, "commit_id": HEAD, "state": "APPROVED"}]
st.merge_status = 409
st.merge_msg = "Head branch was modified. Review and try the merge again."
rc, out = run({"AUTO_MERGE": "1"})
check("5 409 不谎报成功", "已合并" not in out, out)
check("5 要求重审", "重审" in out or "head 变了" in out, out)

# 6 有冲突
reset()
st.mode = "pass"
st.existing = [{"user": {"login": "workbuddy"}, "commit_id": HEAD, "state": "APPROVED"}]
st.mergeable_state = "dirty"
rc, out = run({"AUTO_MERGE": "1"})
check("6 冲突不合", st.merges == [], st.merges)
check("6 指出 dirty", "dirty" in out, out)

# 6b 本 job 自己在跑 → unstable：不在本 job 里合，交给 follow-up workflow
reset()
st.mode = "pass"
st.existing = [{"user": {"login": "workbuddy"}, "commit_id": HEAD, "state": "APPROVED"}]
st.mergeable_state = "unstable"
rc, out = run({"AUTO_MERGE": "1"})
check("6b unstable 不硬合", st.merges == [], st.merges)
check("6b 不调 GraphQL（那条路会被 GitHub 拒）", st.graphql == [], st.graphql)
check("6b 指出交给 follow-up", "follow-up" in out, out)
check("6b 说清原因", "unstable" in out, out)

# 7 422 降级
reset()
st.review_status = 422
rc, out = run()
check("7 422 后降级重发成功", len(st.reviews) == 1 and "降级" in st.reviews[0].get("body", ""),
      st.reviews)
check("7 没判红", rc == 0 and "::error::" not in out, out)

# 8 缺 GH_TOKEN
reset()
rc, out = run(drop=("GH_TOKEN",))
check("8 缺 token 退出 1", rc == 1, out)
check("8 说清是 PAT 不是 GITHUB_TOKEN", "PAT" in out and "required approvals" in out, out)
check("8 缺 token 零请求", st.hits == [], st.hits)

# 9 同 sha 已审过
reset()
st.existing = [{"user": {"login": "sillygirl-bot"}, "commit_id": HEAD, "state": "APPROVED"}]
rc, out = run()
check("9 同 sha 跳过", rc == 0 and st.reviews == [], out)
check("9 说清了跳过原因", "跳过" in out, out)

# 10 bot 自己的 PR
reset()
st.author = "sillygirl-bot"
rc, out = run()
check("10 自己的 PR 不审", rc == 0 and st.reviews == [], out)

# 11 全是二进制
reset()
st.files = [{"filename": "a.png", "additions": 0, "deletions": 0, "patch": None}]
rc, out = run()
check("11 无文本 diff 跳过", rc == 0 and st.llm_calls == 0, out)

# 12 dry-run（blocked → REQUEST_CHANGES）
reset()
rc, out = run({"GH_TOKEN": "ghp_x"}, args=["--pr", "12", "--dry-run"])
check("12 dry-run 不发 review", rc == 0 and st.reviews == [], st.reviews)
check("12 dry-run 打印了结论", "dry-run" in out, out)
check("12 dry-run 提交 REQUEST_CHANGES", "REQUEST_CHANGES" in out, out)

# 12b dry-run（通过 → COMMENT）
reset()
st.mode = "pass"
rc, out = run({"GH_TOKEN": "ghp_x"}, args=["--pr", "12", "--dry-run"])
check("12b dry-run 不发 review", rc == 0 and st.reviews == [], st.reviews)
check("12b dry-run 提交 COMMENT 而非 APPROVE", "COMMENT" in out and "APPROVE" not in out, out)

srv.shutdown()
print("\n结果：%s" % ("全过" if not fails else "%d 条失败：%s" % (len(fails), " / ".join(fails))))
sys.exit(1 if fails else 0)
