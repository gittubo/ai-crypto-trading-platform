"""The paper-only guard (ADR 0010 §1): no order reaches a live venue in this build."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import pytest

from app.core import safety
from app.core.safety import LiveTradingDisabledError, TradingMode
from app.execution.adapter import ExecutionAdapter, require_paper
from app.execution.types import OrderRequest, VenueFill, VenueOrder


@dataclass
class FakeAdapter:
    live: bool
    name: str = "fake"
    account_id: str = "legacy"

    async def place(self, request: OrderRequest) -> VenueOrder:
        raise NotImplementedError

    async def lookup(self, client_order_id: str) -> VenueOrder | None:
        raise NotImplementedError

    async def cancel(self, client_order_id: str) -> VenueOrder:
        raise NotImplementedError

    async def fills(self, client_order_id: str) -> list[VenueFill]:
        raise NotImplementedError

    async def open_orders(self) -> list[VenueOrder]:
        raise NotImplementedError

    async def holdings(self) -> dict[str, Decimal]:
        raise NotImplementedError


def test_a_paper_adapter_in_paper_mode_passes() -> None:
    adapter: ExecutionAdapter = FakeAdapter(live=False)
    require_paper(adapter, TradingMode.PAPER)


@pytest.mark.parametrize("mode", list(TradingMode))
def test_a_live_adapter_is_refused_in_every_mode(mode: TradingMode) -> None:
    with pytest.raises(LiveTradingDisabledError):
        require_paper(FakeAdapter(live=True), mode)


def test_a_live_adapter_is_refused_even_if_the_live_gate_ever_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(safety, "LIVE_TRADING_SUPPORTED", True)
    with pytest.raises(LiveTradingDisabledError, match="M7 trades on paper"):
        require_paper(FakeAdapter(live=True), TradingMode.LIVE_ASSISTED)


@pytest.mark.parametrize("mode", [m for m in TradingMode if m is not TradingMode.PAPER])
def test_orders_are_sent_only_in_paper_mode(mode: TradingMode) -> None:
    with pytest.raises(LiveTradingDisabledError):
        require_paper(FakeAdapter(live=False), mode)
