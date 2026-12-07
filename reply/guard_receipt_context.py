"""当前轮工具回执：只保留 status/receipt_id/summary，不注入全量账本。"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Iterable


@dataclass(frozen=True)
class ToolReceipt:
    tool: str
    status: str
    receipt_id: str = ""
    summary: str = ""
    category: str = ""
    at: float = 0.0


def compact_receipts(raw: Iterable[Any], *, max_items: int = 3,
                     max_summary: int = 120) -> list[ToolReceipt]:
    """只取当前轮、最近的少量回执，字段最小化。"""
    items: list[ToolReceipt] = []
    for item in raw or ():
        if isinstance(item, ToolReceipt):
            receipt = item
        elif isinstance(item, dict):
            receipt = ToolReceipt(
                tool=str(item.get("tool") or "")[:80],
                status=str(item.get("status") or "")[:20],
                receipt_id=str(item.get("receipt_id") or item.get("id") or "")[:80],
                summary=str(item.get("summary") or "")[:max_summary],
                category=str(item.get("category") or "")[:20],
                at=float(item.get("at") or 0),
            )
        else:
            continue
        if receipt.tool and receipt.status:
            items.append(receipt)
    items.sort(key=lambda item: item.at)
    return items[-max_items:]


def render_receipt_context(raw: Iterable[Any], *, max_items: int = 3,
                           max_summary: int = 120) -> str:
    """渲染一行紧凑回执；没有回执返回空串。"""
    receipts = compact_receipts(raw, max_items=max_items, max_summary=max_summary)
    if not receipts:
        return ""
    payload = [
        {
            "id": item.receipt_id,
            "tool": item.tool,
            "status": item.status,
            "summary": item.summary,
        }
        for item in receipts
    ]
    return "receipts: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
