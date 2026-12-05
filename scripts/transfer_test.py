#!/usr/bin/env python3
"""transfer_test.py — PR-M0-2 传输通道探测（Gitee 中继版）。

通道形态（设计 v5 判据，取代 v4 §6 C5 的 rsync/ssh 直连）：
    云端(push) ──分片上传──> Gitee 私有仓 release 附件 <──分片下载── 本地(pull)

- push 侧（云端执行）：生成指定大小随机包 → 按 ≤90MB 分片 → 计算 manifest
  （总/分片 sha256）→ 创建 release 并上传 manifest + 全部分片。
- pull 侧（本地执行）：按 tag 找到 release → 下载 manifest → 逐分片下载
  （已完成分片跳过 = 断点续传语义；半截分片用 HTTP Range 续传）→ 校验
  分片长度与 sha256 → 临时文件拼装后原子改名输出。
  缓存目录默认在输出目录之外（~/.cache/stock-data-relay/<tag>/），避免
  输出目录内混入隐藏缓存、以及拼装过程读写同目录的自身重叠问题。

凭据与目标全部来自环境变量或配置文件，禁止写死：
    RELAY_TOKEN / RELAY_OWNER / RELAY_REPO / GITEE_API
    （可选 GITEE_RELAY_ENV 指向 KEY=VALUE 配置文件，默认 ~/.gitee-relay/relay.env）

退出码：0 = OK；1 = FAIL（原因见 stdout）；2 = 环境/配置不足。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import urllib.error
import uuid

CHUNK_DEFAULT = 85 * 1024 * 1024  # Gitee 免费版附件单文件上限 100MB，留余量
TAG_PREFIX = "transfer-probe-"
DEFAULT_REPORT = os.path.join("artifacts", "M0", "transfer.md")
DEFAULT_CACHE_ROOT = os.path.join(os.path.expanduser("~"), ".cache", "stock-data-relay")


# ---------- 配置加载 ----------

def load_config():
    cfg = {}
    env_file = os.environ.get("GITEE_RELAY_ENV") or os.path.join(
        os.path.expanduser("~"), ".gitee-relay", "relay.env")
    if os.path.isfile(env_file):
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
    for k in ("RELAY_TOKEN", "RELAY_OWNER", "RELAY_REPO", "GITEE_API"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]  # 环境变量优先
    missing = [k for k in ("RELAY_TOKEN", "RELAY_OWNER", "RELAY_REPO") if not cfg.get(k)]
    if missing:
        print(f"FAIL 配置缺失: {missing}（检查环境变量或 {env_file}）")
        sys.exit(2)
    cfg.setdefault("GITEE_API", "https://gitee.com/api/v5")
    return cfg


def api_url(cfg, path):
    return f"{cfg['GITEE_API']}/repos/{cfg['RELAY_OWNER']}/{cfg['RELAY_REPO']}/{path}"


# ---------- HTTP 基础 ----------

def http_json(cfg, path, data=None):
    """GET（data=None）/ POST 表单（data=dict）并解析 JSON。"""
    if data is None:
        url = f"{api_url(cfg, path)}?access_token={cfg['RELAY_TOKEN']}"
        req = urllib.request.Request(url)
    else:
        body = "&".join(
            f"{k}={urllib.parse.quote(str(v), safe='')}" for k, v in data.items()
        ).encode()
        req = urllib.request.Request(
            f"{api_url(cfg, path)}?access_token={cfg['RELAY_TOKEN']}", data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode()[:200]}") from e


def upload_attachment(cfg, release_id, filepath):
    """multipart 上传一个附件到 release（分片读入内存，探测规模 <100MB 可接受；
    正式同步管道须改流式，见 v5 backlog）。"""
    boundary = uuid.uuid4().hex
    with open(filepath, "rb") as f:
        content = f.read()
    body = bytearray()
    for k, v in (("access_token", cfg["RELAY_TOKEN"]),):
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n"
                 ).encode()
    fname = os.path.basename(filepath)
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
             f"filename=\"{fname}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
             ).encode()
    body += content + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        api_url(cfg, f"releases/{release_id}/attach_files"), data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=1800) as r:
        return json.loads(r.read().decode())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止自动跟随重定向：urllib 跟随时会丢弃 Authorization 头（Gitee 两跳都要它）。"""

    def redirect_request(self, *a, **k):
        return None


