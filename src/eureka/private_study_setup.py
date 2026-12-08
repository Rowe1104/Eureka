"""Provision the explicit, finite synthetic study before its first observation window."""

import hashlib
import json
import secrets
from collections.abc import Callable
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from eureka import paired_counter as paired
from eureka.agenda_counter import TOTAL_RESOURCES
from eureka.dare.arp_access import Enrollment, authenticate, bootstrap, digest, registration
from eureka.dare.counter_contracts import CounterEnvironment
from eureka.dare.domain.authority import Consent, Rejected, Scope
from eureka.dare.domain.research import Coverage, Goal
from eureka.dare.materials import validate_fields
from eureka.dare.postgres import _digest
from eureka.dare.postgres_research import METHOD_LAB_ONLY, PostgresResearch
from eureka.private_config import DESTINATION, MATERIAL_POLICY, STUDY_STATE, PrivateConfig
from eureka.research_sdk import visibility
from eureka.research_sdk.private_method import (
    CONFIGURATION_LAB,
    CONFIGURATION_TASK,
)
from eureka.synthetic_proposer import CAPS, CONFIGURATION_CAPS, PROTOCOL

CONFIGURATION_ATTEMPTS = 3


class StudyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    previous: int = Field(ge=-10000, le=10000)
    current: int = Field(ge=-10000, le=10000)
    previous_score: int = Field(ge=-10000, le=10000)
    current_score: int = Field(ge=-10000, le=10000)
    previous_config: str = Field(min_length=1, max_length=64)
    current_config: str = Field(min_length=1, max_length=64)

    @property
    def comparable(self) -> bool:
        return self.previous_config != "unknown" and self.previous_config == self.current_config


def archive(holdout: UUID, unit: UUID, key_sha256: str) -> dict[str, Any]:
    plan = {k: k + "@1" for k in paired.PROFILE_REFS}
    refs = {k: k + "@1" for k in paired.EXTRA_REFS}
    obj: dict[str, Any] = {v: {"version": 1} for v in [*plan.values(), *refs.values()]}
    obj.update(
        {
            plan["analysis_code_ref"]: "paired-counter-difference@1",
            plan["unit_rule_ref"]: "paired-world@1",
            plan["holdout_allocation_rule_ref"]: "roster-order-control-first@1",
            plan["comparator_ref"]: ["control", "candidate"],
            plan["stopping_rule_ref"]: "all-slots-or-terminal-task@1",
            plan["effect_rule_ref"]: {"effect_bp": 500, "tolerance_bp": 0},
            plan["error_control_ref"]: {"alpha_bp": 500, "comparisons": 1},
            plan["comparison_family_ref"]: ["candidate-control"],
            plan["sampling_plan_ref"]: [
                dict(
                    source=str(holdout),
                    unit=str(unit),
                    factors={"team": "exploration", "grader": "shared"},
                    history="sealed",
                )
            ],
            plan["exposure_ledger_ref"]: {"sources": [], "units": []},
            plan["exploration_ledger_ref"]: {
                "branches": [
                    dict(
                        direction="paired sign",
                        state="selected",
                        reason="difference persists under independent rescoring",
                    )
                ]
            },
            refs["scorer"]: "first-counter-action-hit@1",
            refs["generator"]: "keyed-world-bit@1",
            refs["plugin"]: "paired-counter@1",
            refs["environment"]: paired.ANALYSIS_ENVIRONMENT,
            refs["conditions"]: {
                **dict.fromkeys(
                    (
                        "environment",
                        "model",
                        "tools",
                        "prompt",
                        "memory",
                        "network",
                        "human_assistance",
                    ),
                    "offline@1",
                ),
                "team": "controlled",
                "grader": paired.IMPLEMENTATION_SHA256,
                "independent": ["team", "grader"],
            },
        }
    )
    return dict(
        plan={**plan, "analysis_mode": "fixed_sample", "kind": "confirmation_plan"},
        bindings=refs,
        objects=obj,
        protocol=PROTOCOL,
        key_sha256=key_sha256,
        miss_credit_bp=0,
        implementation=paired.IMPLEMENTATION,
        implementation_sha256=paired.IMPLEMENTATION_SHA256,
    )


