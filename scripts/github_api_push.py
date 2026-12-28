from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

IGNORE_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "data"}
IGNORE_FILES = {".env", "Thumbs.db", ".DS_Store"}
IGNORE_EXTS = {".db", ".db-wal", ".db-shm", ".pyc", ".tmp"}


def _should_ignore(rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    if any(p in IGNORE_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    if name in IGNORE_FILES or any(name.endswith(ext) for ext in IGNORE_EXTS):
        return True
    return False


def _gh_request(method: str, url: str, token: str, payload: dict | None = None) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "yunzhijia-bot-sync",
    }
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                return json.loads(body.decode("utf-8")) if body else {}
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub API HTTP {exc.code} {method} {url}: {err[:400]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise RuntimeError(f"GitHub API 网络异常 {method} {url}: {exc}") from exc


def collect_files(root: Path) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if _should_ignore(rel):
            continue
        out.append((rel, p.read_bytes()))
    return out


def push_via_github_api(repo: str, token: str, root: Path, branch: str, message: str) -> None:
    base = f"https://api.github.com/repos/{repo}"
    files = collect_files(root)
    if not files:
        raise RuntimeError("未找到可推送的文件")

    # 1. 检查分支是否存在；若为空仓库则先用 Contents API 创建 README.md 初始化分支
    head_sha = None
    try:
        ref = _gh_request("GET", f"{base}/git/ref/heads/{branch}", token)
        head_sha = ref["object"]["sha"]
    except RuntimeError as exc:
        if "HTTP 404" not in str(exc) and "HTTP 409" not in str(exc):
            raise
        readme_bytes = (root / "README.md").read_bytes() if (root / "README.md").is_file() else b"# yunzhijia-bot\n"
        res = _gh_request(
            "PUT",
            f"{base}/contents/README.md",
            token,
            {
                "message": "chore: init repository",
                "content": base64.b64encode(readme_bytes).decode("ascii"),
                "branch": branch,
            },
        )
        head_sha = res["commit"]["sha"]
        print(f"[INIT] 已初始化空仓库分支 {branch}: {head_sha[:8]}")

    # 2. 获取 base tree 并创建新 blobs -> tree -> commit -> 更新 ref（一次提交全量文件）
    commit_obj = _gh_request("GET", f"{base}/git/commits/{head_sha}", token)
    base_tree_sha = commit_obj["tree"]["sha"]

    tree_entries = []
    for rel, raw in files:
        blob = _gh_request(
            "POST",
            f"{base}/git/blobs",
            token,
            {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"},
        )
        tree_entries.append({"path": rel, "mode": "100644", "type": "blob", "sha": blob["sha"]})

    new_tree = _gh_request("POST", f"{base}/git/trees", token, {"base_tree": base_tree_sha, "tree": tree_entries})
    new_commit = _gh_request(
        "POST",
        f"{base}/git/commits",
        token,
        {"message": message, "tree": new_tree["sha"], "parents": [head_sha]},
    )
    _gh_request("PATCH", f"{base}/git/refs/heads/{branch}", token, {"sha": new_commit["sha"]})
    print(f"[PUSH] 成功推送 {len(files)} 个文件到 {repo}@{branch} (commit={new_commit['sha'][:8]})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Push directory to GitHub via REST API (no git.exe)")
    parser.add_argument("--repo", default="tony800/yunzhijia-bot")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--dir", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "")
    parser.add_argument("-m", "--message", default="feat: init yunzhijia AI R&D secretary bot")
    args = parser.parse_args()

    if not args.token:
        print("错误：请通过 --token 或环境变量 GITHUB_TOKEN 提供 GitHub Personal Access Token。", file=sys.stderr)
        sys.exit(1)

    push_via_github_api(args.repo, args.token, Path(args.dir).resolve(), args.branch, args.message)


if __name__ == "__main__":
    main()
