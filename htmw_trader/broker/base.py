from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Position:
    symbol: str
    shares: int
    avg_cost: float = 0.0
    market_value: float = 0.0


@dataclass
class Order:
    symbol: str
    side: str          # buy | sell
    qty: int
    type: str          # market | limit | stop
    price: float | None = None
    duration: str = "day"   # day | gtc
    id: str = ""


@dataclass
class Account:
    equity: float
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)

    @property
    def exposure(self) -> float:
        return sum(p.market_value or p.shares * p.avg_cost for p in self.positions.values())


class Broker(ABC):
    dry_run: bool = False

    @abstractmethod
    def account(self) -> Account: ...

    @abstractmethod
    def open_orders(self) -> list[Order]: ...

    @abstractmethod
    def place_order(self, order: Order) -> bool: ...

    @abstractmethod
    def cancel_orders(self, symbol: str) -> int: ...
