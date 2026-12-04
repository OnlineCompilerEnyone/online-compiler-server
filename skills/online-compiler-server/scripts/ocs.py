#!/usr/bin/env python3
"""驱动 online-compiler-server 的两个 GitHub Actions 工作流，在云端编译并取回产物。

用法：
  ocs.py build <本地工程目录> [选项]
  ocs.py url   <源码包直链>   [选项]

选项：
  --os ubuntu|windows|both   目标平台，默认 ubuntu
  --type auto|cmake|rust     项目类型，默认 auto
  --out DIR                  产物解压目录，默认 ./dist
  --request-id ID            请求 ID，默认时间戳
  --repo OWNER/REPO          默认 OnlineCompilerEnye/online-compiler-server
  --build-args STR           透传给 cmake 配置阶段 / cargo build 的参数
  --out-dir STR              产物目录（相对工程根），留空自动探测
  --keep-branch              保留临时分支（默认会删除）
  --token TOKEN              GitHub token，默认读 GH_TOKEN / GITHUB_TOKEN / 技能目录下的 github_action_token.env
"""

import argparse
import base64
import io
import os
import re
import sys
import time
import json
import zipfile
import tempfile
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path

DEFAULT_REPO = "OnlineCompilerEnyone/online-compiler-server"
API = "https://api.github.com"
WORKFLOWS = {"ubuntu": "compile-ubuntu.yml", "windows": "compile-windows.yml"}
EXCLUDE_DIRS = {".git", ".pio", "node_modules", "target", "build", ".cache", "dist", "__pycache__"}
EXCLUDE_SUFFIX = {".o", ".obj", ".a", ".lib", ".pdb", ".zip", ".pyc"}


# ---------------------------------------------------------------- 基础工具

def die(msg, code=1):
    print(f"错误: {msg}", file=sys.stderr)
    sys.exit(code)


def find_token(cli_token=None):
    if cli_token:
        return cli_token
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(var):
            return os.environ[var]
    env_file = Path(__file__).resolve().parent.parent / "github_action_token.env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("GH_TOKEN="):
                return line.split("=", 1)[1].strip()
    die("找不到 GitHub token：设置 GH_TOKEN，或把 GH_TOKEN=... 写进技能目录的 github_action_token.env")
    return None


class Api:
    def __init__(self, token, repo):
        self.token = token
        self.repo = repo
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "online-compiler-server-skill",
        }

    def call(self, method, path, payload=None, *, allow=()):
        url = path if path.startswith("http") else f"{API}/repos/{self.repo}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=self.headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = resp.read()
                return json.loads(body.decode()) if body else {}
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code in allow:
                return {"__status__": e.code, "body": body}
            die(f"GitHub API {e.code} {method} {url}\n{body[:400]}")

    def raw(self, url):
        """下载二进制（跨主机重定向时去掉 Authorization，否则签名 URL 会 401）。"""
        class NoAuthOnCrossHost(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                new = super().redirect_request(req, fp, code, msg, headers, newurl)
                if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
                    new.remove_header("Authorization")
                return new

        opener = urllib.request.build_opener(NoAuthOnCrossHost)
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}",
                                                   "Accept": "application/vnd.github+json"})
        with opener.open(req, timeout=300) as resp:
            return resp.read()


# ---------------------------------------------------------------- 打包与上传

def detect_type(root: Path):
    for depth in (0, 1, 2, 3):
        base = root if depth == 0 else None
        if depth == 0:
            if (root / "CMakeLists.txt").is_file():
                return "cmake", root
            if (root / "Cargo.toml").is_file():
                return "rust", root
            continue
        for marker, kind in (("CMakeLists.txt", "cmake"), ("Cargo.toml", "rust")):
            hits = sorted(root.glob("/".join(["*"] * depth) + f"/{marker}"))
            if hits:
                return kind, hits[0].parent
    return None, root


