#!/usr/bin/env node
/**
 * codereview.js 的离线自测：假 GitHub REST + 假 LLM 跑在子进程里，
 * 插件用 curl 做同步 HTTP（SillyGirl 的 request() 也是同步的，所以这样最接近真实）。
 *
 * 为什么服务器要放子进程：插件用 execFileSync 调 curl，会把父进程的事件循环堵死，
 * 同进程里的 http server 永远没法回包。
 *
 * 用法：node tools/sillygirl/selftest.js
 * 退出码：0 全过；1 有失败。
 */
const fs = require("fs");
const http = require("http");
const path = require("path");
const { execFileSync, spawn } = require("child_process");

const CODE = fs.readFileSync(path.join(__dirname, "codereview.js"), "utf8");
const HEAD = "abc1234567890def";
const PATCH = "@@ -1,3 +1,4 @@\n a\n+b\n c\n d";

// ─────────────────────────────────────────────────────────────
// 子进程：假 GitHub + 假 LLM
// ─────────────────────────────────────────────────────────────
if (process.argv[2] === "--serve") {
  const st = {
    mode: "blocked", mergeable: "clean", mergeStatus: 200, mergeMsg: "ok",
    reviewStatus: 200, reviews: [], merges: [], hits: [], llmCalls: 0
  };

  const gh = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : null;
      const u = req.url.split("?")[0];
      const send = (code, obj) => {
        res.writeHead(code, { "Content-Type": "application/json" });
        res.end(JSON.stringify(obj));
      };

      if (u === "/__ctl") { Object.assign(st, body || {}); return send(200, { ok: true }); }
      if (u === "/__state") {
        return send(200, { reviews: st.reviews, merges: st.merges,
                           hits: st.hits, llmCalls: st.llmCalls, mode: st.mode });
      }

      st.hits.push(req.method + " " + u);
      if (req.method === "GET" && /\/pulls\/\d+$/.test(u)) {
        return send(200, {
          number: 12, state: "open", draft: false, title: "加个导出",
          html_url: "https://github.com/o/r/pull/12",
          head: { sha: HEAD }, base: { ref: "main" },
          changed_files: 1, additions: 1, deletions: 0,
          mergeable: st.mergeable === "null" ? null : st.mergeable !== "dirty",
          mergeable_state: st.mergeable
        });
      }
      if (req.method === "GET" && /\/files$/.test(u)) {
        return send(200, [{ filename: "a.js", status: "modified", additions: 1,
                            deletions: 0, patch: PATCH }]);
      }
      if (req.method === "POST" && /\/reviews$/.test(u)) {
        // 只在带行内评论时 422，模拟「行号越界」——降级重发（不带 comments）应当成功
        if (st.reviewStatus >= 400 && body && body.comments && body.comments.length) {
          return send(st.reviewStatus, { message: "Validation Failed",
                                          errors: [{ resource: "PullRequestReviewComment", field: "line" }] });
        }
        st.reviews.push(body);
        return send(200, { id: 900 + st.reviews.length, state: "COMMENTED" });
      }
      if (req.method === "PUT" && /\/merge$/.test(u)) {
        st.merges.push(body);
        if (st.mergeStatus !== 200) return send(st.mergeStatus, { message: st.mergeMsg });
        return send(200, { merged: true, sha: "merged000",
                           message: "Pull Request successfully merged" });
      }
      return send(404, { message: "not found" });
    });
  });

  const llm = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      st.llmCalls++;
      const out = st.mode === "blocked"
        ? { verdict: "blocked", summary: "有一个 off-by-one",
            comments: [
              { path: "a.js", line: 2, severity: "high", category: "bug", content: "少算一位" },
              { path: "a.js", line: 3, severity: "low", category: "test", content: "建议补测试" }
            ] }
        : { verdict: "pass", summary: "没发现问题", comments: [] };
      // 故意包一层 ```json，测剥壳
      const content = "```json\n" + JSON.stringify(out) + "\n```";
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ choices: [{ message: { content } }] }));
    });
  });

  gh.listen(0, "127.0.0.1", () => {
    llm.listen(0, "127.0.0.1", () => {
      process.stdout.write("READY " + gh.address().port + " " + llm.address().port + "\n");
    });
  });
  return;
}

// ─────────────────────────────────────────────────────────────
// 父进程
// ─────────────────────────────────────────────────────────────
let fails = 0;
function check(name, cond, detail) {
  if (cond) console.log("PASS  " + name);
  else {
    console.log("FAIL  " + name);
    if (detail) console.log("      " + String(detail).slice(0, 700));
    fails++;
  }
}

function call(port, method, p, body) {
  return new Promise((resolve, reject) => {
    const raw = body ? JSON.stringify(body) : "";
    const req = http.request({ host: "127.0.0.1", port: port, path: p, method: method,
                               headers: { "Content-Type": "application/json",
                                          "Content-Length": Buffer.byteLength(raw) } },
      (res) => {
        let d = "";
        res.on("data", (c) => (d += c));
        res.on("end", () => { try { resolve(JSON.parse(d)); } catch (e) { resolve(d); } });
      });
    req.on("error", reject);
    req.end(raw);
  });
}

function requestSync(opts) {
  const args = ["-sS", "-X", opts.method, opts.url, "-w", "\n%{http_code}", "--max-time", "20"];
  const h = opts.headers || {};
  Object.keys(h).forEach((k) => args.push("-H", k + ": " + h[k]));
  if (opts.body) args.push("--data-binary", opts.body);
  const out = execFileSync("curl", args, { encoding: "utf8" });
  const i = out.lastIndexOf("\n");
  const code = parseInt(out.slice(i + 1).trim(), 10);
  let body = out.slice(0, i);
  if (opts.dataType === "json") { try { body = JSON.parse(body); } catch (e) { /* 原样 */ } }
  return { code: code, body: body };
}

