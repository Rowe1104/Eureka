"""Research protocol selection, proposal construction and frozen EVP method binding."""

import json
from copy import deepcopy
from typing import Any, Literal
from uuid import UUID

from eureka import paired_counter
from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.research import Explanation, Proposal, Step, known_condition
from eureka.research_sdk import evp
from eureka.research_sdk.analyzer_v1 import digest

Release = Literal["behavior", "mechanism"]
Stage = Literal["prepare", "confirm", "follow"]


class ResearchProtocol:
    """An installed signed release selected for future proposals, never a global default."""

    def __init__(self, release: Release) -> None:
        if release not in evp.RELEASES:
            raise Rejected("unknown_research_protocol")
        self._bundle: dict[str, Any] = json.loads(
            (evp.ROOT / (release + ".json")).read_text("utf8")
        )
        self._bundle["engine"] = evp.ENGINE.read_text("utf8")
        evp.verify(self._bundle)
        if self._bundle["manifest"]["plugin_version"] != evp.RELEASES[release]:
            raise Rejected("invalid_research_binding")

    @property
    def question(self) -> str:
        return str(self._bundle["recipe"]["question"])

    def proposal(self, stage: Stage, source: UUID, *, snapshot: UUID | None = None) -> Proposal:
        recipe = self._bundle["recipe"]
        if stage not in ("prepare", "confirm", "follow") or (snapshot and stage != "confirm"):
            raise Rejected("invalid_protocol_stage")
        steps = tuple(
            Step(
                name,
                name,
                "obs@1",
                60,
                dict.fromkeys(("action", "world_tick"), 3 if stage == "confirm" else 2),
                tuple(deps),
                phase="formal" if stage == "confirm" else "pilot",
                snapshot=snapshot,
            )
            for name, deps in recipe[stage]
        )
        return Proposal(
            recipe["question"],
            (source,),
            tuple(Explanation(*pair) for pair in recipe["explanations"]),
            recipe["discriminator"],
            steps,
            reason=recipe["metric"] + "." + stage,
        )

    def archive(self, project: UUID, measurement: dict[str, Any]) -> dict[str, Any]:
        """Bind the analyzer and its signed recipe alongside the common frozen scorer."""
        arc = deepcopy(measurement)
        paired_counter.validate(arc, {"protocol": arc["protocol"]})
        code = self._bundle["manifest"]["image_sha256"]
        arc["plan"]["analysis_code_ref"] = code
        arc["objects"][code] = self._bundle["recipe"]["metric"]
        arc["research_method"] = deepcopy(self._bundle)
        arc["research_project"] = str(project)
        return arc


