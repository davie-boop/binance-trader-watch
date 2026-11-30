"""云端无状态抓取测试：验证首次初始化与跨运行去重。"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest

from trader_watcher.cloud import CloudState, run_cloud_fetch
from trader_watcher.config import Settings
from trader_watcher.models import OrderRecord


@pytest.fixture
def fake_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """用假数据源替换 KopyonSource，避免真实请求。"""

    class FakePage:
        def __init__(self, orders: list[OrderRecord]) -> None:
            self.items = orders

    class FakeSource:
        orders: ClassVar[list[OrderRecord]] = [
            OrderRecord.from_api(
                {
                    "symbol": f"COIN{i}USDT",
                    "side": "BUY",
                    "price": 100.0,
                    "quantity": 1.0,
                    "createdAt": 1795650989796 + i * 1000,
                    "updatedAt": 1795650989796 + i * 1000,
                    "orderType": "MARKET",
                }
            )
            for i in range(3)
        ]

        def __init__(self, config: object) -> None:
            pass

        async def fetch_orders(
            self,
            trader_id: str,
            *,
            cursor: str | None = None,
            rows: int = 20,
            start_time: int | None = None,
        ) -> FakePage:
            return FakePage(list(self.orders))

        async def fetch_closed_positions(
            self,
            trader_id: str,
            *,
            cursor: str | None = None,
            rows: int = 20,
            sort_by: str = "closed",
        ) -> FakePage:
            return FakePage([])

        async def aclose(self) -> None:
            pass

    from trader_watcher import cloud

    monkeypatch.setattr(cloud, "KopyonSource", FakeSource)
    # 关闭通知，避免真实推送
    monkeypatch.setattr(cloud, "build_notifier", lambda settings: None)


@pytest.mark.asyncio
async def test_cloud_fetch_initialize_then_only_new(
    tmp_path: Path, fake_source: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次运行只初始化不推送；第二次无新增；新增记录后才标记。"""
    state_path = str(tmp_path / "state.json")
    settings = Settings(trader_ids="t1", notify_channel="")

    first = await run_cloud_fetch(settings, state_path)
    assert first["initialized"] is False  # 报告的是运行前的状态
    assert CloudState.load(state_path).initialized is True
    assert len(CloudState.load(state_path).seen) == 3

    second = await run_cloud_fetch(settings, state_path)
    assert second["initialized"] is True
    assert second["new_orders"] == 0

    # 追加一条新订单后应识别为新增
    from trader_watcher import cloud

    cloud.KopyonSource.orders.insert(
        0,
        OrderRecord.from_api(
            {
                "symbol": "NEWUSDT",
                "side": "BUY",
                "price": 1.0,
                "quantity": 1.0,
                "createdAt": 1795650989796 + 999999,
                "updatedAt": 1795650989796 + 999999,
                "orderType": "MARKET",
            }
        ),
    )
    third = await run_cloud_fetch(settings, state_path)
    assert third["new_orders"] == 1