def install(
    db: Connection,
    c: PrivateConfig,
    commands: PostgresResearch,
    policy: UUID,
    rules: dict[str, Any],
    observation: StudyInput | None,
    action_limit: int,
    put: Callable[[PrivateConfig, str, bytes], str],
    *,
    method_trial: bool = False,
    mechanism: bool = False,
    agenda_goal: str | None = None,
    agenda_rounds: int = 1,
    counter_environment: CounterEnvironment | None = None,
) -> Goal:
    from eureka.private_bootstrap import write_private

    if counter_environment is not None and not counter_environment.is_default:
        if not (mechanism and agenda_goal):
            raise Rejected("invalid_counter_environment")

    project = c.ref("project")
    raw = (
        observation.model_dump_json().encode()
        if observation
        else json.dumps(visibility.source()).encode()
    )
    protocol = (
        "counter-intervention@1" if mechanism else PROTOCOL if observation else visibility.PROTOCOL
    )
    caps = CAPS if observation else dict.fromkeys(CAPS, visibility.TARGET * 2)
    if mechanism:
        caps = {"action": 150, "world_tick": 150 * 62}
    program_caps = CONFIGURATION_CAPS if method_trial else caps
    seconds = 60 if observation else visibility.BATCH_SECONDS
    schema = c.ref("study/observation-schema")
    fields: dict[str, object] = dict.fromkeys(
        ("previous", "current", "previous_score", "current_score"), "integer"
    )
    if observation:
        configs = sorted({observation.previous_config, observation.current_config})
        fields.update(previous_config=configs, current_config=configs)
    else:
        fields = {"screened": "integer", "dataset_sha256": [visibility.source()["dataset_sha256"]]}
    validate_fields(raw, fields)
    db.execute(
        "INSERT INTO material_schema VALUES (%s,%s,'structured_observation',%s)",
        (project, schema, Jsonb(fields)),
    )
    version = put(c, "study/source", raw)
    db.execute(
        """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,
        media_type,visibility,schema_id) VALUES (%s,%s,%s,%s,%s,'application/json','public',%s)""",
        (
            project,
            c.ref("study/source"),
            version,
            hashlib.sha256(raw).hexdigest(),
            len(raw),
            schema,
        ),
    )
    key = secrets.token_bytes(32)
    write_private(STUDY_STATE / "study-score.key", key)
    arc = archive(c.ref("holdout"), c.ref("unit"), hashlib.sha256(key).hexdigest())
    if observation is None:
        visibility.configure(
            arc,
            project,
            dict(
                id=str(c.ref("study/source")),
                version=version,
                sha256=hashlib.sha256(raw).hexdigest(),
                visibility="public",
            ),
        )
    db.execute(
        "INSERT INTO confirmation_protocol VALUES (%s,%s,%s,%s,%s)",
        (project, c.ref("study/protocol"), policy, Jsonb(arc), _digest(arc)),
    )
    for who, scopes in (
        ("researcher", (Scope.READ, Scope.RESEARCH_READ, Scope.ADMIN, Scope.JUDGMENT_APPEND)),
        ("validator", (Scope.READ, Scope.RESEARCH_READ, Scope.ADMIN)),
        ("approve", (Scope.READ, Scope.POLICY)),
        ("generate", (Scope.READ,)),
        ("score", (Scope.READ,)),
        ("analyze", (Scope.READ,)),
        *(
            (("counter-reviewer", (Scope.READ, Scope.RESEARCH_READ, Scope.ADMIN)),)
            if mechanism
            else ()
        ),
    ):
        ctx = c.context(who)
        db.execute(
            "INSERT INTO actor VALUES (%s,%s,'governance',false,false)",
            (ctx.actor, c.ref(who + "/team")),
        )
        commands.issue_grant(
            c.context("manager", "grant " + who),
            Consent(ctx.grant, ctx.actor, 1, scopes, c.expires),
        )
        if who in ("approve", "generate", "score", "analyze"):
            db.execute(
                "INSERT INTO confirmation_role VALUES (%s,%s,%s,1,%s,%s,%s)",
                (project, ctx.actor, ctx.grant, who, who + "-service", who + "@1"),
            )
    task_types: tuple[str, ...] = ("observe", "rescore", "confirm")
    if method_trial:
        task_types += (CONFIGURATION_TASK,)
    if mechanism:
        task_types = ("observe", "counter_panel")
    grant = _enroll(db, c, policy, arc, caps, program_caps, seconds, "program", task_types)
    write_private(STUDY_STATE / "study-program.grant", str(grant).encode())
    actor = c.ref("program")
    if mechanism:
        _enroll(
            db, c, policy, arc, caps, program_caps, seconds, "replicator", ("counter_replication",)
        )
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,
            window_ref,starts_at,ends_at,limit_units) VALUES (%s,%s,'actor_slot',%s,'slot',0,%s,'-infinity','infinity',1)""",
            (project, c.ref("wp03/replica-slot"), c.ref("replicator"), c.ref("study/window")),
        )
    accounts = {"action": action_limit, "world_tick": caps["world_tick"], "slot": 1}
    if method_trial:
        accounts["method_attempt"] = CONFIGURATION_ATTEMPTS
    if mechanism:
        accounts.update(action=action_limit, world_tick=2 * caps["world_tick"] + 1)
    if agenda_goal:
        if type(agenda_rounds) is not int or agenda_rounds not in (1, 2, 3):
            raise Rejected("invalid_agenda_rounds")
        # Keep the original last-round reservation headroom. Earlier panels settle at actual usage.
        for unit, spent in TOTAL_RESOURCES.items():
            accounts[unit] += (agenda_rounds - 1) * spent
    for unit, limit in accounts.items():
        kind = "actor_slot" if unit == "slot" else "resource"
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,
            window_ref,starts_at,ends_at,limit_units) VALUES (%s,%s,%s,%s,%s,0,%s,'-infinity',coalesce(%s::timestamptz,'infinity'),%s)""",
            (
                project,
                c.ref("study/budget/" + unit),
                kind,
                actor if unit == "slot" else project,
                unit,
                c.ref("study/window"),
                c.expires if kind == "resource" else None,
                limit,
            ),
        )
    names = (
        ["observe", "rescore", "confirm", CONFIGURATION_TASK]
        if observation
        else ["observe", "confirm"]
    )
    if mechanism:
        names = ["observe", "counter_panel", "counter_replication"]
    if method_trial:
        names.append(CONFIGURATION_LAB)
    source = c.ref("study/source")
    for name in names:
        formal = name == "confirm"
        phase = "formal" if formal else "pilot"
        configuration = method_trial and name in (CONFIGURATION_TASK, CONFIGURATION_LAB)
        method = c.ref("study/method/" + name) if name != CONFIGURATION_TASK else None
        tpl = c.ref("study/template/" + name)
        required = ["measure", "isolated_validation"]
        requirements = {
            **rules,
            "required_capabilities": required,
            "verification": METHOD_LAB_ONLY if configuration else "recompute-pair@1",
        }
        template_caps = (
            caps if formal else dict.fromkeys(CONFIGURATION_CAPS if configuration else caps, 1)
        )
        if method_trial and name == "observe":
            template_caps["method_attempt"] = 0
        method_sha = _digest([name, requirements])
        output_schema = policy
        if mechanism and name != "observe":
            from eureka.counter_experiment import method_digest, output_fields

            output_schema = c.ref("wp03/schema/" + name)
            db.execute(
                "INSERT INTO material_schema VALUES (%s,%s,'structured_observation',%s)",
                (project, output_schema, Jsonb(output_fields(name))),
            )
            template_caps = caps
            requirements.update(verification="counter-intervention@1")
            if counter_environment is not None and not counter_environment.is_default:
                requirements["outcome_rules"] = counter_environment.to_ref()
            method_sha = method_digest(name, requirements)
        if method:
            db.execute(
                "INSERT INTO approved_method VALUES (%s,%s,%s,%s,%s,'obs@1',%s)",
                (project, method, policy, protocol, phase, method_sha),
            )
        db.execute(
            "INSERT INTO research_template VALUES (%s,%s,%s,%s,%s,%s,'obs@1',%s,%s,%s,%s)",
            (
                project,
                tpl,
                policy,
                protocol,
                name,
                phase,
                method,
                Jsonb(requirements),
                seconds if formal else 60,
                Jsonb(template_caps),
            ),
        )
        db.execute(
            """INSERT INTO decision_template VALUES (%s,%s,false,'{}',%s,%s,true,%s,%s,%s,NULL)""",
            (
                project,
                tpl,
                Jsonb({"input": "fixed", "grader": "shared"}),
                required,
                MATERIAL_POLICY,
                DESTINATION,
                output_schema,
            ),
        )
        if formal:
            db.execute(
                "INSERT INTO session_plan VALUES (%s,%s,%s,'counter@1',1,%s)",
                (project, policy, str(tpl), 2 if observation else 1),
            )
    derivation_limit = 1 + CONFIGURATION_ATTEMPTS if method_trial else 3
    if agenda_goal:
        derivation_limit = 1 + 2 * agenda_rounds
    profile = dict(
        kind="observation_pack",
        version_ref="paired-observation@1" if observation else visibility.PROTOCOL,
        source_refs=[str(source)],
        subject_identity_rule_ref="pair@1" if observation else visibility.UNIT,
        probe_ref="score-difference@1" if observation else "canonical-menu-nonrepeat@1",
        comparison_policy_ref="paired@1",
        window_policy_ref="initial@1",
        budget_policy_ref="fixed-local-actions@1",
    )
    db.execute(
        "INSERT INTO research_pack VALUES (%s,%s,%s,%s,%s,'observe','obs@1',%s,%s,%s)",
        (
            project,
            c.ref("study/pack"),
            policy,
            protocol,
            Jsonb(profile),
            seconds,
            Jsonb(TOTAL_RESOURCES if agenda_goal else program_caps),
            derivation_limit,
        ),
    )
    return Goal(
        c.ref("goal"),
        agenda_goal
        or "Does a per-item increment explain the observed response on unseen input lengths?"
        if mechanism
        else "Does the score change persist on the same input under independent rescoring?"
        if observation
        else visibility.QUESTION,
        c.ref("study/pack"),
        (
            Coverage(
                "synthetic-counter@1",
                "initial",
                c.expires if mechanism else c.created,
                source,
                protocol,
            ),
        ),
    )