def download_resume(cfg, url, dest, resume=True):
    """下载到 dest；resume=True 且 dest 已有半截文件时用 Range 续传。

    Gitee 附件下载为 302 → 同域 attach_files 链接，两跳均需 Authorization；
    urllib 自动跟随时会丢该头导致 403，故手动处理一次跳转并原样重发请求头。
    服务器若忽略 Range（返回 200 而非 206），自动从头重写，避免追加损坏。
    返回本次新写入的字节数。
    """
    offset = os.path.getsize(dest) if (resume and os.path.exists(dest)) else 0
    headers = {"Authorization": "Bearer " + cfg["RELAY_TOKEN"],
               # 实测 Gitee 下载端点 WAF 按 UA 白名单放行（curl/* 通过，
               # Python/Safari UA 均 403）；访问的是本账号自己的私有仓，
               # 采用 curl 形态 UA 属工程兼容，非身份伪装。
               "User-Agent": "curl/8"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    req = urllib.request.Request(url, headers=headers)
    no_redir = urllib.request.build_opener(_NoRedirect)
    try:
        r = no_redir.open(req, timeout=1800)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
            r = urllib.request.urlopen(
                urllib.request.Request(e.headers["Location"], headers=headers),
                timeout=1800)
        else:
            raise
    got = 0
    status = getattr(r, "status", 200)
    with r:
        if offset and status == 200:  # 服务器忽略 Range，回退全量
            offset = 0
        with open(dest, "ab" if offset else "wb") as f:
            if not offset:
                f.truncate(0)
            while True:
                buf = r.read(1024 * 1024)
                if not buf:
                    break
                f.write(buf)
                got += len(buf)
    return got


# ---------- 工具 ----------

def parse_size(s):
    m = re.fullmatch(r"(\d+)([KM]?)", s.upper())
    if not m:
        raise ValueError(f"无法解析大小: {s}")
    n = int(m.group(1))
    return n * (1024 if m.group(2) == "K" else 1024 * 1024 if m.group(2) == "M" else 1)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for buf in iter(lambda: f.read(1024 * 1024), b""):
            h.update(buf)
    return h.hexdigest()


def fmt_mb(n):
    return f"{n / (1024 * 1024):.1f}MB"


# ---------- push 侧（云端） ----------

def cmd_push(cfg, args):
    t0 = time.time()
    size = parse_size(args.size)
    workdir = tempfile.mkdtemp(prefix="relay-push-")
    pkg_path = os.path.join(workdir, "package.bin")
    # 生成随机包（探测用，非业务数据）
    left = size
    with open(pkg_path, "wb") as f:
        while left > 0:
            n = min(left, 8 * 1024 * 1024)
            f.write(os.urandom(n))
            left -= n
    total_sha = sha256_file(pkg_path)
    # 分片
    chunks = []
    idx = 0
    with open(pkg_path, "rb") as f:
        while True:
            data = f.read(args.chunk)
            if not data:
                break
            cpath = os.path.join(workdir, f"chunk-{idx:03d}")
            with open(cpath, "wb") as cf:
                cf.write(data)
            chunks.append({"name": os.path.basename(cpath), "size": len(data),
                          "sha256": hashlib.sha256(data).hexdigest()})
            idx += 1
    manifest = {"version": 1, "size": size, "sha256": total_sha,
                "chunk_mb": args.chunk // (1024 * 1024), "chunks": chunks}
    mpath = os.path.join(workdir, "manifest.json")
    with open(mpath, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    # 创建 release
    tag = args.tag or (TAG_PREFIX + str(int(time.time())))
    rel = http_json(cfg, "releases", {
        "tag_name": tag, "name": f"transfer-probe {tag}",
        "body": f"M0-2 探测包 {args.size} sha256={total_sha[:12]}…（自动生成，勿手工合并）",
        "target_commitish": "main"})
    rid = rel["id"]
    upload_attachment(cfg, rid, mpath)
    for c in chunks:
        upload_attachment(cfg, rid, os.path.join(workdir, c["name"]))
    dt = time.time() - t0
    sent = sum(c["size"] for c in chunks)  # 分片和即实际上传量（与包大小一致）
    rate = sent / dt / (1024 * 1024)
    # 清理本地临时
    for p in [pkg_path, mpath] + [os.path.join(workdir, c["name"]) for c in chunks]:
        os.remove(p)
    os.rmdir(workdir)
    line = (f"OK sent={fmt_mb(sent)} tag={tag} chunks={len(chunks)} "
            f"total_sha={total_sha[:12]}… push_time={dt:.1f}s rate={rate:.2f}MB/s")
    print(line)
    write_report(args.report, "push", line)
    return 0


# ---------- pull 侧（本地） ----------

def cmd_pull(cfg, args):
    t0 = time.time()
    tag = args.tag
    if not tag:
        rels = http_json(cfg, "releases?direction=desc&page=1&per_page=20")
        cand = [r for r in rels if r.get("tag_name", "").startswith(TAG_PREFIX)]
        if not cand:
            print("FAIL 未找到探测 release")
            return 1
        tag = cand[0]["tag_name"]
    rel = http_json(cfg, f"releases/tags/{tag}")
    atts = rel.get("assets", [])
    by_name = {a["name"]: a for a in atts}
    if "manifest.json" not in by_name:
        print(f"FAIL release {tag} 无 manifest.json")
        return 1
    dl = by_name["manifest.json"]["browser_download_url"]
    # 缓存目录在输出目录之外：避免隐藏缓存混进输出目录被后续流程
    # （如 push 扫包）误扫，也避免拼装时与输出文件读写同一目录。
    tmpd = os.path.join(args.cache_dir or DEFAULT_CACHE_ROOT, tag)
    os.makedirs(tmpd, exist_ok=True)
    mfile = os.path.join(tmpd, "manifest.json")
    download_resume(cfg, dl, mfile, resume=False)
    with open(mfile, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    if manifest.get("version") != 1:
        print(f"FAIL manifest 版本不支持: {manifest.get('version')}")
        return 1
    os.makedirs(args.out, exist_ok=True)
    # 分片缺失预检：manifest 列出的分片必须都在 release 附件里，
    # 否则明确 FAIL（此前直接 by_name[name] 会裸抛 KeyError）。
    missing = [c["name"] for c in manifest["chunks"] if c["name"] not in by_name]
    if missing:
        print(f"FAIL release {tag} 缺失分片: {missing}")
        return 1
    total = manifest["size"]
    skipped = 0
    recv = 0
    for c in manifest["chunks"]:
        dest = os.path.join(tmpd, c["name"])
        url = by_name[c["name"]]["browser_download_url"]
        if os.path.exists(dest) and os.path.getsize(dest) == c["size"] \
                and sha256_file(dest) == c["sha256"]:
            skipped += 1  # 断点续传：已完成分片直接跳过
            continue
        recv += download_resume(cfg, url, dest)  # 半截文件 Range 续传
        # 续传后必须校验长度：过短/过长都说明续传语义出了问题，
        # 先删掉整片重下一次；仍不对才 FAIL（此前只查 sha，长度错时
        # 报错信息误导且缓存里留下坏文件）。
        if os.path.getsize(dest) != c["size"]:
            print(f"分片 {c['name']} 续传后长度不符"
                  f"（{os.path.getsize(dest)} != {c['size']}），整片重下")
            os.remove(dest)
            recv += download_resume(cfg, url, dest, resume=False)
            if os.path.getsize(dest) != c["size"]:
                print(f"FAIL 分片 {c['name']} 重下后长度仍不符"
                      f"（{os.path.getsize(dest)} != {c['size']}）")
                return 1
        if sha256_file(dest) != c["sha256"]:
            print(f"FAIL 分片校验不一致: {c['name']}")
            return 1
    # 拼装：先写临时文件再原子改名，避免中断后留下半截 package.bin
    # 被误当作完整产物（也避免读到正在写的自身）。
    out_path = os.path.join(args.out, "package.bin")
    tmp_out = out_path + ".part"
    got = 0
    with open(tmp_out, "wb") as o:
        for c in manifest["chunks"]:
            with open(os.path.join(tmpd, c["name"]), "rb") as f:
                for buf in iter(lambda: f.read(1024 * 1024), b""):
                    o.write(buf)
                    got += len(buf)
    if got != total:
        os.remove(tmp_out)
        print(f"FAIL 拼装长度不符（{got} != {total}）")
        return 1
    if sha256_file(tmp_out) != manifest["sha256"]:
        os.remove(tmp_out)
        print("FAIL 整包 sha256 不一致")
        return 1
    os.replace(tmp_out, out_path)
    dt = time.time() - t0
    rate = got / dt / (1024 * 1024)
    line = (f"OK recv={fmt_mb(got)} tag={tag} chunks={len(manifest['chunks'])} "
            f"(skip={skipped}) total_sha={manifest['sha256'][:12]}… "
            f"pull_time={dt:.1f}s rate={rate:.2f}MB/s out={out_path}")
    print(line)
    write_report(args.report, "pull", line)
    return 0


def write_report(report, side, line):
    path = report or DEFAULT_REPORT
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"- [{time.strftime('%Y-%m-%d %H:%M:%S')}] {side}: {line}\n")


def main():
    p = argparse.ArgumentParser(description="Gitee 中继传输通道探测（push=云端 / pull=本地）")
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("push", help="云端：生成随机包并推送到中继仓")
    pp.add_argument("--size", default="200M", help="包大小，如 200M")
    pp.add_argument("--chunk", type=int, default=CHUNK_DEFAULT, help="分片字节数")
    pp.add_argument("--tag", default=None, help="release tag（默认自动）")
    pp.add_argument("--report", default=None, help="结果追加写入的文件（默认 artifacts/M0/transfer.md）")
    pl = sub.add_parser("pull", help="本地：从中继仓拉取并校验")
    pl.add_argument("--tag", default=None, help="release tag（默认最新 transfer-probe-*）")
    pl.add_argument("--out", default=".", help="拼装输出目录")
    pl.add_argument("--cache-dir", default=None,
                    help="分片缓存根目录（默认 ~/.cache/stock-data-relay/，置于输出目录之外）")
    pl.add_argument("--report", default=None, help="结果追加写入的文件")
    args = p.parse_args()
    cfg = load_config()
    try:
        sys.exit(cmd_push(cfg, args) if args.cmd == "push" else cmd_pull(cfg, args))
    except RuntimeError as e:
        print(f"FAIL {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
