#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""codereview-dispatch.py 的离线回归：起一个假的 WorkBuddy 接收端，真跑脚本。

覆盖：payload 形状 / Bearer 头 / na 不派发 / 缺 secret 报错 / 缺 sha 报错 /
4xx 不重试 / 5xx 重试一次 / dry-run 不发请求 / 连接失败判红。

用法：python3 tests/codereview-dispatch-test.py
退出码：0 全过；1 有失败。
"""
import http.server
import json
import os
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "scripts", "codereview-dispatch.py")
SHA = "abc1234567890def"

fails = []


def check(name, cond, detail=""):
    if cond:
        print("PASS  %s" % name)
    else:
        print("FAIL  %s" % name)
        if detail:
            print("      %s" % str(detail)[:600])
        fails.append(name)


class State:
    def __init__(self):
        self.hits = []
        self.fail_times = 0      # 前 N 次返回 500
        self.code = 200


def handler(st):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8")
            st.hits.append({"path": self.path,
                            "auth": self.headers.get("Authorization"),
                            "body": json.loads(raw) if raw else None})
            if len(st.hits) <= st.fail_times:
                code = 500
            else:
                code = st.code
            body = json.dumps({"ok": code < 300, "received": len(st.hits)}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return H


def serve(st):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler(st))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/hook" % srv.server_address[1]


BASE_ENV = {
    "REPO": "ClementGu/stock-data-foundation",
    "PR": "42",
    "SHA": SHA,
    "BASE": "feat/infra-skeleton",
    "AUTHOR": "ClementGu",
    "RUN_ID": "9001",
    "SERVER": "https://github.com",
    "VERDICT": "pass",
}


def run(url=None, extra=None, drop=()):
    env = dict(os.environ)
    for k in ("WORKBUDDY_REVIEW_WEBHOOK", "WORKBUDDY_REVIEW_TOKEN"):
        env.pop(k, None)
    env.update(BASE_ENV)
    if url:
        env["WORKBUDDY_REVIEW_WEBHOOK"] = url
    for k in drop:
        env.pop(k, None)
    env.update(extra or {})
    p = subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


# 1 正常派发
st = State()
srv, url = serve(st)
rc, out = run(url)
check("1 正常派发退出码 0", rc == 0, out)
check("1 收到了 1 次请求", len(st.hits) == 1, st.hits)
if st.hits:
    b = st.hits[0]["body"] or {}
    check("1 payload 带 event=ocr_passed", b.get("event") == "ocr_passed", b)
    check("1 payload 带 repo/pr/sha",
          b.get("repo") == "ClementGu/stock-data-foundation"
          and b.get("pr") == 42 and b.get("sha") == SHA, b)
    check("1 run_url 拼对",
          b.get("run_url") == "https://github.com/ClementGu/stock-data-foundation/actions/runs/9001", b)
    check("1 gate.check 逐字为 ocr 质量门禁",
          (b.get("gate") or {}).get("check") == "ocr 质量门禁", b)
    check("1 没配 token 时不带 Authorization", st.hits[0]["auth"] is None, st.hits[0]["auth"])
srv.shutdown()

# 2 带 token
st = State()
srv, url = serve(st)
rc, out = run(url, {"WORKBUDDY_REVIEW_TOKEN": "s3cr3t"})
check("2 配了 token 时带 Bearer", rc == 0 and st.hits and st.hits[0]["auth"] == "Bearer s3cr3t",
      out + str(st.hits))
srv.shutdown()

# 3 verdict=na 不派发
st = State()
srv, url = serve(st)
rc, out = run(url, {"VERDICT": "na"})
check("3 na 退出码 0 且零请求", rc == 0 and len(st.hits) == 0, out + str(st.hits))
srv.shutdown()

# 4 缺 secret 直接报错
st = State()
srv, url = serve(st)
rc, out = run(None)
check("4 缺 secret 判红且点名变量", rc == 1 and "WORKBUDDY_REVIEW_WEBHOOK" in out, out)
check("4 缺 secret 时零请求", len(st.hits) == 0, st.hits)
srv.shutdown()

# 5 缺 sha 不发请求
st = State()
srv, url = serve(st)
rc, out = run(url, drop=("SHA",))
check("5 缺 sha 判红且零请求",
      rc == 1 and len(st.hits) == 0 and "sha" in out.lower(), out + str(st.hits))
srv.shutdown()

# 6 4xx 不重试
st = State()
st.code = 400
srv, url = serve(st)
rc, out = run(url)
check("6 4xx 判红", rc == 1, out)
check("6 4xx 只请求 1 次（不重试）", len(st.hits) == 1, len(st.hits))
srv.shutdown()

# 7 5xx 重试一次后成功
st = State()
st.fail_times = 1
srv, url = serve(st)
rc, out = run(url)
check("7 5xx 重试后成功", rc == 0, out)
check("7 共请求 2 次", len(st.hits) == 2, len(st.hits))
srv.shutdown()

# 8 dry-run 不发请求
st = State()
srv, url = serve(st)
env = dict(os.environ, **BASE_ENV)
env["WORKBUDDY_REVIEW_WEBHOOK"] = url
p = subprocess.run([sys.executable, SCRIPT, "--dry-run"], capture_output=True, text=True, env=env)
check("8 dry-run 退出码 0 且零请求", p.returncode == 0 and len(st.hits) == 0,
      p.stdout + p.stderr + str(st.hits))
check("8 dry-run 打印了 payload", SHA in p.stdout, p.stdout)
srv.shutdown()

# 9 连接失败判红
rc, out = run("http://127.0.0.1:9/hook")
check("9 连不上判红", rc == 1, out)

print("\n结果：%s" % ("全过" if not fails else "%d 条失败：%s" % (len(fails), " / ".join(fails))))
sys.exit(1 if fails else 0)
