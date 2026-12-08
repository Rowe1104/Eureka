"""Public experiment vocabulary and trusted planning rules for the installed finite counter."""

from uuid import UUID

from eureka.counter_experiment import conditions, plan
from eureka.dare.agenda_contracts import Direction, Discriminator
from eureka.dare.domain.authority import Rejected
from eureka.dare.research_foundation import ExperimentPlan, Forecast

PLANNER = "agenda-counter@1"
TOTAL_RESOURCES = {"action": 300, "world_tick": 9750}
DISCRIMINATOR = Discriminator(
    intervention="Run the intact counter on each input length from 3 through 62",
    control="Pair each length with increment removed, sham, restored, and capped after two items",
    measurement="Final integer counter value, with each prediction specified at length 3",
    stop_condition="Run the 300 assigned arms once or stop on terminal task failure",
)
CONSTANT = "Constant final value across lengths 3 through 62"
PROPORTIONAL = "Final value proportional to length across lengths 3 through 62"


def method_description() -> str:
    return (
        "For the approved counter_panel method, the installed experiment fields are "
        + DISCRIMINATOR.model_dump_json()
        + ". Hypothesis predictions are integer totals at length 3. Supported hypothesis scope "
        + f"values are {CONSTANT!r} and {PROPORTIONAL!r}. A proportional anchor must be divisible "
        + "by 3. Total cost across primary and independent repeat: 300 action, 9750 world_tick. "
        + "Other experiments require another approved implementation."
    )


def selected_counter_plan(item: Direction, hypothesis: UUID, review: UUID) -> ExperimentPlan:
    if item.experiment != DISCRIMINATOR:
        raise Rejected("counter_experiment_unavailable")
    forecasts = []
    for explanation in item.hypotheses:
        value = explanation.prediction
        if explanation.scope == CONSTANT:
            forecasts.append({c.id: value for c in conditions()})
        elif explanation.scope == PROPORTIONAL and value % 3 == 0:
            forecasts.append({c.id: value // 3 * c.features["input"] for c in conditions()})
        else:
            raise Rejected("counter_forecast_unavailable")
    return plan(
        hypothesis,
        review,
        Forecast(
            effect=None,
            predictions=forecasts[0],
            alternative_predictions=(forecasts[1],),
            falsifiers={},
        ),
    ).model_copy(
        update={
            "predictions": (
                "Exact agenda forecasts by input length; each numerical anchor is the final value at length 3.",
            )
        }
    )
