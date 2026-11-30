"""订单抓取调用次数测试：默认单次省额度，thorough 才双拉。"""

from __future__ import annotations

from typing import Any

import pytest

from trader_watcher.live import collect_recent_orders
from trader_watcher.models import OrderRecord


def make_order(symbol: str, created: int, updated: int) -> OrderRecord:
    """构造一条订单记录（时间戳为毫秒）。"""
    return OrderRecord.from_api(
        {
            "symbol": symbol,
            "side": "BUY",
            "price": 1.0,
            "quantity": 1.0,
            "createdAt": created,
            "updatedAt": updated,
            "orderType": "MARKET",
        }
    )


class FakePage:
    """模拟数据源返回的分页结果。"""

    def __init__(self, items: list[OrderRecord]) -> None:
        self.items = items
        self.total = len(items)
        self.next_cursor = None


class CountingSource:
    """记录 fetch_orders 的调用次数与参数。"""

    def __init__(self, items: list[OrderRecord]) -> None:
        self.items = items
        self.calls: list[dict[str, Any]] = []

    async def fetch_orders(self, trader_id: str, **kwargs: Any) -> FakePage:
        """返回全部模拟订单，并记录调用参数。"""
        self.calls.append(kwargs)
        return FakePage(list(self.items))


@pytest.mark.asyncio
async def test_default_single_fetch_with_lookback() -> None:
    """默认只调用一次，且带 start_time 回看窗口。"""
    items = [make_order("AUSDT", 1000, 3000), make_order("BUSDT", 2000, 2000)]
    source = CountingSource(items)

    result = await collect_recent_orders(source, "t1", 20)

    assert len(source.calls) == 1
    assert "start_time" in source.calls[0]
    assert [o.symbol for o in result] == ["AUSDT", "BUSDT"]  # 按 updated_at 倒序


@pytest.mark.asyncio
async def test_thorough_double_fetch() -> None:
    """thorough=True 时调用两次（默认页 + 回看页）。"""
    items = [make_order("AUSDT", 1000, 3000)]
    source = CountingSource(items)

    result = await collect_recent_orders(source, "t1", 20, thorough=True)

    assert len(source.calls) == 2
    assert "start_time" not in source.calls[0]
    assert "start_time" in source.calls[1]
    assert len(result) == 1


@pytest.mark.asyncio
async def test_limit_applied() -> None:
    """结果按 limit 截断。"""
    items = [make_order(f"C{i}USDT", i, i) for i in range(5)]
    source = CountingSource(items)
    result = await collect_recent_orders(source, "t1", 2)
    assert len(result) == 2
    assert result[0].symbol == "C4USDT"
