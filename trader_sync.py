"""交易员列表云端同步：把本地 traders.json 写入 GitHub 仓库作为唯一数据源。

设计要点：
- 单个 JSON 文件（cloud_traders.json）是交易员列表的权威来源；
- 本地 exe 增删改后调用 ``push_traders`` 覆盖它；
- Cloudflare Worker 每轮触发前读取同一文件，从而跟随本地变更。

GitHub Contents API 更新文件必须提供被替换文件的 blob SHA。为并发安全，
写入前先 GET 取最新 sha；若期间他人改动导致 409，则重试一次。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx

DEFAULT_REPO = "davie-boop/binance-trader-watch"
DEFAULT_REMOTE_PATH = "cloud_traders.json"
API_VERSION = "2022-11-28"
MAX_RETRIES = 2


class SyncError(RuntimeError):
    """同步失败（网络、权限或冲突）。消息可直接展示给 GUI 用户。"""


def load_local_token(env_file: Path | None = None) -> str | None:
    """读取 GitHub PAT：优先环境变量，其次 .cron.env。

    Args:
        env_file: 显式指定的 token 文件；默认取脚本同目录 ``.cron.env``。

    Returns:
        token 字符串；未找到返回 None。
    """
    import os

    token = os.getenv("TW_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN")
    if token:
        return token.strip()

    path = env_file or (Path(__file__).resolve().parent / ".cron.env")
    if not path.is_file():
        return None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() == "TW_GITHUB_TOKEN":
                return value.strip().strip('"').strip("'") or None
    return None


def build_headers(token: str) -> dict[str, str]:
    """构造 GitHub API 请求头。"""
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "binance-trader-watch-sync/1.0",
    }


def normalize_traders(data: dict[str, Any]) -> dict[str, Any]:
    """规整交易员数据，只保留 id / name 与 current，避免多余字段污染云端文件。

    Args:
        data: 本地 traders.json 解析出的字典。

    Returns:
        形如 ``{"traders": [{"id","name"}], "current": "..."}`` 的字典。

    Raises:
        SyncError: 数据结构非法或列表为空。
    """
    traders = data.get("traders")
    if not isinstance(traders, list):
        raise SyncError("交易员列表格式错误")
    items: list[dict[str, str]] = []
    for item in traders:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("id") or "").strip()
        if not tid:
            continue
        items.append({"id": tid, "name": str(item.get("name") or tid).strip()})
    if not items:
        raise SyncError("交易员列表为空，拒绝同步（云端会失去抓取目标）")
    current = str(data.get("current") or "").strip()
    if current not in {item["id"] for item in items}:
        current = items[0]["id"]
    return {"traders": items, "current": current}


def push_traders(
    data: dict[str, Any],
    token: str,
    *,
    repo: str = DEFAULT_REPO,
    remote_path: str = DEFAULT_REMOTE_PATH,
    branch: str = "main",
    timeout: float = 20.0,
) -> str:
    """把交易员列表写入 GitHub 仓库文件，返回提交后的 HTML URL。

    Args:
        data: 本地交易员数据（会被 ``normalize_traders`` 规整）。
        token: 具备该仓库 Contents: write 权限的 GitHub token。
        repo: owner/repo。
        remote_path: 仓库内目标文件路径。
        branch: 目标分支。
        timeout: HTTP 超时秒数。

    Returns:
        更新后文件的 GitHub 页面 URL。

    Raises:
        SyncError: token 缺失、权限不足、网络失败或重试后仍冲突。
    """
    if not token:
        raise SyncError("未找到 GitHub token，请把 TW_GITHUB_TOKEN 写入 .cron.env")

    payload = normalize_traders(data)
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    url = f"https://api.github.com/repos/{repo}/contents/{remote_path}"
    headers = build_headers(token)

    try:
        with httpx.Client(timeout=timeout) as client:
            for attempt in range(MAX_RETRIES):
                # 先读最新 sha：Contents API 更新文件必须带当前 blob sha，
                # 否则会 422；同时用 ref 固定分支，避免误改其他分支。
                get_resp = client.get(url, headers=headers, params={"ref": branch})
                sha: str | None = None
                if get_resp.status_code == 200:
                    sha = get_resp.json().get("sha")
                elif get_resp.status_code != 404:
                    raise SyncError(
                        f"读取云端配置失败：HTTP {get_resp.status_code} "
                        f"{get_resp.text[:200]}"
                    )

                body: dict[str, Any] = {
                    "message": "chore: sync trader list from local app",
                    "content": encoded,
                    "branch": branch,
                }
                if sha:
                    body["sha"] = sha

                put_resp = client.put(url, headers=headers, json=body)
                if put_resp.status_code in (200, 201):
                    return str(put_resp.json().get("content", {}).get("html_url") or url)
                if put_resp.status_code == 409 and attempt < MAX_RETRIES - 1:
                    continue  # 并发修改导致 sha 过期，重新读取后重试
                raise SyncError(
                    f"写入云端配置失败：HTTP {put_resp.status_code} "
                    f"{put_resp.text[:200]}"
                )
    except httpx.HTTPError as exc:
        raise SyncError(f"网络请求失败：{exc}") from exc

    raise SyncError("写入云端配置失败：重试后仍冲突")


def pull_traders(
    token: str,
    *,
    repo: str = DEFAULT_REPO,
    remote_path: str = DEFAULT_REMOTE_PATH,
    branch: str = "main",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """从 GitHub 读取云端交易员列表并规整。

    Args:
        token: GitHub token（公开仓库也可匿名，但这里统一带 token）。
        repo: owner/repo。
        remote_path: 仓库内文件路径。
        branch: 分支。
        timeout: HTTP 超时秒数。

    Returns:
        规整后的交易员数据字典。

    Raises:
        SyncError: 文件不存在、内容非法或网络失败。
    """
    url = f"https://api.github.com/repos/{repo}/contents/{remote_path}"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(url, headers=build_headers(token), params={"ref": branch})
    except httpx.HTTPError as exc:
        raise SyncError(f"网络请求失败：{exc}") from exc

    if resp.status_code == 404:
        raise SyncError("云端配置文件不存在")
    if resp.status_code != 200:
        raise SyncError(f"读取云端配置失败：HTTP {resp.status_code} {resp.text[:200]}")

    try:
        raw = base64.b64decode(resp.json()["content"]).decode("utf-8")
        data = json.loads(raw)
    except (KeyError, ValueError) as exc:
        raise SyncError(f"云端配置内容解析失败：{exc}") from exc

    return normalize_traders(data)