class FrozenMethod:
    """DARE ConfirmationMethod adapter for a single project and optional exact snapshot."""

    record_receipt = False

    def truth(self, key: bytes, project: UUID, source: UUID) -> int:
        return paired_counter.truth(key, project, source)

    def __init__(self, project: UUID, snapshot: UUID | None = None) -> None:
        self.project = project
        self.snapshot = snapshot

    def validate(self, archive: dict[str, Any], package: dict[str, Any]) -> None:
        try:
            bundle = archive["research_method"]
            evp.verify(bundle)
            code = archive["plan"]["analysis_code_ref"]
            recipe = bundle["recipe"]
            if (
                archive["research_project"] != str(self.project)
                or (self.snapshot is not None and package["snapshot"] != str(self.snapshot))
                or code != bundle["manifest"]["image_sha256"]
                or archive["objects"][code] != recipe["metric"]
                or package["question"] != recipe["question"]
                or package["discriminator"] != recipe["discriminator"]
                or package["task_type"] != recipe["confirm"][0][0]
                or archive["miss_credit_bp"] != 0
                or len(archive["objects"][archive["plan"]["sampling_plan_ref"]]) > 256
            ):
                raise Rejected("invalid_research_binding")
            # Reuse the archived paired-counter validator for the shared binary measurement
            # contract. The signed analyzer above owns the separate analysis-code binding.
            measurement = {
                **archive,
                "objects": {**archive["objects"], code: "paired-counter-difference@1"},
            }
            paired_counter.validate(measurement, package)
        except (KeyError, TypeError, ValueError) as exc:
            raise Rejected("invalid_research_binding") from exc

    def analyze(self, inputs: list[dict[str, Any]], archive: dict[str, Any]) -> dict[str, Any]:
        if self.snapshot is None:
            raise Rejected("freeze_required")
        plan, objects = archive["plan"], archive["objects"]
        code = plan["analysis_code_ref"]
        snap = str(self.snapshot)
        rules = {
            **objects[plan["effect_rule_ref"]],
            **objects[plan["error_control_ref"]],
            "unit_rule_ref": plan["unit_rule_ref"],
        }
        bundle = archive["research_method"]
        materials: dict[str, Any] = {snap: rules, code: bundle["recipe"]}
        observed: list[str] = []
        terminated: list[str] = []
        population = []
        exclusions = {}
        included = 0
        registered = objects[plan["sampling_plan_ref"]]
        conditions = objects[archive["bindings"]["conditions"]]
        if len(inputs) != 2 * len(registered):
            raise Rejected("evp_population_mismatch")
        for ordinal, (left, right) in enumerate(zip(inputs[::2], inputs[1::2], strict=True)):
            slot = registered[ordinal]
            if (
                (left["arm"], right["arm"]) != ("control", "candidate")
                or left["ordinal"] != ordinal
                or right["ordinal"] != ordinal
                or left["unit"] != right["unit"]
                or (left["reason"] is None) != (right["reason"] is None)
            ):
                raise Rejected("evp_invalid_pair")
            pair = []
            for row in (left, right):
                if row["unit"] != slot["unit"] or row["source"] != slot["source"]:
                    raise Rejected("evp_population_mismatch")
                if row["reason"] is None and (
                    slot["history"] != "sealed"
                    or row["reference"] != slot["factors"]
                    or any(
                        row["factors"].get(k) != v
                        for k, v in conditions.items()
                        if k != "independent" and k not in conditions["independent"]
                    )
                    or any(
                        not known_condition(row["factors"].get(k))
                        or not known_condition(slot["factors"].get(k))
                        or row["factors"][k].strip() == slot["factors"][k].strip()
                        for k in conditions["independent"]
                    )
                ):
                    raise Rejected("evp_incomparable_conditions")
                ref = row["sample"]
                pair.append(ref)
                materials[ref] = {"reason": row["reason"], "hit": row["hit"]}
                if row["reason"] is None:
                    if row["hit"] not in (0, 1) or row["action"] is None:
                        raise Rejected("evp_missing_score")
                    observed.append(ref)
                else:
                    terminated.append(ref)
                    exclusions[ref] = row["reason"]
            included += int(left["reason"] is None)
            population.append(pair)
        roster = digest(population)
        materials[roster] = population
        args = dict(
            snapshot_ref=snap,
            analysis_code_ref=code,
            population_manifest_ref=roster,
            observation_refs=observed,
            termination_refs=terminated,
        )
        receipt, staged = evp.invoke(self.project, self.snapshot, bundle, args, materials)
        output = receipt["output"]
        if (
            output["eligible_units"] != len(population)
            or output["included_units"] != included
            or output["unit_definition_ref"] != plan["unit_rule_ref"]
            or staged["exclusions"] != exclusions
        ):
            raise Rejected("evp_population_mismatch")
        return dict(
            **staged["report"],
            planned=len(inputs),
            received=sum(r["action"] is not None for r in inputs),
            excluded=len(exclusions),
            effective_units=included,
            metric=bundle["recipe"]["metric"],
            population_sha256=roster,
            plugin_sha256=code,
            exclusions=exclusions,
            environment=paired_counter.ANALYSIS_ENVIRONMENT,
            execution_environments=sorted(
                {
                    r["factors"]["environment"]
                    for r in inputs
                    if isinstance(r["factors"].get("environment"), str)
                }
            ),
            evp_output=output,
            **({"evp_receipt": receipt, "evp_snapshot": snap} if self.record_receipt else {}),
        )