def make_zip(root: Path, project_root: Path) -> bytes:
    """把工程打成 zip，顶层保留工程根目录名，丢弃构建产物与版本库。"""
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(project_root.rglob("*")):
            rel_parts = p.relative_to(project_root).parts
            if any(part in EXCLUDE_DIRS for part in rel_parts):
                continue
            if p.suffix.lower() in EXCLUDE_SUFFIX or not p.is_file():
                continue
            arc = Path(project_root.name) / p.relative_to(project_root)
            z.write(p, arc.as_posix())
            count += 1
    if count == 0:
        die(f"{project_root} 里没有可打包的文件")
    data = buf.getvalue()
    if len(data) > 100 * 1024 * 1024:
        die(f"源码包 {len(data) / 1e6:.1f} MB 超过工作流 100 MiB 上限")
    return data


def push_source_branch(api: Api, rid: str, archive: bytes) -> str:
    """把源码包推到临时分支，返回一个可直接下载的 raw 链接。"""
    branch = f"ci-src-{rid}"
    head = api.call("GET", "/git/ref/heads/main")["object"]["sha"]
    base_tree = api.call("GET", f"/git/commits/{head}")["tree"]["sha"]
    blob = api.call("POST", "/git/blobs",
                    {"content": base64.b64encode(archive).decode(), "encoding": "base64"})
    tree = api.call("POST", "/git/trees", {"base_tree": base_tree, "tree": [
        {"path": f".ci/{rid}.zip", "mode": "100644", "type": "blob", "sha": blob["sha"]}]})
    commit = api.call("POST", "/git/commits", {
        "message": f"ci: source upload for {rid}", "tree": tree["sha"], "parents": [head]})
    resp = api.call("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]}, allow=(422,))
    if resp.get("__status__") == 422:  # 分支已存在，强制更新
        api.call("PATCH", f"/git/refs/heads/{branch}", {"sha": commit["sha"], "force": True})
    return f"https://raw.githubusercontent.com/{api.repo}/{branch}/.ci/{rid}.zip"


def wait_downloadable(url: str, timeout=120) -> bool:
    """raw 链接刚建好时 CDN 可能还没生效，先等它返回 200。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        req = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(5)
    return False


# ---------------------------------------------------------------- 触发与取回

def dispatch(api: Api, workflow: str, inputs: dict):
    api.call("POST", f"/actions/workflows/{workflow}/dispatches", {"ref": "main", "inputs": inputs})


def find_run(api: Api, rid: str, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = api.call("GET", "/actions/runs?per_page=30").get("workflow_runs", [])
        hit = next((r for r in runs if rid in (r.get("display_title") or "")), None)
        if hit:
            return hit["id"]
        time.sleep(6)
    return None


def wait_run(api: Api, run_id: int, timeout=45 * 60):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        run = api.call("GET", f"/actions/runs/{run_id}")
        if run["status"] != last:
            last = run["status"]
            print(f"  [{time.strftime('%H:%M:%S')}] {run['status']}", flush=True)
        if run["status"] == "completed":
            return run
        time.sleep(15)
    return None


def download_artifact(api: Api, run_id: int, prefix: str, out_dir: Path):
    arts = api.call("GET", f"/actions/runs/{run_id}/artifacts").get("artifacts", [])
    hit = next((a for a in arts if a["name"].startswith(prefix)), None)
    if not hit:
        return None
    blob = api.raw(hit["archive_download_url"])
    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        z.extractall(out_dir)
    return out_dir, hit["name"]


def failed_logs(api: Api, run_id: int):
    for job in api.call("GET", f"/actions/runs/{run_id}/jobs").get("jobs", []):
        if job.get("conclusion") == "failure":
            for step in job.get("steps", []):
                if step.get("conclusion") == "failure":
                    print(f"  失败步骤: {step['name']}")
    print(f"  查看日志: gh run view {run_id} -R {api.repo} --log-failed")


# ---------------------------------------------------------------- 主流程

def run_one(api: Api, os_name: str, rid: str, src_url: str, project_type: str,
            build_args: str, out_dir_remote: str, out_dir_local: Path):
    workflow = WORKFLOWS[os_name]
    tag = f"{rid}-{os_name}"
    print(f"[{os_name}] 触发 {workflow} …", flush=True)
    dispatch(api, workflow, {
        "src_url": src_url,
        "project_type": project_type,
        "request_id": tag,
        "build_args": build_args,
        "out_dir": out_dir_remote,
    })

    run_id = find_run(api, tag)
    if not run_id:
        print(f"[{os_name}] 没找到对应运行", file=sys.stderr)
        return False
    print(f"[{os_name}] run {run_id}  https://github.com/{api.repo}/actions/runs/{run_id}", flush=True)

    run = wait_run(api, run_id)
    if not run:
        print(f"[{os_name}] 超时未结束", file=sys.stderr)
        return False
    if run["conclusion"] != "success":
        print(f"[{os_name}] 失败: {run['conclusion']}", file=sys.stderr)
        failed_logs(api, run_id)
        return False

    got = download_artifact(api, run_id, f"output-{tag}-", out_dir_local / os_name)
    if not got:
        print(f"[{os_name}] 没有找到产物", file=sys.stderr)
        return False
    path, name = got
    files = sorted(p for p in path.rglob("*") if p.is_file())
    print(f"[{os_name}] 产物 {name} -> {path}（{len(files)} 个文件）")
    for f in files[:12]:
        print(f"    {f.relative_to(path)}  ({f.stat().st_size} B)")
    return True


def main():
    ap = argparse.ArgumentParser(description="在 GitHub 上编译 cmake/rust 工程并取回产物")
    sub = ap.add_subparsers(dest="mode", required=True)

    for name, help_text in (("build", "打包本地工程后编译"), ("url", "用现成的源码包直链编译")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("target", help="本地工程目录 或 源码包直链" if name == "build" else "源码包直链")
        p.add_argument("--os", default="ubuntu", choices=["ubuntu", "windows", "both"])
        p.add_argument("--type", default="auto", choices=["auto", "cmake", "rust"])
        p.add_argument("--out", default="dist", help="产物解压目录（默认 ./dist）")
        p.add_argument("--request-id", default=None)
        p.add_argument("--repo", default=DEFAULT_REPO)
        p.add_argument("--build-args", default="")
        p.add_argument("--out-dir", default="")
        p.add_argument("--keep-branch", action="store_true")
        p.add_argument("--token", default=None)

    args = ap.parse_args()
    token = find_token(args.token)
    api = Api(token, args.repo)
    rid = args.request_id or time.strftime("%Y%m%d-%H%M%S")
    rid = re.sub(r"[^A-Za-z0-9._-]", "-", rid)
    out_local = Path(args.out).resolve()

    branch = None
    if args.mode == "build":
        root = Path(args.target).resolve()
        if not root.is_dir():
            die(f"{root} 不是目录")
        kind, project_root = detect_type(root)
        if args.type != "auto":
            kind = args.type
            project_root = root
        if not kind:
            die("无法判定项目类型：需要 CMakeLists.txt 或 Cargo.toml（当前仅支持 cmake / rust）")
        print(f"项目类型: {kind}，工程根: {project_root}")
        archive = make_zip(root, project_root)
        print(f"源码包: {len(archive) / 1024:.1f} KiB", flush=True)
        print("上传到临时分支 …", flush=True)
        src_url = push_source_branch(api, rid, archive)
        branch = f"ci-src-{rid}"
        print(f"源码链接: {src_url}", flush=True)
        if not wait_downloadable(src_url):
            print("警告: 链接暂时不可访问，仍继续触发（工作流内部会重试）", file=sys.stderr)
    else:
        src_url = args.target
        if not re.match(r"^https?://", src_url):
            die("需要 http/https 直链")
        kind = args.type

    targets = ["ubuntu", "windows"] if args.os == "both" else [args.os]
    ok = all([run_one(api, os_name, rid, src_url, kind, args.build_args, args.out_dir, out_local)
              for os_name in targets])

    if branch and not args.keep_branch:
        resp = api.call("DELETE", f"/git/refs/heads/{branch}", allow=(422, 404))
        print(f"已删除临时分支 {branch}" if not resp.get("__status__")
              else f"临时分支 {branch} 删除失败（可手动清理）")

    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
