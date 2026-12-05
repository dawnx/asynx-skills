"""Customer charges share LLMAPI's CNY balance: 1 credit = 1 CNY.

Older task records mislabeled this same numeric amount as USD. This projection
is only for customer quotes and bills, never provider costs or partner bills.
"""
from __future__ import annotations

from typing import Any


def customer_currency(value: Any) -> str:
    return "CREDITS" if value in (None, "", "USD", "CREDITS") else str(value)


def customer_amounts(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {**value, "currency": customer_currency(value.get("currency"))}
