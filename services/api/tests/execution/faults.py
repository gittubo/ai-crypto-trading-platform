"""Failure injection for the paper venue (T72). Lives under ``tests`` so that no production
module can reach it; ``app`` holds only the hook it plugs into."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.execution.venue_faults import AnswerPoint, OrderPoint


@dataclass
class Faults:
    """``fail``: raise this at that point. ``answer``: put this in place of the true one."""

    fail: dict[OrderPoint, Exception] = field(default_factory=dict)
    answer: dict[AnswerPoint, Callable[[Any], Any]] = field(default_factory=dict)
    reached: list[str] = field(default_factory=list)

    def at(self, point: OrderPoint) -> None:
        self.reached.append(point)
        if point in self.fail:
            raise self.fail[point]

    def alter[T](self, point: AnswerPoint, value: T) -> T:
        self.reached.append(point)
        altered: T = self.answer.get(point, lambda v: v)(value)
        return altered
