"""
broker.py — What the agent needs from any broker.

The rest of the agent knows only this file. PaperBroker follows it today and DhanBroker
will later, so switching from paper to live changes one line and no logic.
"""
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from agent.models import Fill, Order, Position


class BrokerError(Exception):
    """The broker refused the request."""


class BrokerStatus(StrEnum):
    OPEN = "open"
    PART_FILLED = "part_filled"
    FILLED = "filled"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


@dataclass(frozen=True)
class BrokerOrder:
    """An order as the broker sees it."""
    broker_order_id: str
    client_id: str
    status: BrokerStatus
    fills: tuple[Fill, ...] = ()
    reason: str = ""  # why it was rejected or expired


class Broker(Protocol):
    def submit(self, order: Order) -> str:
        """Send the order once and return the broker's ID. Accepted does not mean filled."""

    def find(self, client_id: str) -> BrokerOrder | None:
        """Look an order up by our ID. None means the broker never received it."""

    def cancel(self, broker_order_id: str) -> None:
        """Cancel what has not been filled yet."""

    def positions(self) -> list[Position]:
        """Shares held now."""

    def cash_paise(self) -> int:
        """Money in the account now."""
