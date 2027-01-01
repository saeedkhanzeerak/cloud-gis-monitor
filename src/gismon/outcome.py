"""The result of one check."""

from dataclasses import dataclass, field
from typing import Any

UP, DEGRADED, DOWN, UNKNOWN = "up", "degraded", "down", "unknown"
SEVERITY = {UP: 0, UNKNOWN: 1, DEGRADED: 2, DOWN: 3}


@dataclass
class Outcome:
    status: str
    message: str = ""
    latency_ms: float | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def worsen(self, status: str, message: str) -> None:
        """Lower the status, keeping every reason."""
        self.message = f"{self.message}; {message}" if self.message else message
        if SEVERITY[status] > SEVERITY[self.status]:
            self.status = status


def worst(statuses) -> str:
    return max(statuses, key=SEVERITY.__getitem__, default=UNKNOWN)
