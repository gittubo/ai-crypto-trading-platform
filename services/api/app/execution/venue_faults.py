"""The hook through which tests make the paper venue fail (design §11, T72; plan PH-1).

Only the shape is here. No module under ``app`` implements it or passes one, and no setting
reaches it: ``tests/test_architecture.py`` checks that. Without one the venue behaves as if
this module did not exist.
"""

from __future__ import annotations

from typing import Literal, Protocol

OrderPoint = Literal["place_before", "place_after", "cancel_before", "cancel_after"]
AnswerPoint = Literal["lookup", "balances", "open_orders", "fills", "venue_status"]


class VenueFaults(Protocol):
    def at(self, point: OrderPoint) -> None:
        """Called before the venue has seen a request, and after it has acted on it. May
        raise what a real link or venue would."""
        ...

    def alter[T](self, point: AnswerPoint, value: T) -> T:
        """Called with the true answer; returns the one the caller gets."""
        ...
