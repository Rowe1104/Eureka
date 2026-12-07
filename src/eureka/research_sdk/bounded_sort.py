"""Installed, deterministic integer sorting subject. Only finite data operations are accepted."""

from typing import Literal

Order = Literal["ascending", "descending", "adjacent_swap"]
ORDERS: tuple[Order, ...] = ("ascending", "descending", "adjacent_swap")
SUBJECT = "integer-insertion-sort@1"


def measure(length: int, order: Order) -> int:
    """Count actual key comparisons while sorting a locally generated permutation."""
    return _comparisons(list(ordered_ranks(length, order)))


def ordered_ranks(length: int, order: Order) -> tuple[int, ...]:
    if type(length) is not int or not 2 <= length <= 16 or order not in ORDERS:
        raise ValueError("invalid sorting condition")
    items = list(range(length))
    if order == "descending":
        items.reverse()
    elif order == "adjacent_swap":
        items[-2], items[-1] = items[-1], items[-2]
    return tuple(items)


def validate_ranks(ranks: tuple[int, ...]) -> tuple[int, ...]:
    if (
        not 2 <= len(ranks) <= 16
        or any(type(rank) is not int for rank in ranks)
        or set(ranks) != set(range(len(ranks)))
    ):
        raise ValueError("expected a permutation of relative ranks 0 through length - 1")
    return ranks


def measure_permutation(ranks: tuple[int, ...]) -> int:
    """Count the same key comparisons on validated, explicitly supplied ranks."""
    return _comparisons(list(validate_ranks(ranks)))


def _comparisons(items: list[int]) -> int:
    comparisons = 0
    for index in range(1, len(items)):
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
