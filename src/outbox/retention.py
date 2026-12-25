"""Pure retention policy; database guards and scheduling live elsewhere."""

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class PayloadRetentionPolicy:
    # Required explicitly: do not silently choose an operational retention window.
    dead_retention: timedelta

    def __post_init__(self) -> None:
        if self.dead_retention <= timedelta(0):
            raise ValueError("Dead payload retention must be positive")

    def dead_before(self, now: datetime) -> datetime:
        """Every dead delivery must have received its full recovery window."""
        if now.utcoffset() is None:
            raise ValueError("Retention timestamps must be timezone-aware")
        return now - self.dead_retention