function runPlugin(cfg, prNum, mergeArg) {
  const said = [];
  const store = {
    api_base: cfg.api, repo: "o/r", token: cfg.token,
    llm_base: cfg.llm, llm_key: cfg.llmKey, model: "deepseek-reasoner",
    block_on: "critical,high", merge_method: "squash"
  };
  const fn = new Function("request", "sendText", "param", "bucketGet", CODE);
  fn(
    requestSync,
    (t) => said.push(String(t)),
    (n) => (n === 1 ? String(prNum) : (n === 2 ? (mergeArg || "") : "")),
    (main, key) => (key in store ? store[key] : null)
  );
  return said.join("\n");
}

(async () => {
  const child = spawn(process.execPath, [__filename, "--serve"], { stdio: ["ignore", "pipe", "inherit"] });
  const ports = await new Promise((resolve, reject) => {
    let buf = "";
    child.stdout.on("data", (c) => {
      buf += c;
      const m = buf.match(/READY (\d+) (\d+)/);
      if (m) resolve({ gh: +m[1], llm: +m[2] });
    });
    setTimeout(() => reject(new Error("mock 没起来")), 8000);
  });

  const base = { api: "http://127.0.0.1:" + ports.gh, llm: "http://127.0.0.1:" + ports.llm,
                 token: "ghp_x", llmKey: "sk-x" };
  const ctl = (o) => call(ports.gh, "POST", "/__ctl", o);
  const state = () => call(ports.gh, "GET", "/__state");

  // 1 不通过
  let out = runPlugin(base, 12, "");
  let s = await state();
  check("1 模型被调用 1 次", s.llmCalls === 1, s.llmCalls);
  check("1 提交了 REQUEST_CHANGES",
        s.reviews.length === 1 && s.reviews[0].event === "REQUEST_CHANGES",
        JSON.stringify(s.reviews.map((r) => r.event)));
  const r0 = s.reviews[0] || { comments: [] };
  check("1 只把落在改动行的发成 inline",
        r0.comments.length === 1 && r0.comments[0].line === 2, JSON.stringify(r0.comments));
  check("1 定位不到的写进正文（不整批 422）",
        /其他位置发现/.test(r0.body) && /a\.js:3/.test(r0.body), r0.body);
  check("1 commit_id 钉住 head sha", r0.commit_id === HEAD, r0.commit_id);
  check("1 不通过时不合", s.merges.length === 0, s.merges.length);
  check("1 群里报了不通过", /不通过/.test(out), out);

  // 2 通过但不合并
  await ctl({ mode: "pass", reviews: [], merges: [], hits: [], llmCalls: 0 });
  out = runPlugin(base, 12, "");
  s = await state();
  check("2 提交了 APPROVE",
        s.reviews.length === 1 && s.reviews[0].event === "APPROVE",
        JSON.stringify(s.reviews.map((r) => r.event)));
  check("2 没合", s.merges.length === 0, s.merges.length);
  check("2 提示要合就带 merge", /merge/.test(out), out);

  // 3 通过 + merge + clean
  await ctl({ reviews: [], merges: [] });
  out = runPlugin(base, 12, "merge");
  s = await state();
  check("3 调了 merge", s.merges.length === 1, s.merges.length);
  check("3 merge 带 sha 且 squash",
        s.merges[0] && s.merges[0].sha === HEAD && s.merges[0].merge_method === "squash",
        JSON.stringify(s.merges[0]));
  check("3 群里报已合并", /已合并/.test(out), out);

  // 4 mergeable 还是 null
  await ctl({ merges: [], mergeable: "null" });
  out = runPlugin(base, 12, "merge");
  s = await state();
  check("4 mergeable=null 时不合", s.merges.length === 0, s.merges.length);
  check("4 提示稍等", /mergeable=null/.test(out), out);

  // 5 审完 head 变了（409）
  await ctl({ merges: [], mergeable: "clean", mergeStatus: 409,
              mergeMsg: "Head branch was modified. Review and try the merge again." });
  out = runPlugin(base, 12, "merge");
  check("5 409 时不谎报成功", !/已合并/.test(out), out);
  check("5 提示需要重新评审", /重新评审/.test(out), out);

  // 6 有冲突
  await ctl({ merges: [], mergeStatus: 200, mergeable: "dirty" });
  out = runPlugin(base, 12, "merge");
  s = await state();
  check("6 冲突时不合", s.merges.length === 0, s.merges.length);
  check("6 说明是冲突", /冲突/.test(out), out);

  // 7 inline 被 422：降级成只发正文
  await ctl({ mode: "blocked", mergeable: "clean", reviews: [], reviewStatus: 422 });
  out = runPlugin(base, 12, "");
  s = await state();
  check("7 422 后降级重发成功", s.reviews.length === 1 && /降级/.test(s.reviews[0].body || ""),
        JSON.stringify(s.reviews.map((r) => (r.body || "").slice(-80))));
  check("7 没有声称写 review 失败", !/写 review 失败/.test(out), out);
  await ctl({ reviewStatus: 200 });

  // 8 没配 token
  let before = (await state()).hits.length;
  out = runPlugin({ api: base.api, llm: base.llm, token: "", llmKey: "sk-x" }, 12, "");
  s = await state();
  check("8 缺 token 直接拒绝", /没配 token/.test(out), out);
  check("8 缺 token 时零请求", s.hits.length === before, s.hits.length - before);

  console.log("\n结果：" + (fails ? fails + " 条失败" : "全过"));
  child.kill();
  process.exit(fails ? 1 : 0);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
