"""交易员云端同步测试：数据规整与 GitHub Contents API 交互。"""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from trader_sync import SyncError, normalize_traders, pull_traders, push_traders


def test_normalize_traders_filters_and_fixes_current() -> None:
    """只保留 id/name，current 非法时回退到第一位。"""
    data = {
        "traders": [
            {"id": "111", "name": "甲", "roi": 9},
            {"id": "", "name": "空"},
            {"id": "222"},
        ],
        "current": "不存在",
    }
    result = normalize_traders(data)
    assert result == {
        "traders": [{"id": "111", "name": "甲"}, {"id": "222", "name": "222"}],
        "current": "111",
    }


def test_normalize_traders_rejects_empty() -> None:
    """空列表拒绝同步，避免云端失去抓取目标。"""
    with pytest.raises(SyncError, match="为空"):
        normalize_traders({"traders": [], "current": ""})


def test_push_traders_creates_file_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """文件不存在时直接 PUT 创建，不带 sha。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(404, json={"message": "Not Found"})
        body = json.loads(request.content)
        assert "sha" not in body
        assert base64.b64decode(body["content"]).decode("utf-8").find("111") > 0
        return httpx.Response(201, json={"content": {"html_url": "https://github.com/x"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    url = push_traders({"traders": [{"id": "111", "name": "甲"}], "current": "111"}, "tok")
    assert url == "https://github.com/x"
    assert calls == ["GET", "PUT"]


def test_push_traders_updates_with_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    """文件存在时 PUT 必须带 sha，否则 GitHub 会拒绝。"""
    seen_sha: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"sha": "abc123", "content": ""})
        seen_sha.append(json.loads(request.content).get("sha"))
        return httpx.Response(200, json={"content": {"html_url": "https://github.com/y"}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    push_traders({"traders": [{"id": "111", "name": "甲"}], "current": "111"}, "tok")
    assert seen_sha == ["abc123"]


def test_pull_traders_decodes_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """从 base64 内容还原交易员列表。"""
    content = json.dumps({"traders": [{"id": "9", "name": "九"}], "current": "9"})
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"content": encoded})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    assert pull_traders("tok") == {"traders": [{"id": "9", "name": "九"}], "current": "9"}


def test_push_traders_reports_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """权限不足时抛出可读错误。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404, json={})
        return httpx.Response(403, json={"message": "Resource not accessible"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    with pytest.raises(SyncError, match="403"):
        push_traders({"traders": [{"id": "111", "name": "甲"}], "current": "111"}, "tok")
