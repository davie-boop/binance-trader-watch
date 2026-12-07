"""交易员列表云端同步：把本地 traders.json 写入 GitHub 仓库作为唯一数据源。

设计要点：
- 单个 JSON 文件（cloud_traders.json）是交易员列表的权威来源；
- 本地 exe 增删改后调用 ``push_traders`` 触发 sync-traders workflow，
  由 workflow 用内置 GITHUB_TOKEN 写入该文件（本地 PAT 只需 Actions: write）；
- Cloudflare Worker 每轮触发前读取同一文件，从而跟随本地变更。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx

DEFAULT_REPO = "davie-boop/binance-trader-watch"
DEFAULT_REMOTE_PATH = "cloud_traders.json"
DEFAULT_WORKFLOW = "sync-traders.yml"
API_VERSION = "2022-11-28"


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
    branch: str = "main",
    timeout: float = 20.0,
) -> str:
    """触发 sync-traders workflow，把交易员列表写入 GitHub 仓库文件。

    用 workflow_dispatch 而非 Contents API：本地 PAT 只需 Actions: write，
    文件写入由 workflow 内的 GITHUB_TOKEN 完成（天然具备 contents: write）。

    Args:
        data: 本地交易员数据（会被 ``normalize_traders`` 规整）。
        token: 具备该仓库 Actions: write 权限的 GitHub token。
        repo: owner/repo。
        branch: 目标分支。
        timeout: HTTP 超时秒数。

    Returns:
        成功提示（GitHub 返回 204，无响应体）。

    Raises:
        SyncError: token 缺失、权限不足或网络失败。
    """
    if not token:
        raise SyncError("未找到 GitHub token，请把 TW_GITHUB_TOKEN 写入 .cron.env")

    payload = normalize_traders(data)
    trader_ids = ",".join(item["id"] for item in payload["traders"])
    labels = {item["id"]: item["name"] for item in payload["traders"]}
    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/"
        f"{DEFAULT_WORKFLOW}/dispatches"
    )
    body = {
        "ref": branch,
        "inputs": {
            "trader_ids": trader_ids,
            "trader_labels": json.dumps(labels, ensure_ascii=False),
        },
    }

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=build_headers(token), json=body)
    except httpx.HTTPError as exc:
        raise SyncError(f"网络请求失败：{exc}") from exc

    if resp.status_code == 204:
        return "已提交云同步请求，约 10 秒后生效"
    detail = resp.text.strip()
    raise SyncError(
        f"触发同步失败：HTTP {resp.status_code}"
        + (f" {detail[:200]}" if detail else "")
        + "（需 PAT 具备 Actions: Read and write 权限）"
    )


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


def set_cloud_fetch_enabled(
    enabled: bool,
    token: str,
    *,
    repo: str = DEFAULT_REPO,
    branch: str = "main",
    timeout: float = 20.0,
) -> str:
    """触发 toggle-fetch workflow，暂停或恢复云端定时抓取。

    Args:
        enabled: True 恢复抓取，False 暂停抓取。
        token: 具备该仓库 Actions: write 权限的 GitHub token。
        repo: owner/repo。
        branch: 目标分支。
        timeout: HTTP 超时秒数。

    Returns:
        成功提示。

    Raises:
        SyncError: token 缺失、权限不足或网络失败。
    """
    if not token:
        raise SyncError("未找到 GitHub token，请把 TW_GITHUB_TOKEN 写入 .cron.env")

    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/"
        f"toggle-fetch.yml/dispatches"
    )
    body = {"ref": branch, "inputs": {"enabled": "true" if enabled else "false"}}

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=build_headers(token), json=body)
    except httpx.HTTPError as exc:
        raise SyncError(f"网络请求失败：{exc}") from exc

    if resp.status_code == 204:
        action = "恢复" if enabled else "暂停"
        return f"已提交云端抓取「{action}」请求，约 10 秒后生效"
    raise SyncError(
        f"切换抓取状态失败：HTTP {resp.status_code} {resp.text[:200]}"
        "（需 PAT 具备 Actions: Read and write 权限）"
    )


def get_cloud_fetch_enabled(
    token: str,
    *,
    repo: str = DEFAULT_REPO,
    branch: str = "main",
    timeout: float = 20.0,
) -> bool | None:
    """从 GitHub 读取当前云端抓取开关状态。

    Args:
        token: GitHub token。
        repo: owner/repo。
        branch: 分支。
        timeout: HTTP 超时秒数。

    Returns:
        True/False 表示开关状态；None 表示文件不存在或解析失败。

    Raises:
        SyncError: 网络失败或权限错误。
    """
    url = (
        f"https://api.github.com/repos/{repo}/contents/"
        f"cloud_fetch_control.json"
    )
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(url, headers=build_headers(token), params={"ref": branch})
    except httpx.HTTPError as exc:
        raise SyncError(f"网络请求失败：{exc}") from exc

    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise SyncError(f"读取开关状态失败：HTTP {resp.status_code} {resp.text[:200]}")
    try:
        raw = base64.b64decode(resp.json()["content"]).decode("utf-8")
        return bool(json.loads(raw).get("enabled", True))
    except (KeyError, ValueError):
        return None