def _enroll(
    db: Connection,
    c: PrivateConfig,
    policy: UUID,
    arc: dict[str, Any],
    caps: dict[str, int],
    program_caps: dict[str, int],
    seconds: int,
    who: str,
    task_types: tuple[str, ...],
) -> UUID:
    # Admit the program through the same signed membership, material consent and capability
    # intersection used at registration. Its implementation kind is bound by this host.
    owner = c.context("owner")
    project, actor = c.ref("project"), c.ref(who)
    capabilities = ["measure", "isolated_validation"]
    db.execute(
        "INSERT INTO actor VALUES (%s,%s,'agent',false,false)", (actor, c.ref(who + "/team"))
    )
    db.execute(
        "INSERT INTO agent VALUES (%s,%s,'paired-program','1','{}',%s,'offline')",
        (actor, owner.actor, capabilities),
    )
    limits = dict(
        max_tasks=6,
        max_concurrent_tasks=1,
        max_actions=caps["action"],
        max_runtime_seconds=seconds,
        max_upload_bytes=8192,
        resource_caps=[dict(unit_ref=k, maximum=n) for k, n in program_caps.items()],
    )
    conditions = {
        k: v for k, v in arc["objects"][arc["bindings"]["conditions"]].items() if k != "independent"
    }
    conditions["input"] = "fixed"
    token = c.owner_token.get_secret_value()
    member = Enrollment(
        owner,
        digest(token),
        actor,
        policy,
        limits,
        ("counter",),
        MATERIAL_POLICY,
        DESTINATION,
        c.ref(who + "/attestation"),
        conditions,
        task_types,
        ("tasks:read", "tasks:work", "sessions:manage"),
    )
    signed = dict(
        project_id=str(project),
        policy_version=str(policy),
        mode="timed",
        expires_at=c.expires.isoformat(),
        scopes=list(member.allowed_scopes),
        allowed_tools=["counter"],
        limits=limits,
        data_scope=dict(
            policy_ref=MATERIAL_POLICY,
            destination_ref=DESTINATION,
            input_mode="public_inputs",
            allowed_artifact_kinds=["structured_observation"],
        ),
    )
    ticket = bootstrap(db, member, authenticate(db, member, token, c.ref(who + "/consent")), signed)
    subject = authenticate(db, member, ticket["bootstrap_token"], c.ref(who + "/register"))
    registration(
        db,
        member,
        subject,
        dict(
            protocol_version="1.0",
            client_name="private-paired-program",
            client_version="1",
            tools=["counter"],
            capabilities=capabilities,
            limits=limits,
        ),
        executor_kind="controlled_program",
    )
    return subject.ctx.grant
