"""回复轮次状态：owner-only 水位、注入/输出状态与可取消任务句柄。"""
from __future__ import annotations

from dataclasses import dataclass, field
import time
import uuid


@dataclass
class TurnRecord:
    scene_key: str
    owner_sender: str
    event: object
    kind: str = "ordinary"
    state: str = "ready_inject"
    created_at: float = field(default_factory=time.monotonic)
    injected_at: float | None = None
    output_ready_at: float | None = None
    cancel_reason: str = ""
    runner: object | None = None
    task: object | None = None
    generation: int = 0
    turn_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def cancelled(self) -> bool:
        return self.state in {"cancelled", "expired", "blocked"}

    @property
    def output_ready(self) -> bool:
        return self.output_ready_at is not None or self.state == "output_ready"

    def mark_injected(self, now: float) -> None:
        if self.injected_at is None:
            self.injected_at = now
        if not self.cancelled:
            self.state = "injected"

    def mark_output_ready(self, now: float) -> None:
        if self.cancelled:
            return
        self.output_ready_at = now
        self.state = "output_ready"

    def mark_cancelled(self, reason: str) -> None:
        if self.cancelled:
            return
        self.state = "cancelled"
        self.cancel_reason = str(reason or "cancelled")
