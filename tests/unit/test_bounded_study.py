from itertools import product
from uuid import uuid4

import pytest
from pydantic import ValidationError

from eureka.dare.bounded_contracts import Proposal, Reading, Trial, UsageReceipt
from eureka.dare.practice_contracts import PracticeInput
from eureka.research_sdk.bounded_sort import ORDERS, measure, measure_permutation, ordered_ranks


def test_installed_program_with_all_permitted_inputs() -> None:
    for n, order in product(range(2, 17), ORDERS):
        expected = {
            "ascending": n - 1,
            "descending": n * (n - 1) // 2,
            "adjacent_swap": n - 1 + int(n > 2),
        }
        assert measure(n, order) == expected[order]
        assert measure_permutation(ordered_ranks(n, order)) == expected[order]
    for length in (True, 1, 17):
        with pytest.raises(ValueError):
            measure(length, "ascending")


@pytest.mark.parametrize("ranks", [(0, 1), (2, 0, 3, 1), (1, 3, 0, 2), tuple(range(1, 16)) + (0,)])
def test_explicit_permutation_counts_comparisons(ranks: tuple[int, ...]) -> None:
    # Each earlier greater key is compared, then a smaller key stops the scan if one exists.
    expected = sum(
        sum(prior > key for prior in ranks[:index]) + any(prior < key for prior in ranks[:index])
        for index, key in enumerate(ranks)
    )
    assert measure_permutation(ranks) == expected


@pytest.mark.parametrize(
    "ranks", [(0,), tuple(range(17)), (0, 0), (-1, 0), (0, 2), (0, True), (0, 1.0)]
)
def test_practice_rejects_invalid_ranks(ranks: tuple[int, ...]) -> None:
    with pytest.raises(ValueError):
        measure_permutation(ranks)
    with pytest.raises(ValidationError):
        PracticeInput.model_validate(
            {
                "purpose": "development_practice",
                "slot": uuid4(),
                "ranks": ranks,
                "predictions": {"primary": 1, "rival": 2},
            }
        )


def test_proposal_cannot_select_code_or_indistinguishable_predictions() -> None:
    with pytest.raises(ValidationError):
        Trial.model_validate({"length": 5, "order": "ascending", "code": "extra"})
    trial = Trial(length=4, order="descending")
    with pytest.raises(ValidationError):
        Proposal(
            question="Which prediction fits?",
            explanation="A",
            rival="B",
            trial=trial,
            predicted=3,
            rival_predicted=3,
            falsifier="a different count",
        )
    with pytest.raises(ValidationError):
        Reading(trial=trial, comparisons=True)


def test_settlement_needs_real_scope_and_meter() -> None:
    receipt = dict(
        request_ref=uuid4(),
        channel="product_gpt",
        disposition="not_sent",
        model=None,
        account_ref=None,
        coverage_ref=None,
        provider_receipt_ref=None,
        input_tokens=0,
        output_tokens=0,
        incremental_cost=0,
    )
    assert UsageReceipt.model_validate(receipt).incremental_cost == 0
    for disposition in ("settled", "unknown"):
        with pytest.raises(ValidationError):
            UsageReceipt.model_validate({**receipt, "disposition": disposition})
