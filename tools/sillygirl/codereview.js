// [rule: ^评审\s*#?(\d+)\s*(merge)?$]
// [rule: ^review\s*#?(\d+)\s*(merge)?$]
// [admin: true]
// [priority: 50]
//
// SillyGirl 插件：用 SillyGirl-bot 自己的身份审 PR，不通过就 REQUEST_CHANGES，
// 通过就 APPROVE；带 merge 参数且全绿时直接合并。
//
// 用法（在群里/私聊对着机器人发）：
//   评审 12            → 审 #12，通过则 approve，不合并
//   评审 12 merge      → 审 #12，通过且可合并时直接合
//
// 配置（用管理员给机器人发 set 即可，不用改代码）：
//   set codereview token ghp_xxx          必填。SillyGirl-bot 自己的 PAT（fine-grained：
//                                         Pull requests RW / Contents R / Checks R）
//   set codereview repo  owner/name       默认 ClementGu/stock-data-foundation
//   set codereview llm_key  sk-xxx        必填。DeepSeek / GLM 的 key
//   set codereview llm_base https://api.deepseek.com
//   set codereview model    deepseek-reasoner
//   set codereview block_on critical,high 到什么级别就拦
//   set codereview merge_method squash    squash | merge | rebase
//
// 两个身份约束（踩过一次就懂）：
//   1) approve 必须由这个 PAT 的主人发，且该账号在仓库里有 write。
//      用 GITHUB_TOKEN 发的 approve 不计入 required approvals。
//   2) 不要再用另一个身份发 REQUEST_CHANGES——跨身份的 changes requested 会把
//      自己这条 approve 挡在外面，PR 永远合不了。

