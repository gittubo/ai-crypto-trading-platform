"""Trading-mode safety policy.

This module is the single source of truth for whether live trading is possible.

Design (see docs/ADR/0002-live-trading-safety-baseline.md):

* ``LIVE_TRADING_SUPPORTED`` is a code constant, not configuration. No environment
  variable, database row, API call or UI toggle can change it. Enabling live trading
  requires a reviewed code change made after the Milestone 9 readiness review.
* While it is ``False``, configuration validation rejects every live mode, so the
  application refuses to start rather than silently downgrading.
* ``require_live_trading_permitted`` is the gate any future order-placement path must
  call. Today it always raises.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class TradingMode(StrEnum):
    """Operating modes from PRODUCT_BLUEPRINT section 3.2."""

    RESEARCH = "research"
    BACKTEST = "backtest"
    PAPER = "paper"
    LIVE_ASSISTED = "live_assisted"
    LIVE_AUTONOMOUS = "live_autonomous"

    @property
    def is_live(self) -> bool:
        return self in LIVE_MODES


LIVE_MODES: Final[frozenset[TradingMode]] = frozenset(
    {TradingMode.LIVE_ASSISTED, TradingMode.LIVE_AUTONOMOUS}
)

DEFAULT_TRADING_MODE: Final[TradingMode] = TradingMode.PAPER

# Hard, code-level switch. Changing this is a governance event, not a config change.
LIVE_TRADING_SUPPORTED: Final[bool] = False


class LiveTradingDisabledError(RuntimeError):
    """Raised whenever something asks for live trading while it is not permitted."""


def validate_trading_mode(mode: TradingMode) -> TradingMode:
    """Reject live modes in a build where live trading is not supported."""
    if mode.is_live and not LIVE_TRADING_SUPPORTED:
        raise LiveTradingDisabledError(
            f"TRADING_MODE={mode.value!r} is not available in this build: live trading is "
            "disabled until the Milestone 9 readiness review. Use 'research', 'backtest' "
            "or 'paper'."
        )
    return mode


def is_live_trading_permitted(mode: TradingMode) -> bool:
    """True only if every live-trading precondition holds. Currently always False."""
    return LIVE_TRADING_SUPPORTED and mode.is_live


def require_live_trading_permitted(mode: TradingMode) -> None:
    """Gate for any code path that could send a real order. Fails closed."""
    if not is_live_trading_permitted(mode):
        raise LiveTradingDisabledError(
            f"Live order placement refused (trading_mode={mode.value!r}, "
            f"live_trading_supported={LIVE_TRADING_SUPPORTED})."
        )