@pytest.mark.asyncio
async def test_multi_traders_initialize_silently_then_push_with_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新交易员首次只记录不推历史；之后新记录合并为一条汇总消息，别名作为小节标题。"""
    from trader_watcher import cloud
    from trader_watcher.notifier import NotifyMessage

    def make_order(symbol: str, ts: int = 1795650989796) -> OrderRecord:
        return OrderRecord.from_api(
            {
                "symbol": symbol,
                "side": "BUY",
                "price": 1.0,
                "quantity": 1.0,
                "createdAt": ts,
                "updatedAt": ts,
                "orderType": "MARKET",
            }
        )

    class FakePage:
        def __init__(self, items: list[OrderRecord]) -> None:
            self.items = items

    class FakeSource:
        orders: ClassVar[dict[str, list[OrderRecord]]] = {
            "t1": [make_order("T1USDT")],
            "t2": [make_order("T2USDT")],
        }

        def __init__(self, config: object) -> None:
            pass

        async def fetch_orders(
            self,
            trader_id: str,
            *,
            cursor: str | None = None,
            rows: int = 20,
            start_time: int | None = None,
        ) -> FakePage:
            return FakePage(list(self.orders.get(trader_id) or []))

        async def fetch_closed_positions(
            self, trader_id: str, *, cursor: str | None = None, rows: int = 20, sort_by: str = "closed"
        ) -> FakePage:
            return FakePage([])

        async def aclose(self) -> None:
            pass

    sent: list[NotifyMessage] = []

    class FakeNotifier:
        async def send(self, message: NotifyMessage) -> str:
            sent.append(message)
            return "ok"

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cloud, "KopyonSource", FakeSource)
    monkeypatch.setattr(cloud, "build_notifier", lambda settings: FakeNotifier())

    state_path = str(tmp_path / "state.json")
    settings = Settings(
        trader_ids="t1,t2",
        notify_channel="pushplus",
        trader_labels='{"t1":"交易员一","t2":"交易员二"}',
    )

    first = await run_cloud_fetch(settings, state_path)
    assert first["traders"] == 2
    assert first["new_traders"] == 2
    assert not sent  # 首次静默，不推历史
    state = cloud.CloudState.load(state_path)
    assert state.initialized_traders == ["t1", "t2"]
    assert len(state.seen) == 2

    # 新单时间戳必须晚于首轮水位，否则会被「只推新成交」规则挡住
    FakeSource.orders["t1"].insert(0, make_order("NEW1USDT", 1795650989796 + 1000))
    FakeSource.orders["t2"].insert(0, make_order("NEW2USDT", 1795650989796 + 1000))
    second = await run_cloud_fetch(settings, state_path)
    assert second["new_orders"] == 2
    assert len(sent) == 1  # 两位交易员合并为一条汇总消息
    assert sent[0].title.startswith("交易汇总")
    assert "#### 交易员一（t1）" in sent[0].content
    assert "#### 交易员二（t2）" in sent[0].content
    assert "NEW1USDT" in sent[0].content
    assert "NEW2USDT" in sent[0].content


@pytest.mark.asyncio
async def test_watermark_blocks_old_orders_even_if_uid_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """水位是主防线：uid 被挤出 seen 后，旧成交时间仍不会触发推送。"""
    from trader_watcher import cloud
    from trader_watcher.notifier import NotifyMessage

    OLD = 1795650989796
    NEW = OLD + 60000

    def make_order(symbol: str, ts: int) -> OrderRecord:
        return OrderRecord.from_api(
            {
                "symbol": symbol,
                "side": "BUY",
                "price": 1.0,
                "quantity": 1.0,
                "createdAt": ts,
                "updatedAt": ts,
                "orderType": "MARKET",
            }
        )

    class FakePage:
        def __init__(self, items: list[OrderRecord]) -> None:
            self.items = items

    class FakeSource:
        orders: ClassVar[list[OrderRecord]] = [make_order("OLDUSDT", OLD)]

        def __init__(self, config: object) -> None:
            pass

        async def fetch_orders(self, trader_id: str, **kwargs: object) -> FakePage:
            return FakePage(list(self.orders))

        async def fetch_closed_positions(self, trader_id: str, **kwargs: object) -> FakePage:
            return FakePage([])

        async def aclose(self) -> None:
            pass

    sent: list[NotifyMessage] = []

    class FakeNotifier:
        async def send(self, message: NotifyMessage) -> str:
            sent.append(message)
            return "ok"

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cloud, "KopyonSource", FakeSource)
    monkeypatch.setattr(cloud, "build_notifier", lambda settings: FakeNotifier())

    state_path = str(tmp_path / "state.json")
    settings = Settings(trader_ids="t1", notify_channel="pushplus", trader_labels='{"t1":"测试"}')

    # 首轮：初始化水位 = OLD
    first = await run_cloud_fetch(settings, state_path)
    assert first["new_traders"] == 1
    assert not sent

    # 第二轮：模拟 seen 被清空（uid 全部被挤出），订单仍是同一批旧单
    state = cloud.CloudState.load(state_path)
    state.seen = []
    state.save(state_path)

    second = await run_cloud_fetch(settings, state_path)
    assert second["new_orders"] == 0  # 水位挡住，不会重复推
    assert not sent

    # 第三轮：出现真正的新成交（时间晚于水位）
    FakeSource.orders.insert(0, make_order("NEWUSDT", NEW))
    third = await run_cloud_fetch(settings, state_path)
    assert third["new_orders"] == 1
    assert len(sent) == 1
    assert "NEWUSDT" in sent[0].content
    assert "OLDUSDT" not in sent[0].content


@pytest.mark.asyncio
async def test_legacy_state_migrates_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧状态文件没有水位字段时，首轮静默初始化，不推一堆历史。"""
    from trader_watcher import cloud
    from trader_watcher.notifier import NotifyMessage

    class FakePage:
        def __init__(self, items: list[OrderRecord]) -> None:
            self.items = items

    class FakeSource:
        def __init__(self, config: object) -> None:
            pass

        async def fetch_orders(self, trader_id: str, **kwargs: object) -> FakePage:
            return FakePage(
                [
                    OrderRecord.from_api(
                        {
                            "symbol": "HISTUSDT",
                            "side": "BUY",
                            "price": 1.0,
                            "quantity": 1.0,
                            "createdAt": 1795650989796,
                            "updatedAt": 1795650989796,
                            "orderType": "MARKET",
                        }
                    )
                ]
            )

        async def fetch_closed_positions(self, trader_id: str, **kwargs: object) -> FakePage:
            return FakePage([])

        async def aclose(self) -> None:
            pass

    sent: list[NotifyMessage] = []

    class FakeNotifier:
        async def send(self, message: NotifyMessage) -> str:
            sent.append(message)
            return "ok"

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cloud, "KopyonSource", FakeSource)
    monkeypatch.setattr(cloud, "build_notifier", lambda settings: FakeNotifier())

    state_path = tmp_path / "state.json"
    # 模拟旧文件：只有 initialized_traders，没有 last_seen_ts
    state_path.write_text(
        '{"seen": [], "initialized": true, "initialized_traders": ["t1"], "updated_at": ""}',
        encoding="utf-8",
    )
    settings = Settings(trader_ids="t1", notify_channel="pushplus")
    result = await run_cloud_fetch(settings, str(state_path))

    assert result["new_orders"] == 0
    assert not sent
    state = cloud.CloudState.load(str(state_path))
    assert state.last_seen_ts["t1"] > 0
