#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pr-feedback.py 的离线回归：起一个假的 GitHub REST + 假飞书 webhook，真跑脚本。

覆盖：REQUEST_CHANGES 提交 / 同 sha 不重复发 / 归零后撤销 change request /
评论幂等 PATCH / @作者 / 通过时绝不 APPROVE / 403 只告警 / 飞书加签 /
dry-run 不发任何请求。

用法：python3 tests/pr-feedback-test.py
退出码：0 全过；1 有失败。
"""
import base64
import hashlib
import hmac
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "scripts", "pr-feedback.py")
HEAD_SHA = "abc1234567890"


class State:
    def __init__(self):
        self.comments = []
        self.reviews = []
        self.dismissed = []
        self.forbid = False
        self.calls = []
        self.lark = []
        self.next_id = 500


def handler(st):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, obj):
            raw = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode()) if n else {}

        def do_GET(self):
            st.calls.append(("GET", self.path))
            if st.forbid:
                return self._json(403, {"message": "Resource not accessible by integration"})
            p = self.path.split("?")[0]
            if "/pulls/" in p and p.rstrip("/").endswith("/reviews"):
                return self._json(200, st.reviews)
            if "/pulls/" in p:
                return self._json(200, {"number": 7, "user": {"login": "dev-user"},
                                        "head": {"sha": HEAD_SHA}})
            if "/comments" in p:
                return self._json(200, st.comments)
            return self._json(404, {"message": "not found"})

        def do_POST(self):
            st.calls.append(("POST", self.path))
            if st.forbid:
                return self._json(403, {"message": "Resource not accessible by integration"})
            body = self._body()
            if self.path.startswith("/lark"):
                st.lark.append(body)
                # 飞书加签校验
                if body.get("timestamp") and body.get("sign"):
                    expect = base64.b64encode(hmac.new(
                        ("%s\n%s" % (body["timestamp"], "s3cret")).encode(),
                        digestmod=hashlib.sha256).digest()).decode()
                    if body["sign"] != expect:
                        return self._json(200, {"code": 19021, "msg": "sign match fail"})
                return self._json(200, {"code": 0, "msg": "success"})
            if self.path.rstrip("/").endswith("/reviews"):
                st.next_id += 1
                r = {"id": st.next_id, "state": "CHANGES_REQUESTED", "commit_id": HEAD_SHA,
                     "body": body.get("body", ""), "user": {"login": "github-actions[bot]"},
                     "html_url": "https://example/review/%d" % st.next_id,
                     "_event": body.get("event")}
                st.reviews.append(r)
                return self._json(201, r)
            st.next_id += 1
            c = {"id": st.next_id, "body": body.get("body", ""),
                 "user": {"login": "github-actions[bot]"},
                 "html_url": "https://example/comment/%d" % st.next_id}
            st.comments.append(c)
            return self._json(201, c)

        def do_PATCH(self):
            st.calls.append(("PATCH", self.path))
            if st.forbid:
                return self._json(403, {"message": "Resource not accessible by integration"})
            body = self._body()
            cid = int(self.path.rstrip("/").split("/")[-1])
            for c in st.comments:
                if c["id"] == cid:
                    c["body"] = body.get("body", "")
                    return self._json(200, c)
            return self._json(404, {"message": "not found"})

        def do_PUT(self):
            st.calls.append(("PUT", self.path))
            if st.forbid:
                return self._json(403, {"message": "Resource not accessible by integration"})
            rid = int(self.path.split("/reviews/")[1].split("/")[0])
            st.dismissed.append(rid)
            for r in st.reviews:
                if r["id"] == rid:
                    r["state"] = "DISMISSED"
            return self._json(200, {"id": rid, "state": "DISMISSED"})
    return H


def serve(st):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler(st))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, cond))
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <<< " + str(detail)[:400]))


def findings_file(root, rows, verdict=None, sha=HEAD_SHA):
    p = os.path.join(root, "findings.json")
    data = {"source": "codereview", "sha": sha, "comments": rows}
    if verdict:
        data["verdict"] = verdict
    with io.open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    return p


def run(port, findings, lark=False, secret=None, dry=False, pr="7"):
    env = dict(os.environ)
    env.update({"GH_TOKEN": "t0ken", "REPO": "owner/repo", "PR": pr,
                "SERVER": "http://127.0.0.1:%d" % port, "RUN_ID": "45990000123"})
    env.pop("LARK_WEBHOOK_URL", None)
    env.pop("LARK_SECRET", None)
    if lark:
        env["LARK_WEBHOOK_URL"] = "http://127.0.0.1:%d/lark" % port
    if secret:
        env["LARK_SECRET"] = secret
    cmd = [sys.executable, SCRIPT, "--findings", findings]
    if dry:
        cmd.append("--dry-run")
    p = subprocess.run(cmd, env=env, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


HARD = [
    {"path": "src/core/client.py", "start_line": 42, "severity": "critical",
     "category": "security", "content": "API key 硬编码\n第二行"},
    {"path": "scripts/gate.sh", "start_line": 118, "severity": "high",
     "category": "correctness", "content": "tee 异步"},
    {"path": "src/x.py", "start_line": 3, "severity": "medium",
     "category": "style", "content": "命名"},
]

# ── 1. 有问题：REQUEST_CHANGES + 评论 @作者 + 飞书（带加签）
st = State()
port = serve(st)
root = tempfile.mkdtemp()
f = findings_file(root, HARD)
rc, out = run(port, f, lark=True, secret="s3cret")
check("1 退出码 0", rc == 0, out)
reviews = [r for r in st.reviews if r.get("_event") == "REQUEST_CHANGES"]
check("1 提交了 REQUEST_CHANGES", len(reviews) == 1, st.calls)
check("1 review 正文含文件行号", any("src/core/client.py:42" in r["body"] for r in reviews), reviews)
body = st.comments[0]["body"] if st.comments else ""
check("1 评论 @ 到作者", "@dev-user" in body, body[:200])
check("1 评论带 source 标记", body.startswith("<!-- codereview -->"), body[:80])
hard_sec = body.split("### 必须修复")[1].split("<details>")[0]
check("1 只把 critical/high 列为必须修复",
      "**2** 条" in body and "src/x.py" not in hard_sec
      and "src/x.py" in body.split("<details>")[1], body)
check("1 内容换行被压平", "第二行" in body and "\n第二行" not in body)
check("1 飞书推了 1 条且签名正确", len(st.lark) == 1 and "sign" in st.lark[0], st.lark)
check("1 飞书消息带 PR 链接", "pull/7" in json.dumps(st.lark, ensure_ascii=False), st.lark)

# ── 2. 同 sha 重跑：不重复发 review，评论走 PATCH
before = len(st.reviews)
rc, out = run(port, f, lark=True, secret="s3cret")
tail = st.calls[-(len(st.calls) - 6):]
check("2 同 sha 不重复发 review", len(st.reviews) == before, st.reviews)
check("2 评论走 PATCH 不新增",
      len(st.comments) == 1 and any(c[0] == "PATCH" for c in tail)
      and not any(c[0] == "POST" and c[1].rstrip("/").endswith("/comments") for c in tail), tail)

# ── 3. 归零：撤销 change request + 评论转「已通过」，且绝不 APPROVE
f2 = findings_file(root, [{"path": "a.py", "start_line": 1, "severity": "low",
                           "category": "style", "content": "小事"}], verdict="pass")
rc, out = run(port, f2)
check("3 归零后撤销 change request", rc == 0 and len(st.dismissed) == 1, (st.dismissed, out))
check("3 从未发过 APPROVE", all(r.get("_event") != "APPROVE" for r in st.reviews), st.reviews)
b3 = st.comments[0]["body"]
check("3 评论转为已通过", "已通过 ✅" in b3 and "待修改" not in b3.split("\n")[1], b3[:200])
check("3 已通过时说明 approve 由人给", "approve 不在这里给" in b3, b3[-300:])

# ── 4. 换 sha（新 push）：重新发 REQUEST_CHANGES
st.reviews = [dict(r, state="DISMISSED") for r in st.reviews]
f4 = findings_file(root, HARD, sha="newsha999")
rc, out = run(port, f4)
check("4 新提交重新发 REQUEST_CHANGES", any(r.get("_event") == "REQUEST_CHANGES" and r["commit_id"] == HEAD_SHA
                                            for r in st.reviews), st.reviews)

# ── 5. 403：只告警退出 0
st5 = State()
st5.forbid = True
port5 = serve(st5)
f5 = findings_file(tempfile.mkdtemp(), HARD)
rc, out = run(port5, f5)
check("5 无权限只告警不判红", rc == 0 and "::warning::" in out and "只读" in out, out[:400])

# ── 6. dry-run：一个请求都不发
st6 = State()
port6 = serve(st6)
rc, out = run(port6, findings_file(tempfile.mkdtemp(), HARD), dry=True)
check("6 dry-run 不发请求", rc == 0 and len(st6.calls) == 0, st6.calls)
check("6 dry-run 打印 review body", "[review body]" in out and "REQUEST_CHANGES" in out, out[:200])

# ── 7. findings 读不到 → 明确报错
rc, out = run(port6, "/nonexistent/findings.json")
check("7 缺 findings 时退出码 1 并报错", rc == 1 and "::error::" in out, out[:200])

ok = sum(1 for _, c in RESULTS if c)
print("\n结果：%d/%d 通过" % (ok, len(RESULTS)))
sys.exit(0 if ok == len(RESULTS) else 1)
