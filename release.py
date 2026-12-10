"""一键发布脚本：打包后自动上传 zip 到 GitHub Release 并更新 version.json

用法：
    python release.py <version> <zip_path> <release_asset_name>
    python release.py 1.5 "dist\智能缺陷管理平台.zip" "SmartDefectPlatform.zip"

或由 build.bat 自动调用。

前置条件：
    1. SSH key 已配置（git push 用）
    2. ~/.github_token 文件存在（GitHub API 用），或设置环境变量 GITHUB_TOKEN
       获取 token: https://github.com/settings/tokens/new?scopes=repo
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from urllib.parse import quote
import time

import requests
import yaml


def get_github_token() -> str:
    """读取 GitHub token（优先环境变量，其次 ~/.github_token 文件）"""
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        return token
    token_path = os.path.expanduser("~/.github_token")
    if os.path.exists(token_path):
        with open(token_path, "r") as f:
            return f.read().strip()
    return ""


def get_repo_from_config() -> str:
    """从 configs/update.yaml 读取 repository"""
    config_path = os.path.join(os.path.dirname(__file__), "configs", "update.yaml")
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        return cfg.get("repository", "")
    return ""


def _raise_github_error(resp, action: str):
    """GitHub API 失败时给出中文原因与下一步，而不是裸 HTTP 异常"""
    if resp.status_code == 401:
        print(f"[ERROR] {action}失败：GitHub token 无效或已过期")
        print("  请更新 ~/.github_token 或环境变量 GITHUB_TOKEN")
        sys.exit(1)
    if resp.status_code == 403:
        print(f"[ERROR] {action}失败：GitHub token 无权限或触发限流")
        print("  请检查 token 的 repo 权限，稍后重试")
        sys.exit(1)
    if resp.status_code == 422:
        print(f"[ERROR] {action}失败：请求被 GitHub 拒绝（资产已存在/文件过大）")
        print(f"  响应: {resp.text[:300]}")
        sys.exit(1)
    try:
        resp.raise_for_status()
    except requests.HTTPError:
        print(f"[ERROR] {action}失败：HTTP {resp.status_code} "
              f"{resp.text[:300]}")
        sys.exit(1)


def compute_sha256(filepath: str) -> str:
    """计算文件 SHA256"""
    sha = hashlib.sha256()
    with open(filepath, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            sha.update(chunk)
    return sha.hexdigest()


def create_release(repo: str, token: str, version: str, notes: str) -> int:
    """创建 GitHub Release，返回 release_id"""
    headers = {"Authorization": f"token {token}",
               "Accept": "application/vnd.github+json"}
    r = requests.post(
        f"https://api.github.com/repos/{repo}/releases",
        headers=headers,
        json={
            "tag_name": f"v{version}",
            "target_commitish": "main",
            "name": f"v{version}",
            "body": notes,
            "draft": False,
            "prerelease": False,
        },
        timeout=(10, 60),
    )
    if r.status_code == 422:
        r2 = requests.get(
            f"https://api.github.com/repos/{repo}/releases/tags/v{version}",
            headers=headers,
            timeout=(10, 60),
        )
        if r2.status_code == 200:
            return r2.json()["id"]
    _raise_github_error(r, "创建 Release")
    return r.json()["id"]


def upload_asset(repo: str, token: str, release_id: int,
                 filepath: str, asset_name: str) -> str:
    """上传文件到 Release，返回 browser_download_url"""
    headers = {"Authorization": f"token {token}",
               "Accept": "application/vnd.github+json"}
    # 先删除同名旧 asset
    r = requests.get(
        f"https://api.github.com/repos/{repo}/releases/{release_id}/assets",
        headers=headers,
        timeout=(10, 60),
    )
    assets = r.json() if r.status_code == 200 else []
    if not isinstance(assets, list):
        assets = []
    for asset in assets:
        if asset.get("name") == asset_name:
            requests.delete(
                f"https://api.github.com/repos/{repo}/releases/assets/{asset['id']}",
                headers=headers,
                timeout=(10, 60),
            )
            print(f"  [DEL] 旧 asset {asset_name} 已删除")

    file_size = os.path.getsize(filepath)
    print(f"  [UPLOAD] {asset_name} ({file_size / 1048576:.0f}MB)...")
    upload_headers = {
        "Authorization": f"token {token}",
        "Content-Type": "application/octet-stream",
        "Content-Length": str(file_size),
    }
    with open(filepath, "rb") as f:
        r = requests.post(
            f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets"
            f"?name={quote(asset_name)}",
            headers=upload_headers,
            data=f,
            timeout=(10, 600),
        )
    _raise_github_error(r, "上传 Release 资产")
    return r.json()["browser_download_url"]


def build_version_data(old: dict, version: str, sha256: str,
                       download_url: str, notes: str,
                       release_date: str = "") -> dict:
    """合并版本元数据，保留 notify_notes 等扩展字段。"""
    data = dict(old or {})
    data.update({
        "version": version,
        "sha256": sha256,
        "download_url": download_url,
        "release_date": release_date or time.strftime("%Y-%m-%d"),
        "release_notes": notes,
    })
    data.setdefault("min_version", "1.0")
    return data


def update_version_json(repo: str, token: str, version: str,
                        sha256: str, download_url: str, notes: str):
    """克隆仓库 → 更新 version.json + README.md → 推送"""
    version_file_path = "version.json"
    readme_src = os.path.join(os.path.dirname(__file__), "README.md")
    # 先读本地 version.json：保留 notify_notes 等扩展字段
    local_vf = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "version.json")
    old_data = {}
    try:
        with open(local_vf, encoding="utf-8") as f:
            old_data = json.load(f) or {}
    except Exception:
        old_data = {}
    version_data = build_version_data(
        old_data, version, sha256, download_url, notes)
    # 先写本地 version.json：即使稍后远端 push 失败，也能手动补推
    try:
        with open(local_vf, "w", encoding="utf-8") as f:
            json.dump(version_data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except OSError as e:
        print(f"  [WARN] 写入本地 version.json 失败: {e}")

    with tempfile.TemporaryDirectory() as tmpdir:
        repo_url = f"https://github.com/{repo}.git"
        try:
            subprocess.run(["git", "clone", "--depth", "1", repo_url, tmpdir],
                           check=True, capture_output=True, timeout=180)
        except subprocess.CalledProcessError as e:
            print(f"[ERROR] git clone 失败:\n{e.stderr.decode('utf-8', errors='replace')}")
            sys.exit(1)

        vpath = os.path.join(tmpdir, version_file_path)
        os.makedirs(os.path.dirname(vpath) if os.path.dirname(vpath) else tmpdir, exist_ok=True)
        with open(vpath, "w", encoding="utf-8") as f:
            json.dump(version_data, f, indent=2, ensure_ascii=False)

        files_to_add = [version_file_path]
        if os.path.exists(readme_src):
            readme_dst = os.path.join(tmpdir, "README.md")
            with open(readme_src, "r", encoding="utf-8") as f:
                readme_content = f.read()
            with open(readme_dst, "w", encoding="utf-8") as f:
                f.write(readme_content)
            files_to_add.append("README.md")
            print(f"  [SYNC] README.md updated")

        subprocess.run(["git", "config", "user.name", "release-bot"],
                       cwd=tmpdir, check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "config", "user.email",
                        "release-bot@users.noreply.github.com"],
                       cwd=tmpdir, check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "add"] + files_to_add,
                       cwd=tmpdir, check=True, capture_output=True, timeout=60)
        diff_result = subprocess.run(["git", "diff", "--cached", "--quiet"],
                                     cwd=tmpdir, capture_output=True, timeout=60)
        if diff_result.returncode != 0:
            subprocess.run(["git", "commit", "-m",
                            f"release v{version}: update version.json & README"],
                           cwd=tmpdir, check=True, capture_output=True, timeout=60)
            push_main = subprocess.run(
                ["git", "push", "origin", "main"],
                cwd=tmpdir, capture_output=True, timeout=180)
            if push_main.returncode != 0:
                stderr = push_main.stderr.decode("utf-8", errors="replace")
                print(f"  [WARN] 推送 main 失败，尝试 rebase 后重试：{stderr.strip()}")
                subprocess.run(
                    ["git", "pull", "--rebase", "origin", "main"],
                    cwd=tmpdir, capture_output=True, timeout=180)
                push_main = subprocess.run(
                    ["git", "push", "origin", "main"],
                    cwd=tmpdir, capture_output=True, timeout=180)
            if push_main.returncode != 0:
                stderr = push_main.stderr.decode("utf-8", errors="replace")
                print("[ERROR] 推送 version.json/README 到 main 失败：")
                print(stderr.strip())
                print("  本地 version.json 已写入最终 sha256，请手动执行：")
                print("  git add version.json README.md")
                print(f"  git commit -m \"release v{version}: update version.json\"")
                print("  git push origin main")
                sys.exit(1)
        else:
            print(f"  [GIT] version.json & README 无变化，跳过 commit")

        subprocess.run(["git", "tag", "-f", f"v{version}"],
                       cwd=tmpdir, check=True, capture_output=True, timeout=30)
        tag_push = subprocess.run(
            ["git", "push", "-f", "origin", f"v{version}"],
            cwd=tmpdir, capture_output=True, timeout=180)
        if tag_push.returncode != 0:
            stderr = tag_push.stderr.decode("utf-8", errors="replace")
            print(f"[ERROR] 推送 tag v{version} 失败：{stderr.strip()}")
            print("  请检查 SSH key/仓库权限后，手动执行：")
            print(f"  git push -f origin v{version}")
            sys.exit(1)

    print(f"  [GIT] version.json + README pushed, tag v{version} pushed")


def main():
    if len(sys.argv) < 4:
        print("用法: python release.py <version> <artifact_path> <release_asset_name>")
        print('示例: python release.py 1.5 "dist\\智能缺陷管理平台.zip" "SmartDefectPlatform.zip"')
        sys.exit(1)

    version = sys.argv[1]
    artifact_path = sys.argv[2]
    release_asset_name = sys.argv[3]

    token = get_github_token()
    if not token:
        print("[ERROR] GitHub token 未配置")
        print("  方式1: set GITHUB_TOKEN=ghp_xxx")
        print("  方式2: 创建 ~/.github_token 文件写入 token")
        print("  获取: https://github.com/settings/tokens/new?scopes=repo")
        sys.exit(1)

    repo = get_repo_from_config()
    if not repo:
        print("[ERROR] configs/update.yaml 中未配置 repository")
        sys.exit(1)

    if not os.path.exists(artifact_path):
        print(f"[ERROR] {artifact_path} 不存在")
        sys.exit(1)

    notes = " ".join(sys.argv[4:]) if len(sys.argv) > 4 else ""
    if not notes:
        # 未传说明时优先读本地 version.json 的 release_notes（发布前已写好），
        # 避免 build.bat 自动发布时退回 "vX release" 占位说明
        vf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "version.json")
        try:
            with open(vf, "r", encoding="utf-8") as f:
                vdata = json.load(f)
            notes = (vdata.get("release_notes") or "").strip()
        except Exception:
            notes = ""
        if not notes or notes == f"v{version} release":
            notes = f"v{version} release"

    print(f"[1/4] 计算 SHA256...")
    sha256 = compute_sha256(artifact_path)
    print(f"  SHA256: {sha256}")

    print(f"[2/4] 创建 GitHub Release v{version}...")
    release_id = create_release(repo, token, version, notes)
    print(f"  Release ID: {release_id}")

    print(f"[3/4] 上传 {release_asset_name} ({os.path.getsize(artifact_path)/1048576:.0f}MB)...")
    download_url = upload_asset(repo, token, release_id, artifact_path, release_asset_name)
    print(f"  URL: {download_url}")

    print(f"[4/4] 更新 version.json 并推送...")
    update_version_json(repo, token, version, sha256, download_url, notes)

    print()
    print("=" * 50)
    print(f"  Release v{version} published!")
    print(f"  Download: {download_url}")
    print("=" * 50)


if __name__ == "__main__":
    main()
