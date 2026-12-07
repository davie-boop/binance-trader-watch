"""交易员云端同步测试：数据规整与 workflow_dispatch 触发。"""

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


def test_push_traders_dispatches_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    """触发 sync-traders workflow，body 携带 ID 列表与别名映射。"""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    msg = push_traders(
        {"traders": [{"id": "111", "name": "甲"}, {"id": "222", "name": "乙"}], "current": "111"},
        "tok",
    )
    assert "已提交" in msg
    assert "sync-traders.yml/dispatches" in str(captured["url"])
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["ref"] == "main"
    inputs = body["inputs"]
    assert isinstance(inputs, dict)
    assert inputs["trader_ids"] == "111,222"
    assert json.loads(str(inputs["trader_labels"])) == {"111": "甲", "222": "乙"}


def test_push_traders_reports_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """权限不足时抛出可读错误。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Resource not accessible"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    with pytest.raises(SyncError, match="403"):
        push_traders({"traders": [{"id": "111", "name": "甲"}], "current": "111"}, "tok")


def test_pull_traders_decodes_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """从 base64 内容还原交易员列表。"""
    content = json.dumps({"traders": [{"id": "9", "name": "九"}], "current": "9"})
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"content": encoded})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    assert pull_traders("tok") == {"traders": [{"id": "9", "name": "九"}], "current": "9"}


def test_set_cloud_fetch_enabled_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    """暂停/恢复通过 toggle-fetch workflow 写入开关文件。"""
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)

    from trader_sync import set_cloud_fetch_enabled

    msg = set_cloud_fetch_enabled(False, "tok")
    assert "暂停" in msg
    assert "toggle-fetch.yml/dispatches" in str(captured["url"])
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["inputs"] == {"enabled": "false"}


def test_get_cloud_fetch_enabled_decodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """读取开关状态，文件不存在返回 None。"""
    from trader_sync import get_cloud_fetch_enabled

    content = json.dumps({"enabled": False})
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"content": encoded})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    assert get_cloud_fetch_enabled("tok") is False