(function () {
  var CFG = {
    api: bucketGet("codereview", "api_base") || "https://api.github.com",
    repo: bucketGet("codereview", "repo") || "ClementGu/stock-data-foundation",
    token: bucketGet("codereview", "token") || "",
    llm: bucketGet("codereview", "llm_base") || "https://api.deepseek.com",
    llmKey: bucketGet("codereview", "llm_key") || "",
    model: bucketGet("codereview", "model") || "deepseek-reasoner",
    blockOn: (bucketGet("codereview", "block_on") || "critical,high").split(","),
    mergeMethod: bucketGet("codereview", "merge_method") || "squash",
    maxChars: 60000,
    maxInline: 10
  };

  // ── 运行时适配 ───────────────────────────────────────────────
  // 不同 SillyGirl 版本的 request() 返回形状不同：多数直接返回 body（dataType=json 时
  // 已解析），有的返回 {code, body}。这里统一成 {code, body}，两种都能吃。
  function req(opts) {
    var r = request(opts);
    if (r && typeof r === "object" && typeof r.code === "number" && "body" in r) {
      return { code: r.code, body: r.body };
    }
    return { code: 0, body: r };
  }

  function gh(method, path, body) {
    var o = {
      url: CFG.api + path,
      method: method,
      headers: {
        "Authorization": "Bearer " + CFG.token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sillygirl-codereview"
      },
      dataType: "json"
    };
    if (body) {
      o.body = JSON.stringify(body);
      o.headers["Content-Type"] = "application/json";
    }
    var r = req(o);
    var b = r.body;
    // 拿不到状态码时按 GitHub 的错误信封判：错误一定有 message，且没有正常对象该有的字段。
    var bad = r.code >= 400 || (b && typeof b === "object" && b.message && !b.id &&
      !b.number && !b.merged && !b.sha);
    return { ok: !bad, code: r.code, body: b, raw: typeof b === "string" ? b.slice(0, 300) : "" };
  }

  function say(t) { sendText(String(t)); }
  function die(t) { say("❌ " + t); }

  // ── diff 解析：算出「新增行的行号集合」────────────────────────
  // 关键：inline comment 的 line 必须落在 diff 的变更行上，否则 GitHub 整批 422，
  // 一条都发不出去。落不进去的改发到 review 正文里。
  function addedLines(patch) {
    var out = {}, n = 0, seen = false;
    var lines = String(patch || "").split("\n");
    for (var i = 0; i < lines.length; i++) {
      var l = lines[i];
      if (l.indexOf("@@") === 0) {
        var m = l.match(/\+(\d+)/);
        n = m ? parseInt(m[1], 10) : 0;
        seen = true;
        continue;
      }
      if (!seen) continue;                       // "+++" 文件头不算
      if (l.charAt(0) === "+") { out[n] = 1; n++; }
      else if (l.charAt(0) === "-") { /* 删除行不占新行号 */ }
      else if (l.charAt(0) === "\\") { /* \ No newline */ }
      else { n++; }
    }
    return out;
  }

  function collectDiff(files) {
    var blocks = [], used = 0, truncated = 0, skipped = 0;
    for (var i = 0; i < files.length; i++) {
      var f = files[i];
      if (!f.patch) { skipped++; continue; }     // 二进制 / 只改名
      var block = "### " + f.filename + " (+" + f.additions + "/-" + f.deletions + ")\n" + f.patch;
      if (used + block.length > CFG.maxChars) { truncated = files.length - i; break; }
      blocks.push(block);
      used += block.length;
    }
    return { text: blocks.join("\n\n"), truncated: truncated, skipped: skipped };
  }

  // ── 模型评审 ─────────────────────────────────────────────────
  var SYS = [
    "你是严格的代码评审者，只报真实缺陷：逻辑错误、边界条件、并发/竞态、资源泄漏、",
    "安全漏洞、契约破坏（改签名/改语义/改默认值）、错误处理缺失、性能陷阱。",
    "不报风格、命名、注释、格式。没把握就不报，不要为了凑数编问题。",
    "只输出一个 JSON 对象，不要 markdown 代码块，不要解释文字：",
    '{"verdict":"pass|blocked","summary":"一句话结论",',
    '"comments":[{"path":"相对路径","line":123,"severity":"critical|high|medium|low",',
    '"category":"bug|security|contract|perf|test","content":"问题与修法，两句以内"}]}',
    "line 必须是改动后文件里的行号；最多 8 条；没有问题时 comments 为空数组。"
  ].join("");

  function review(pr, diff) {
    var user = "仓库：" + CFG.repo + "\nPR #" + pr.number + "：" + pr.title +
      "\n改动：" + pr.changed_files + " 个文件 +" + pr.additions + "/-" + pr.deletions +
      "\n\n只给了 diff，跨文件影响请基于你看到的上下文判断，不确定就不要报。\n\n" +
      diff.text + (diff.truncated ? "\n\n[还有 " + diff.truncated + " 个文件因长度被截断，未提供]" : "");

    var r = req({
      url: CFG.llm + "/chat/completions",
      method: "POST",
      headers: { "Authorization": "Bearer " + CFG.llmKey, "Content-Type": "application/json" },
      body: JSON.stringify({
        model: CFG.model,
        temperature: 0,
        response_format: { type: "json_object" },
        messages: [{ role: "system", content: SYS }, { role: "user", content: user }]
      }),
      dataType: "json"
    });

    var body = r.body;
    var txt = body && body.choices && body.choices[0] && body.choices[0].message
      ? body.choices[0].message.content : "";
    if (!txt) {
      var hint = body && body.error ? (body.error.message || JSON.stringify(body.error)) : "空响应";
      throw new Error("模型调用失败：" + hint);
    }
    txt = String(txt).replace(/^\s*```(?:json)?/i, "").replace(/```\s*$/, "").trim();
    var out;
    try { out = JSON.parse(txt); } catch (e) {
      throw new Error("模型没吐合法 JSON：" + txt.slice(0, 160));
    }
    out.comments = out.comments || [];
    return out;
  }

  // ── 主流程 ───────────────────────────────────────────────────
  var num = parseInt(param(1), 10);
  var wantMerge = !!param(2);

  if (!CFG.token) { return die("没配 token：发 `set codereview token ghp_xxx` 再来"); }
  if (!CFG.llmKey) { return die("没配 llm_key：发 `set codereview llm_key sk-xxx` 再来"); }
  if (!num) { return die("用法：评审 12   /   评审 12 merge"); }

  say("🔍 开始评审 #" + num + "（" + CFG.model + "）");

  var got = gh("GET", "/repos/" + CFG.repo + "/pulls/" + num);
  if (!got.ok || !got.body || !got.body.number) {
    return die("读 PR 失败：" + (got.raw || (got.body && got.body.message) || ("code=" + got.code)));
  }
  var pr = got.body;
  var headSha = pr.head.sha;

  if (pr.state !== "open") { return die("PR #" + num + " 状态是 " + pr.state + "，不审"); }
  if (pr.draft) { return die("PR #" + num + " 还是草稿，先转正式再审"); }

  // 取变更文件（最多 3 页 × 100）
  var files = [], page = 1;
  while (page <= 3) {
    var r = gh("GET", "/repos/" + CFG.repo + "/pulls/" + num + "/files?per_page=100&page=" + page);
    if (!r.ok || !r.body || !r.body.length) break;
    files = files.concat(r.body);
    if (r.body.length < 100) break;
    page++;
  }
  if (!files.length) { return die("没取到变更文件（PR 可能全是二进制或改动被移出）"); }

  var diff = collectDiff(files);
  if (!diff.text) { return die("没有文本 diff 可审（全是二进制/重命名）"); }

  var res;
  try { res = review(pr, diff); } catch (e) { return die(e.message); }

  // 分拣：能定位到新增行的发 inline，其余进正文（避免整批 422）
  var lineMap = {}, byFile = {};
  for (var i = 0; i < files.length; i++) {
    byFile[files[i].filename] = addedLines(files[i].patch);
  }
  var inline = [], loose = [], blocking = 0;
  var isBlock = function (sev) { return CFG.blockOn.indexOf(String(sev)) >= 0; };
  for (var j = 0; j < res.comments.length; j++) {
    var c = res.comments[j];
    if (isBlock(c.severity)) blocking++;
    var map = byFile[c.path];
    var inDiff = !!(map && c.line && map[c.line]);
    if (inDiff && inline.length < CFG.maxInline) {
      inline.push({
        path: c.path, line: c.line, side: "RIGHT",
        body: "**[" + c.severity + "/" + (c.category || "issue") + "]** " + c.content
      });
    } else {
      loose.push("- `" + c.path + (c.line ? ":" + c.line : "") + "` [" + c.severity + "] " + c.content);
    }
  }

  var verdict = blocking > 0 ? "blocked" : "pass";
  var event = verdict === "blocked" ? "REQUEST_CHANGES" : "APPROVE";

  var head = "## CodeReview · SillyGirl-bot\n\n" +
    "**结论**：" + (verdict === "blocked" ? "不通过（" + blocking + " 条必须修复）" : "通过") +
    "　`" + headSha.slice(0, 7) + "` · " + files.length + " 个文件 · " + CFG.model + "\n\n" +
    (res.summary ? "> " + res.summary + "\n\n" : "") +
    (verdict === "blocked" ? "修完直接 push，我会自动再审一次（同一 sha 不重复发）。\n\n" : "") +
    "`" + pr.html_url + "`";

  var body = head;
  if (loose.length) {
    body += "\n\n### 其他位置发现（无法定位到改动行，未发行内）\n" + loose.join("\n");
  }

  var rv = gh("POST", "/repos/" + CFG.repo + "/pulls/" + num + "/reviews", {
    commit_id: headSha,
    event: event,
    body: body,
    comments: inline
  });

  if (!rv.ok) {
    // inline 被 422（行号越界等）时降级成只发正文，别一条都留不下
    var msg = (rv.body && rv.body.message) || rv.raw || ("code=" + rv.code);
    var rv2 = gh("POST", "/repos/" + CFG.repo + "/pulls/" + num + "/reviews", {
      commit_id: headSha, event: event,
      body: body + "\n\n_(行内评论提交失败已降级：" + msg + ")_"
    });
    if (!rv2.ok) {
      return die("写 review 失败：" + ((rv2.body && rv2.body.message) || rv2.raw || ("code=" + rv2.code)));
    }
  }

  if (verdict === "blocked") {
    return say("❌ #" + num + " 不通过：" + blocking + " 条必须修复，已 REQUEST_CHANGES（" +
      inline.length + " 条行内 + " + loose.length + " 条正文）。");
  }

  if (!wantMerge) {
    return say("✅ #" + num + " 通过，已 APPROVE，未合并。要合就发 `评审 " + num + " merge`。");
  }

  // 合并前重读一次：mergeable 是异步算的，第一次常常是 null
  var re = gh("GET", "/repos/" + CFG.repo + "/pulls/" + num);
  var cur = re.body || pr;
  if (cur.mergeable === null || cur.mergeable_state === "unknown") {
    return say("✅ 已 APPROVE，但 GitHub 还在算可合并状态（mergeable=null），等 5 秒再发 `评审 " +
      num + " merge`。");
  }
  if (cur.mergeable === false || cur.mergeable_state === "dirty") {
    return say("✅ 已 APPROVE，但有冲突合不了（mergeable_state=" + cur.mergeable_state + "），先解冲突。");
  }
  if (cur.mergeable_state !== "clean") {
    return say("✅ 已 APPROVE，但还不能合：mergeable_state=" + cur.mergeable_state +
      "（blocked=缺必需检查或必需 approve，behind=落后于 base）。");
  }

  // sha 钉住：只合我审过的那个提交，期间有人 push 进来就 409，不会合错
  var mg = gh("PUT", "/repos/" + CFG.repo + "/pulls/" + num + "/merge", {
    sha: headSha,
    merge_method: CFG.mergeMethod,
    commit_title: pr.title + " (#" + num + ")"
  });
  if (!mg.ok) {
    var mm = (mg.body && mg.body.message) || mg.raw || ("code=" + mg.code);
    if (String(mm).indexOf("Base branch was modified") >= 0) {
      return say("⚠️ base 刚被别人推进了，重发一次 `评审 " + num + " merge` 即可。");
    }
    if (String(mm).indexOf("Head branch was modified") >= 0) {
      return say("⚠️ 审完之后又有人 push 了（head 变了），需要重新评审，不能合。");
    }
    return say("❌ 合并失败：" + mm);
  }

  say("🚀 #" + num + " 已合并（" + CFG.mergeMethod + "，sha " + headSha.slice(0, 7) + "）");
})();
