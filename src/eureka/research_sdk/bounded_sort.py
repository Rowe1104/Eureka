"""Installed, deterministic integer sorting subject. Only finite data operations are accepted."""

from typing import Literal

Order = Literal["ascending", "descending", "adjacent_swap"]
ORDERS: tuple[Order, ...] = ("ascending", "descending", "adjacent_swap")
SUBJECT = "integer-insertion-sort@1"


def measure(length: int, order: Order) -> int:
    """Count actual key comparisons while sorting a locally generated permutation."""
    if type(length) is not int or not 2 <= length <= 16 or order not in ORDERS:
        raise ValueError("invalid sorting condition")
    items = list(range(length))
    if order == "descending":
        items.reverse()
    elif order == "adjacent_swap":
        items[-2], items[-1] = items[-1], items[-2]
    comparisons = 0
    for index in range(1, length):
        value = items[index]
        offset = index
        while offset:
            comparisons += 1
            if items[offset - 1] <= value:
                break
            items[offset] = items[offset - 1]
            offset -= 1
        items[offset] = value
    return comparisons
