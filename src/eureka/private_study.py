"""Trusted host for a bounded, project-bound synthetic study on the private deployment."""

import argparse
import hashlib
import json
import logging
import signal
from dataclasses import dataclass, replace
from threading import Event
from typing import Any
from uuid import UUID

import psycopg
from botocore.exceptions import BotoCoreError, ClientError

from eureka import paired_counter
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.claims import (
    AnalysisMode,
    Assessment,
    ConflictSpec,
    JudgmentDisposition,
    JudgmentSpec,
    KnowledgeSpec,
    Visibility,
)
from eureka.dare.domain.execution import Attempt
from eureka.dare.domain.materials import MaterialObject, Upload
from eureka.dare.domain.research import Explanation, Proposal, ProposalReceipt, Step
from eureka.dare.postgres import _authorize, _one
from eureka.dare.postgres_claims import PostgresClaims
from eureka.dare.postgres_confirmation import PostgresConfirmation, _snapshot
from eureka.dare.postgres_execution import PostgresExecution
from eureka.dare.postgres_methods import PostgresMethods, method_proposal
from eureka.dare.postgres_research import PostgresResearch, _sources
from eureka.dare.postgres_sessions import PostgresSessions
from eureka.executors import stage_result
from eureka.private_config import STUDY_STATE
from eureka.private_runtime import Deployment
from eureka.private_study_setup import StudyInput
from eureka.research_sdk import visibility
from eureka.research_sdk.private_method import (
    CONFIGURATION_LAB,
    CONFIGURATION_PROTOCOL,
    CONFIGURATION_RELEASE,
    CONFIGURATION_TASK,
    CONFIGURATION_TRIAL_COUNT,
)
from eureka.synthetic_proposer import (
    ALTERNATIVES,
    ResearchContext,
    ResearchProposer,
    SyntheticProposer,
)

logger = logging.getLogger(__name__)
COUNTEREXAMPLE_SCOPE = "private paired counter / counterexample"
INCONCLUSIVE_SCOPE = "private paired counter / inconclusive"
VISIBILITY_INCONCLUSIVE_SCOPE = "private failure visibility / inconclusive"


def failure_reason(exc: Exception) -> str:
    if isinstance(exc, Rejected):
        return str(exc)
    if isinstance(exc, psycopg.DatabaseError) and exc.sqlstate:
        return "/".join(filter(None, (type(exc).__name__, exc.sqlstate, exc.diag.constraint_name)))
    return type(exc).__name__


@dataclass(frozen=True)
class Job:
    event: UUID
    consumer: str
    kind: str
    entity: UUID
    version: int
    payload: dict[str, Any]


class Study(PostgresResearch):
    def __init__(
        self,
        deployment: Deployment,
        proposer: ResearchProposer,
    ) -> None:
        pg = deployment.connections.pg
        super().__init__(pg)
        self.deployment = deployment
        self.c = deployment.config
        self.program_grant = UUID((STUDY_STATE / "study-program.grant").read_text())
        self.store = deployment.store
        self.proposer = proposer
        self.execution = PostgresExecution(pg, self.store)
        self.claims = PostgresClaims(pg)
        self.failure_visibility = False
        self.configuration_lab = False
        self.confirmation = PostgresConfirmation(pg, paired_counter)
        self.sessions = PostgresSessions(pg, self.c.evidence_key.get_secret_value().encode())

    def check(self) -> None:
        self.deployment.check()
        ctx = self.c.context("researcher")
        with self._authorized(ctx, Scope.READ) as (db, _, _):
            protocol, self.configuration_lab = _one(
                db.execute(
                    """SELECT protocol, EXISTS(SELECT FROM method_lab l WHERE l.project_id=p.project_id
                        AND (l.goal_id,l.phase,l.template_id,l.source_id)=(%s,'pilot',%s,%s))
                        FROM research_pack p WHERE p.project_id=%s AND p.id=%s""",
                    (
                        self.c.ref("goal"),
                        self.c.ref("study/template/" + CONFIGURATION_LAB),
                        self.c.ref("study/source"),
                        ctx.project,
                        self.c.ref("study/pack"),
                    ),
                )
            )
        self.failure_visibility = protocol == visibility.PROTOCOL
        self.confirmation = PostgresConfirmation(
            self._conninfo,
            visibility.VisibilityMethod(ctx.project) if self.failure_visibility else paired_counter,
        )

    def cmd(self, who: str, job: Job, op: str, version: int = 0) -> CommandContext:
        ctx = self.c.context(who, f"study-v1/{job.event}/{op}", version)
        return replace(
            ctx, grant=self.program_grant if who == "program" else ctx.grant, causation_id=job.event
        )

    def next_job(self) -> Job | None:
        ctx = self.c.context("researcher")
        with self._authorized(ctx, Scope.ADMIN) as (db, _, _):
            row = db.execute(
                """SELECT e.id,f.consumer,e.event_type,e.aggregate_id,e.aggregate_version,e.payload_bytes
                FROM event_followup f JOIN domain_event e ON (e.project_id,e.id)=(f.project_id,f.event_id)
                JOIN research_goal g ON g.project_id=f.project_id AND g.id=%s AND g.pack_id=%s
                JOIN task t ON t.project_id=g.project_id AND t.workflow_id=g.workflow_id
                    AND t.id=(convert_from(e.payload_bytes,'UTF8')::jsonb->>'task')::uuid
                WHERE f.project_id=%s AND ((f.consumer,e.event_type) IN
                    (('Workflow','ResearchPermit.Issued'),('Validation','Task.Submitted'),('Research','Artifact.Validated'))
                    OR (%s AND t.formal AND f.consumer='Workflow' AND e.event_type IN ('Task.Failed','Task.Cancelled','Task.Rejected')))
                  AND (f.terminal_reason='awaiting_handler' OR starts_with(f.terminal_reason,'study:retry:'))
                  AND (f.retry_at IS NULL OR f.retry_at<=clock_timestamp())
                ORDER BY e.occurred_at,e.id LIMIT 1""",
                (
                    self.c.ref("goal"),
                    self.c.ref("study/pack"),
                    ctx.project,
                    self.failure_visibility,
                ),
            ).fetchone()
            return (
                Job(row[0], row[1], row[2], row[3], row[4], json.loads(bytes(row[5])))
                if row
                else None
            )

    def finish(self, job: Job, reason: str, *, retry: bool = False) -> None:
        ctx = self.c.context("researcher")
        with self._authorized(ctx, Scope.ADMIN) as (db, _, _):
            db.execute(
                """UPDATE event_followup SET failures=failures+%s,
                retry_at=CASE WHEN %s THEN clock_timestamp()+make_interval(secs=>least(60,2<<least(failures,5))) END,
                terminal_reason=CASE WHEN failures>=5 AND %s THEN 'study:parked:' || %s ELSE %s END WHERE project_id=%s AND event_id=%s AND consumer=%s""",
                (
                    int(retry),
                    retry,
                    retry,
                    reason,
                    "study:" + ("retry:" if retry else "") + reason,
                    ctx.project,
                    job.event,
                    job.consumer,
                ),
            )

    def material(self, who: str, ref: UUID) -> tuple[str, str]:
        ctx = self.c.context(who)
        record = self.claims.get_record(ctx, ref)
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
            item = MaterialObject(
                ref,
                *_one(
                    db.execute(
                        """SELECT object_version,sha256,byte_length,media_type,schema_id
                FROM artifact_version WHERE project_id=%s AND id=%s AND visibility<>'hidden'""",
                        (ctx.project, ref),
                    )
                ),
            )
        if item.sha256 != record.sha256:
            raise Rejected("artifact_version_mismatch")
        data = self.store.read(ctx.project, item)
        self.claims.get_record(ctx, ref)
        return item.version, data

    def session_pair(
        self, job: Job, workflow: UUID, task: UUID, attempt: Attempt, claimed: int
    ) -> int:
        data = None
        ctx = self.cmd("approve", job, "read-freeze")
        with self._authorized(ctx, Scope.POLICY) as (db, _, _):
            (sid,) = _one(
                db.execute(
                    """SELECT (i.package->>'snapshot')::uuid FROM decision_task d
                JOIN research_intent i ON (i.project_id,i.id)=(d.project_id,d.intent_id)
                WHERE d.project_id=%s AND d.task_id=%s""",
                    (ctx.project, task),
                )
            )
            arc, pkg = _snapshot(db, ctx.project, sid)
            if (pkg["protocol"] == visibility.PROTOCOL) != self.failure_visibility:
                raise Rejected("study_protocol_mismatch")
            if self.failure_visibility:
                visibility.VisibilityMethod(ctx.project, sid).validate(arc, pkg)
                data = arc["dataset"]
            if (
                data
                and db.execute(
                    """SELECT FROM sample_session s JOIN confirmation_sample a
                ON (a.project_id,a.id)=(s.project_id,s.sample_id) JOIN confirmation_batch b
                ON (b.project_id,b.id)=(a.project_id,a.batch_id)
                WHERE s.project_id=%s AND b.snapshot_id=%s AND s.run_id<>%s""",
                    (ctx.project, sid, attempt.run),
                ).fetchone()
            ):
                raise Rejected("visibility_repeat_exposure")
            terminal_slots = set(
                db.execute(
                    """SELECT a.ordinal,a.arm FROM sample_session b JOIN confirmation_sample a
                ON (a.project_id,a.id)=(b.project_id,b.sample_id)
                JOIN sample_terminal z ON (z.project_id,z.session_id)=(b.project_id,b.session_id)
                WHERE b.project_id=%s AND b.run_id=%s""",
                    (ctx.project, attempt.run),
                ).fetchall()
            )
        size = visibility.TARGET if data else 1
        for index in range(size * 2):
            ordinal = index // 2
            arm = ("control", "candidate")[index % 2]
            label = f"{ordinal}/{arm}" if data else arm
            if (ordinal, arm) in terminal_slots:
                continue
            ctx = self.cmd("program", job, "open/" + label, claimed + int(index > 0))
            try:
                self.run_arm(ctx, job, workflow, task, attempt, arm, label, sid, ordinal, data)
            except Rejected as exc:
                if not data or str(exc) != "stale_session":
                    raise
                self.execution.recover_one(self.cmd("scanner", job, "recover/" + label))
                with self._authorized(ctx, Scope.SESSIONS_MANAGE) as (db, _, _):
                    expired = db.execute(
                        """SELECT s.id FROM experiment_session s
                        JOIN sample_session x ON (x.project_id,x.session_id)=(s.project_id,s.id)
                        JOIN confirmation_sample a ON (a.project_id,a.id)=(x.project_id,x.sample_id)
                        WHERE s.project_id=%s AND s.run_id=%s AND a.ordinal=%s AND a.arm=%s
                        AND EXISTS (SELECT FROM sample_terminal z WHERE (z.project_id,z.session_id)=(s.project_id,s.id))""",
                        (ctx.project, attempt.run, ordinal, arm),
                    ).fetchone()
                if not expired:
                    raise
        with self._authorized(ctx, Scope.SESSIONS_MANAGE) as (db, _, _):
            return int(
                _one(
                    db.execute(
                        """SELECT count(*) FROM sample_session b JOIN sample_terminal z
                USING(project_id,session_id) WHERE b.project_id=%s AND b.run_id=%s AND z.completed""",
                        (ctx.project, attempt.run),
                    )
                )[0]
            )

    def run_arm(
        self,
        ctx: CommandContext,
        job: Job,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        arm: str,
        label: str,
        sid: UUID,
        ordinal: int,
        data: dict[str, Any] | None,
    ) -> None:
        s = self.sessions.create_session(
            ctx,
            workflow,
            task,
            attempt,
            "counter@1",
            max_seconds=data["budget"]["seconds"] if data else None,
        )
        assigned = self.sessions.assigned_arm(ctx, s.session_id, s.token)
        if assigned != arm:
            raise Rejected("sample_arm_mismatch")
        reason = "complete"
        delta = 1 if assigned == "candidate" else -1
        if data:
            with self._authorized(ctx, Scope.SESSIONS_MANAGE) as (db, _, _):
                binding = db.execute(
                    """SELECT b.snapshot_id,a.ordinal FROM sample_session s
                    JOIN confirmation_sample a ON (a.project_id,a.id)=(s.project_id,s.sample_id)
                    JOIN confirmation_batch b ON (b.project_id,b.id)=(a.project_id,a.batch_id)
                    WHERE s.project_id=%s AND s.session_id=%s AND s.run_id=%s""",
                    (ctx.project, s.session_id, attempt.run),
                ).fetchone()
            if binding != (sid, ordinal):
                raise Rejected("visibility_assignment_mismatch")
            view = visibility.stimulus(data, ordinal, arm)
            choice = visibility.scripted_choice(view, data["script"][arm][ordinal % 4])
            delta = visibility.METHOD[choice]
            reason = visibility.terminal(data, ordinal, arm, choice)
        receipt = self.sessions.step(
            self.cmd("program", job, "action/" + label),
            s.session_id,
            s.token,
            1,
            {"delta": delta},
        )
        with self._authorized(ctx, Scope.SESSIONS_MANAGE) as (db, _, _):
            reconciled = db.execute(
                """SELECT a.id FROM experiment_session s JOIN experiment_action a
                ON (s.project_id,s.id,s.suspension)=(a.project_id,a.session_id,a.id)
                WHERE s.project_id=%s AND s.id=%s AND s.state='suspended'
                AND a.state='COMMITTED' AND a.receipt=%s""",
                (ctx.project, s.session_id, receipt.receipt_id),
            ).fetchone()
        if reconciled:
            self.sessions.resume_after_reconcile(
                self.cmd("scanner", job, "resume/" + label), reconciled[0]
            )
        self.sessions.close(self.cmd("program", job, "close/" + label), s.session_id, reason)

    def execute(self, job: Job) -> str:
        if job.kind in ("Task.Failed", "Task.Cancelled", "Task.Rejected"):
            ctx = self.c.context("researcher")
            with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
                (snapshot,) = _one(
                    db.execute(
                        """SELECT (i.package->>'snapshot')::uuid FROM decision_task d
                    JOIN research_intent i ON (i.project_id,i.id)=(d.project_id,d.intent_id)
                    WHERE d.project_id=%s AND d.task_id=%s""",
                        (ctx.project, job.entity),
                    )
                )
            self.judge(job, snapshot, stop_reason=job.kind)
            return "analyzed"
        ctx = replace(self.c.context("program"), grant=self.program_grant)
        task = UUID(job.payload["task"])
        with self._authorized(ctx, Scope.READ) as (db, _, _):
            state, owner, run, lease, generation, version, workflow, name, method_stage = _one(
                db.execute(
                    """
                SELECT p.state,l.actor_id,r.id,r.lease_id,r.attempt_no,p.task_version,t.workflow_id,
                       i.package->>'task_type',i.package->>'method_stage'
                FROM research_permit p JOIN task t ON (t.project_id,t.id)=(p.project_id,p.task_id)
                JOIN research_intent i ON (i.project_id,i.id)=(p.project_id,p.intent_ref)
                LEFT JOIN run r ON (r.project_id,r.id)=(p.project_id,p.consumed_run) AND r.state<>'closed'
                LEFT JOIN lease l ON (l.project_id,l.id)=(r.project_id,r.lease_id)
                WHERE p.project_id=%s AND p.id=%s AND i.goal_id=%s""",
                    (ctx.project, job.entity, self.c.ref("goal")),
                )
            )
        if method_stage and (name != CONFIGURATION_TASK or method_stage not in ("trial", "pilot")):
            raise Rejected("unsupported_study_method")
        if state == "ISSUED":
            offer = self.execution.get_task(ctx, task)
            if not offer.claim or offer.claim.permit != job.entity:
                raise Rejected("offer_changed")
            attempt = self.execution.claim(
                self.cmd("program", job, "claim", offer.row_version), offer.claim
            ).attempt
        elif state == "CONSUMED" and run and owner == ctx.actor:
            attempt = Attempt(lease, run, generation)
        else:
            return "permit_closed"
        claimed = version + 1
        live = self.cmd("program", job, "output", claimed)
        if method_stage:
            ticket = stage_result(self.execution, live, workflow, task, attempt)
            self.execution.submit_report(
                self.cmd("program", job, "submit", claimed),
                workflow,
                task,
                attempt,
                (ticket,),
                "observed",
                "bounded configuration identity measurement",
                {"manifest_run": str(attempt.run), "method_stage": method_stage},
            )
            return "submitted"
        issued = (
            self.execution.context(live, workflow, task, attempt) if name != "confirm" else None
        )
        comparable = True
        if issued:
            if issued.truncated or tuple(i.ref for i in issued.items) != (
                self.c.ref("study/source"),
            ):
                raise Rejected("unexpected_manifest")
            if self.failure_visibility:
                if name != "observe" or json.loads(issued.items[0].content) != visibility.source():
                    raise Rejected("visibility_source_mismatch")
                count = visibility.source()["screened"]
            else:
                count, comparable = self.measure(issued.items[0].content, name)
        else:
            count = self.session_pair(job, workflow, task, attempt, claimed)
            live = replace(live, expected_version=claimed + 1)
        return self.submit(job, workflow, task, attempt, live, name, count, comparable)

    @staticmethod
    def measure(raw: str, name: str) -> tuple[int, bool]:
        data = StudyInput.model_validate_json(raw)
        comparable = data.comparable
        if name == "observe":
            count = data.current_score - data.previous_score
        elif name == "rescore":
            count = data.current - data.previous
        else:
            raise Rejected("unsupported_study_method")
        return count, comparable

    def submit(
        self,
        job: Job,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        live: CommandContext,
        name: str,
        count: int,
        comparable: bool,
    ) -> str:
        output = json.dumps({"count": count}).encode()
        assignment = self.execution.executor_assignment(live, workflow, task, attempt)
        ticket = self.execution.init_upload(
            live,
            workflow,
            task,
            attempt,
            Upload(
                assignment.artifact_kind,
                assignment.destination,
                assignment.schema,
                hashlib.sha256(output).hexdigest(),
                len(output),
            ),
        )
        try:
            self.execution.upload(live, workflow, task, attempt, ticket, output)
        except Rejected as exc:
            if str(exc) != "already_uploaded":
                raise
        self.execution.submit_report(
            self.cmd("program", job, "submit", live.expected_version),
            workflow,
            task,
            attempt,
            (ticket,),
            "observed" if comparable else "inconclusive",
            "bounded synthetic measurement"
            if comparable
            else "configuration mismatch; raw score only",
            {"manifest_run": str(attempt.run), "method": name},
        )
        return "submitted"

    def validate(self, job: Job) -> str:
        task, run = job.entity, UUID(job.payload["run"])
        ctx = self.c.context("validator")
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
            workflow, name, method_stage = _one(
                db.execute(
                    """SELECT t.workflow_id,i.package->>'task_type',i.package->>'method_stage'
                FROM task t JOIN decision_task d ON (d.project_id,d.task_id)=(t.project_id,t.id)
                JOIN research_intent i ON (i.project_id,i.id)=(d.project_id,d.intent_id)
                WHERE t.project_id=%s AND t.id=%s""",
                    (ctx.project, task),
                )
            )
        self.claims.begin_validation(
            self.cmd("validator", job, "begin", job.version), workflow, task
        )
        artifacts = tuple(UUID(ref) for ref in job.payload.get("artifacts", []))
        passed = False
        if len(artifacts) == 1:
            _, raw = self.material("validator", artifacts[0])
            _, original = self.material("validator", self.c.ref("study/source"))
            data = json.loads(original)
            with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
                parents = db.execute(
                    "SELECT input_id FROM source_edge WHERE project_id=%s AND output_id=%s",
                    (ctx.project, artifacts[0]),
                ).fetchall()
                completed = _one(
                    db.execute(
                        """SELECT count(*) FROM sample_session b JOIN sample_terminal z
                    USING(project_id,session_id) WHERE b.project_id=%s AND b.run_id=%s AND z.completed""",
                        (ctx.project, run),
                    )
                )[0]
            if method_stage:
                if name != CONFIGURATION_TASK or method_stage not in ("trial", "pilot"):
                    raise Rejected("unsupported_study_method")
                expected = (
                    CONFIGURATION_TRIAL_COUNT
                    if method_stage == "trial"
                    else (1 if StudyInput.model_validate(data).comparable else -1)
                )
            elif self.failure_visibility:
                expected = data["screened"] if name == "observe" else completed
            else:
                expected = {
                    "observe": data["current_score"] - data["previous_score"],
                    "rescore": data["current"] - data["previous"],
                    "confirm": completed,
                }[name]
            passed = (
                parents == [(self.c.ref("study/source"),)]
                and json.loads(raw) == {"count": expected}
                and (name != "confirm" or self.failure_visibility or completed == 2)
            )
        self.claims.complete_validation(
            self.cmd("validator", job, "validate", job.version + 1),
            workflow,
            task,
            run_id=run,
            passed=passed,
            reason="issued source and measured value match" if passed else "delivery mismatch",
            artifacts=artifacts,
        )
        return "validated" if passed else "rejected"

    def proposal(self, job: Job, body: Proposal, label: str) -> ProposalReceipt:
        ctx = self.cmd("researcher", job, label)
        with self._authorized(ctx, Scope.ADMIN) as (db, _, _):
            old = db.execute(
                """SELECT p.revision FROM research_proposal p JOIN audit a
                ON (a.project_id,a.event_id)=(p.project_id,p.decided)
                WHERE a.project_id=%s AND a.actor_id=%s AND a.command_id=%s""",
                (ctx.project, ctx.actor, ctx.command_id),
            ).fetchone()
            rev = (
                old[0]
                if old
                else _one(
                    db.execute(
                        """SELECT w.head_revision FROM workflow w JOIN research_goal g
                ON (g.project_id,g.workflow_id)=(w.project_id,w.id) WHERE g.project_id=%s AND g.id=%s""",
                        (ctx.project, self.c.ref("goal")),
                    )
                )[0]
            )
        decision = self.record_proposal(
            replace(ctx, expected_version=rev), self.c.ref("goal"), body
        )
        return self.proposal_receipt(ctx, decision)

    def research(self, job: Job) -> str:
        if not job.payload["passed"]:
            return "validation_failed"
        ctx = self.c.context("researcher")
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
            name, snapshot, question, method_stage = _one(
                db.execute(
                    """SELECT i.package->>'task_type',i.package->>'snapshot',g.question,i.package->>'method_stage'
                FROM decision_task d JOIN research_intent i ON (i.project_id,i.id)=(d.project_id,d.intent_id)
                JOIN research_goal g ON (g.project_id,g.id)=(i.project_id,i.goal_id)
                WHERE d.project_id=%s AND d.task_id=%s""",
                    (ctx.project, UUID(job.payload["task"])),
                )
            )
        if method_stage:
            # A validation result is input to independent method review. Keep the
            # original comparison waiting, even after a successfully delivered pilot.
            return "method_result_ready"
        version, raw = self.material("researcher", job.entity)
        count = int(json.loads(raw)["count"])
        source = self.c.ref("study/source")
        sv, original = self.material("researcher", source)
        if name == "confirm":
            self.judge(job, UUID(snapshot))
            return "analyzed" if self.failure_visibility else "judged"
        if self.failure_visibility:
            if (
                name != "observe"
                or json.loads(original) != visibility.source()
                or question != visibility.QUESTION
            ):
                raise Rejected("visibility_source_mismatch")
            body = Proposal(
                question,
                (source,),
                (
                    Explanation(
                        "Failure memory helps", "Fewer repeat choices with a visible record"
                    ),
                    Explanation("No change", "Equal repeat rates"),
                ),
                "Paired repeat-rate difference",
                (
                    Step(
                        "confirm",
                        "confirm",
                        "obs@1",
                        visibility.BATCH_SECONDS,
                        {"action": 128, "world_tick": 128},
                        phase="formal",
                    ),
                ),
                "Fixed scripted engineering comparison",
            )
        else:
            data = StudyInput.model_validate_json(original)
            body = self.proposer.propose(
                ResearchContext(
                    question,
                    source,
                    sv,
                    job.entity,
                    version,
                    count,
                    name,
                    data.comparable,
                    self.configuration_lab,
                )
            )
        # Only this immutable source and a single bounded next experiment were delegated.
        # The host owns the freeze and may never pass a proposer-supplied snapshot through.
        if (
            body.sources != (source,)
            or len(body.requested_tasks) > 1
            or any(step.snapshot is not None for step in body.requested_tasks)
        ):
            raise Rejected("proposal_outside_study_context")
        receipt = self.proposal(job, body, "proposal")
        if name == "rescore":
            self.counterexample(job, count, data.current_score - data.previous_score)
        if not receipt.steps:
            return "watch"
        _, basis, status = receipt.steps[0]
        if status == "freeze_required":
            with self._authorized(ctx, Scope.READ) as (db, _, _):
                digest = _one(
                    db.execute(
                        "SELECT sha256 FROM confirmation_protocol WHERE project_id=%s AND id=%s",
                        (ctx.project, self.c.ref("study/protocol")),
                    )
                )[0]
            sid = self.confirmation.freeze(
                self.cmd("approve", job, "freeze"),
                basis,
                self.c.ref("study/protocol"),
                digest,
            )
            self.confirmation.allocate(self.cmd("generate", job, "allocate"), sid)
            frozen = replace(
                body, requested_tasks=(replace(body.requested_tasks[0], snapshot=sid),)
            )
            status = self.proposal(job, frozen, "frozen-proposal").steps[0][2]
        return status

    def response_lead(self) -> UUID:
        ctx = self.c.context("researcher")
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
            lead: UUID = _one(
                db.execute(
                    """SELECT l.id FROM proposed_lead l JOIN research_proposal p
                ON (p.project_id,p.id)=(l.project_id,l.family_ref)
                JOIN research_intent i ON (i.project_id,i.proposal_id)=(p.project_id,p.id)
                WHERE l.project_id=%s AND p.goal_id=%s AND i.package->>'task_type'='rescore'
                AND l.statement=%s""",
                    (ctx.project, self.c.ref("goal"), ALTERNATIVES[0].statement),
                )
            )[0]
            return lead

    def counterexample(self, job: Job, corrected: int, shared: int) -> None:
        if abs(shared - corrected) > 1:
            sources = (self.c.ref("study/source"), job.entity)
            spec = ConflictSpec(
                self.response_lead(),
                1,
                sources,
                "Shared scorer contributed to the measured difference",
                "Repeat under a frozen independent scorer",
                f"Shared difference {shared}, independent difference {corrected}",
                visibility=Visibility.RESTRICTED,
            )
            conflict, event = self.claims.record_conflict(
                self.cmd("researcher", job, "conflict"),
                spec,
            )
            ctx = self.c.context("researcher", f"knowledge/counterexample/{conflict}")
            self.claims.record_knowledge(
                replace(ctx, causation_id=event),
                KnowledgeSpec(
                    spec.lead_id,
                    spec.reason,
                    COUNTEREXAMPLE_SCOPE,
                    (*sources, conflict),
                    visibility=Visibility.RESTRICTED,
                ),
            )

    def reuse_counterexample(self, revision: UUID) -> dict[str, Any]:
        """Recheck an active counterexample against its original input and measured result."""
        ctx = self.c.context("researcher")
        items = self.claims.query_knowledge(ctx, candidate_ids=(revision,))
        if not items:
            raise Rejected("knowledge_unavailable")
        item = items[0]
        if item.scope != COUNTEREXAMPLE_SCOPE:
            raise Rejected("knowledge_reuse_outside_scope")
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
            row = db.execute(
                """SELECT c.id,a.id,i.package FROM claim_conflict c
                JOIN source_edge e ON (e.project_id,e.input_id)=(c.project_id,%s)
                JOIN artifact_version a ON (a.project_id,a.id)=(e.project_id,e.output_id)
                JOIN run r ON (r.project_id,r.id)=(a.project_id,a.producer_run)
                JOIN decision_task t ON (t.project_id,t.task_id)=(r.project_id,r.task_id)
                JOIN research_intent i ON (i.project_id,i.id)=(t.project_id,t.intent_id)
                JOIN task_validation v ON (v.project_id,v.run_id)=(r.project_id,r.id) AND v.passed
                JOIN approved_method m ON (m.project_id,m.id)=(i.project_id,(i.package->>'method')::uuid)
                WHERE c.project_id=%s AND c.lead_id=%s AND c.id=ANY(%s) AND a.id=ANY(%s)
                  AND c.source_refs @> jsonb_build_array(%s::uuid::text,a.id::text)
                  AND i.goal_id=%s AND i.package->>'task_type'='rescore'
                  AND m.spec_sha256=i.package->>'method_sha256'""",
                (
                    self.c.ref("study/source"),
                    ctx.project,
                    item.claim_ref,
                    list(item.source_refs),
                    list(item.source_refs),
                    self.c.ref("study/source"),
                    self.c.ref("goal"),
                ),
            ).fetchone()
        if row is None:
            raise Rejected("knowledge_source_mismatch")
        conflict, artifact, package = row
        (source,) = package["source_versions"]
        original = self.c.ref("study/source")
        if set(item.source_refs) != {original, artifact, conflict}:
            raise Rejected("knowledge_source_mismatch")
        input_record = self.claims.get_record(ctx, original)
        actual_record = self.claims.get_record(ctx, artifact)
        version, raw = self.material("researcher", original)
        result_version, result = self.material("researcher", artifact)
        data = StudyInput.model_validate_json(raw)
        corrected, comparable = self.measure(raw, "rescore")
        shared = data.current_score - data.previous_score
        if (
            source["id"] != str(original)
            or source["version"] != version
            or source["sha256"] != input_record.sha256
            or not comparable
            or json.loads(result) != {"count": corrected}
            or abs(shared - corrected) <= 1
            or item.summary != f"Shared difference {shared}, independent difference {corrected}"
        ):
            raise Rejected("knowledge_source_mismatch")
        if not self.claims.query_knowledge(ctx, candidate_ids=(revision,)):
            raise Rejected("knowledge_unavailable")
        return dict(
            project=ctx.project,
            knowledge_revision=revision,
            conflict=conflict,
            source=source,
            result=dict(id=artifact, version=result_version, sha256=actual_record.sha256),
            method=package["method"],
            method_sha256=package["method_sha256"],
            new_independent_units=0,
        )

    def judge(self, job: Job, snapshot: UUID, *, stop_reason: str | None = None) -> None:
        ctx = self.c.context("researcher")
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
            batch = _one(
                db.execute(
                    "SELECT id FROM confirmation_batch WHERE project_id=%s AND snapshot_id=%s",
                    (ctx.project, snapshot),
                )
            )[0]
        self.confirmation.score(
            self.cmd("score", job, "score"),
            batch,
            truth_key=(STUDY_STATE / "study-score.key").read_bytes(),
        )
        analyst = self.cmd("analyze", job, "analyze")
        if self.failure_visibility:
            host = PostgresConfirmation(
                self._conninfo,
                visibility.VisibilityMethod(analyst.project, snapshot, stop_reason=stop_reason),
            )
            analysis = host.analyze(analyst, batch)
            if host.analysis_record(analyst, analysis)["report"]["verdict"] == "insufficient":
                with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, _):
                    (lead,) = _one(
                        db.execute(
                            """SELECT l.id FROM decision_task t JOIN research_intent i
                        ON (i.project_id,i.id)=(t.project_id,t.intent_id)
                        JOIN proposed_lead l ON (l.project_id,l.family_ref)=(i.project_id,i.proposal_id)
                        WHERE t.project_id=%s AND t.task_id=%s AND i.goal_id=%s AND l.statement=%s""",
                            (
                                ctx.project,
                                UUID(job.payload["task"]),
                                self.c.ref("goal"),
                                "Failure memory helps",
                            ),
                        )
                    )
                self.claims.record_knowledge(
                    self.c.context("researcher", f"knowledge/inconclusive/{analysis}"),
                    KnowledgeSpec(
                        lead,
                        "The frozen paired visibility analysis is inconclusive",
                        VISIBILITY_INCONCLUSIVE_SCOPE,
                        (self.c.ref("study/source"), analysis, snapshot),
                        visibility=Visibility.RESTRICTED,
                    ),
                )
            return
        analysis = self.confirmation.analyze(analyst, batch)
        record = self.confirmation.analysis_record(analyst, analysis)["report"]
        if record["verdict"] != "insufficient":
            raise Rejected("unexpected_fixed_sample_verdict")
        judgment = self.claims.append_judgment(
            self.cmd("researcher", job, "judgment"),
            JudgmentSpec(
                self.response_lead(),
                analysis,
                snapshot,
                "effect_rule_ref@1",
                (self.c.ref("study/source"), job.entity),
                0,
                Assessment.INCONCLUSIVE,
                JudgmentDisposition.CONTINUE,
                AnalysisMode.PREREGISTERED,
                "One paired world cannot distinguish the frozen effect threshold",
                "Shared scoring effect",
                "Collect another independent world under new approval",
                "private paired counter",
                record["new_units"],
                "unit_rule_ref@1",
                record["cost"]["action"]["settled"],
                (),
                visibility=Visibility.RESTRICTED,
            ),
        )
        self.claims.record_knowledge(
            self.cmd("researcher", job, "inconclusive-knowledge"),
            KnowledgeSpec(
                judgment.record.claim_ref,
                judgment.record.reason,
                INCONCLUSIVE_SCOPE,
                (self.c.ref("study/source"), job.entity, analysis, snapshot),
                judgment_id=judgment.judgment_ref,
                visibility=Visibility.RESTRICTED,
            ),
        )

    def replay(self, analysis: UUID, snapshot: UUID) -> dict[str, Any]:
        ctx = self.c.context("analyze", f"visibility/replay/{analysis}/{snapshot}")
        if not self.failure_visibility:
            raise Rejected("study_protocol_mismatch")
        old = self.confirmation.analysis_record(ctx, analysis)
        if old["snapshot"] != snapshot or old["mode"] != "formal":
            raise Rejected("visibility_snapshot_mismatch")
        with self._authorized(ctx, Scope.READ) as (db, _, _):
            arc, pkg = _snapshot(db, ctx.project, snapshot, active=False)
            visibility.VisibilityMethod(ctx.project, snapshot).validate(arc, pkg)
            ref = arc["source_version"]
        version, raw = self.material("researcher", UUID(ref["id"]))
        if version != ref["version"] or hashlib.sha256(raw.encode()).hexdigest() != ref["sha256"]:
            raise Rejected("visibility_source_mismatch")
        host = PostgresConfirmation(
            self._conninfo,
            visibility.VisibilityMethod(
                ctx.project, snapshot, stop_reason=old["report"]["batch_stop"]
            ),
        )
        replica = host.analyze(ctx, old["batch"], prior=analysis)
        new = host.analysis_record(ctx, replica)
        original, recomputed = old["report"], new["report"]
        stable = set(original) - {"new_units", "difference", "within_tolerance", "evp_receipt"}
        if (
            old["inputs"] != new["inputs"]
            or new["snapshot"] != snapshot
            or new["prior"] != analysis
            or new["mode"] != "recompute"
            or recomputed["new_units"] != 0
            or any(original[k] != recomputed[k] for k in stable)
        ):
            raise Rejected("visibility_replay_mismatch")
        return dict(
            project=ctx.project,
            snapshot=snapshot,
            batch=old["batch"],
            analysis=analysis,
            replay=replica,
            source=ref,
            original_new_units=original["new_units"],
            report=recomputed,
        )

    def method_gaps(self) -> list[dict[str, Any]]:
        """Derive one candidate per sealed gap, with no write or admission side effects."""
        ctx = self.c.context("researcher")
        with self._authorized(ctx, Scope.ADMIN) as (db, _, grant):
            _authorize(db, ctx, grant, Scope.READ)
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            rows = db.execute(
                """SELECT i.id,i.signature,i.status,i.package,p.id,p.decided,a.command_id,
                    source.id,source.payload_sha256,v.id,v.task_id,v.run_id,vr.command_id,
                    observed.id,observed.object_version,observed.sha256,observed.visibility,
                    origin.id,origin.package->>'method',origin.package->>'method_sha256',
                    (SELECT l.id FROM proposed_lead l WHERE (l.project_id,l.family_ref)=
                        (p.project_id,p.id) ORDER BY l.id LIMIT 1)
                FROM research_intent i JOIN research_goal g ON (g.project_id,g.id)=(i.project_id,i.goal_id)
                JOIN research_proposal p ON (p.project_id,p.id)=(i.project_id,i.proposal_id)
                JOIN domain_event received ON (received.project_id,received.id)=(p.project_id,p.received)
                JOIN audit a ON (a.project_id,a.event_id,a.actor_id,a.correlation_id)=
                    (p.project_id,p.decided,p.actor_id,received.correlation_id) AND a.operation='record_proposal'
                JOIN domain_event source ON (source.project_id,source.id)=(received.project_id,received.causation_id)
                    AND source.event_type='Artifact.Validated'
                JOIN provenance_edge edge ON (edge.project_id,edge.event_id,edge.to_version_id)=
                    (source.project_id,source.id,source.aggregate_id) AND edge.kind='validates' AND edge.visibility<>'hidden'
                JOIN task_validation v ON (v.project_id,v.id)=(edge.project_id,edge.from_version_id) AND v.passed
                JOIN claim_receipt vr ON (vr.project_id,vr.event_id,vr.result_id)=(v.project_id,v.event_id,v.id)
                JOIN artifact_version observed ON (observed.project_id,observed.id,observed.producer_run)=
                    (edge.project_id,edge.to_version_id,v.run_id) AND observed.visibility<>'hidden'
                JOIN decision_task dt ON (dt.project_id,dt.task_id)=(v.project_id,v.task_id)
                JOIN research_intent origin ON (origin.project_id,origin.id,origin.goal_id)=(dt.project_id,dt.intent_id,g.id)
                WHERE (i.project_id,i.goal_id,g.pack_id,p.actor_id)=(%s,%s,%s,%s)
                    AND i.status IN ('missing_method','missing_template')
                ORDER BY i.recorded_at,i.id""",
                (ctx.project, self.c.ref("goal"), self.c.ref("study/pack"), ctx.actor),
            ).fetchall()
            gaps = []
            for (
                intent,
                signature,
                status,
                pkg,
                proposal,
                decided,
                command,
                event,
                payload_sha256,
                validation,
                task,
                run,
                validation_command,
                artifact,
                object_version,
                sha256,
                visibility_level,
                upstream,
                upstream_method,
                upstream_digest,
                lead,
            ) in rows:
                sources = pkg["source_versions"]
                if sources != _sources(db, ctx, tuple(UUID(s["id"]) for s in sources)):
                    raise Rejected("method_gap_source_mismatch")
                candidate = (
                    method_proposal(
                        ctx.project,
                        intent,
                        self.c.ref(f"study/method-proposal/{intent}"),
                        lead,
                        pkg,
                    )
                    if lead and pkg["discriminator"].strip()
                    else None
                )
                gaps.append(
                    dict(
                        intent=intent,
                        intent_sha256=signature,
                        status=status,
                        candidate=candidate,
                        goal=pkg["goal"],
                        workflow_revision=pkg["revision"],
                        policy=pkg["policy"],
                        protocol=pkg["protocol"],
                        phase=pkg["phase"],
                        output_schema=pkg["output_schema"],
                        snapshot=pkg["snapshot"],
                        pack=pkg["pack"],
                        pack_sha256=pkg["pack_sha256"],
                        template=pkg.get("template"),
                        template_sha256=pkg.get("template_sha256"),
                        proposal=proposal,
                        proposal_event=decided,
                        proposal_command=command,
                        source_versions=sources,
                        observation=dict(
                            event=event,
                            payload_sha256=payload_sha256,
                            validation=validation,
                            validation_command=validation_command,
                            task=task,
                            run=run,
                            artifact=dict(
                                id=artifact,
                                version=object_version,
                                sha256=sha256,
                                visibility=visibility_level,
                            ),
                            intent=upstream,
                            method=upstream_method,
                            method_sha256=upstream_digest,
                        ),
                    )
                )
            return gaps

    def propose_configuration_method(self, intent: UUID, number: int) -> dict[str, Any]:
        self.deployment.check_denials()
        report = next(
            (
                gap
                for gap in self.method_gaps()
                if gap["intent"] == intent and gap["protocol"] == CONFIGURATION_PROTOCOL
            ),
            None,
        )
        candidate = report["candidate"] if report else None
        if not report or not candidate or candidate["missing_capability"] != CONFIGURATION_TASK:
            raise Rejected("configuration_gap_required")
        method = self.c.ref(f"study/method/{intent}")
        version = (
            UUID(candidate["proposal_ref"])
            if number == 1
            else self.c.ref(f"study/method-proposal/{intent}/{number}")
        )
        ctx = replace(
            self.c.context("researcher", f"propose-configuration-method/{version}"),
            causation_id=report["proposal_event"],
        )
        event = PostgresMethods(self._conninfo).propose(
            ctx, intent, method, version, number, CONFIGURATION_RELEASE
        )
        return dict(
            method=method, version=version, number=number, plan=CONFIGURATION_RELEASE, event=event
        )

    def metrics(self) -> dict[str, Any]:
        ctx = self.c.context("staff")
        with self._authorized(ctx, Scope.OPERATIONS_READ, allow_paused=True) as (db, _, _):
            goal = self.c.ref("goal")
            row = _one(
                db.execute(
                    """WITH tasks AS (
                SELECT t.* FROM task t JOIN research_goal g ON (g.project_id,g.workflow_id)=(t.project_id,t.workflow_id)
                WHERE g.project_id=%s AND g.id=%s AND g.pack_id=%s
            ), runs AS (SELECT r.* FROM run r JOIN tasks t ON (r.project_id,r.task_id)=(t.project_id,t.id)),
            proposals AS (SELECT * FROM research_proposal WHERE project_id=%s AND goal_id=%s),
            formal AS (SELECT e.project_id,e.aggregate_id FROM domain_event e JOIN frozen_snapshot f
                ON e.project_id=f.project_id AND convert_from(e.payload_bytes,'UTF8')::jsonb->>'snapshot'=f.id::text
                WHERE e.project_id=%s AND f.package->>'goal'=%s AND e.event_type='Analysis.Recorded'
                AND convert_from(e.payload_bytes,'UTF8')::jsonb->>'mode'='formal')
            SELECT (SELECT count(*) FROM tasks),(SELECT count(*) FROM tasks WHERE state='ACCEPTED'),
            (SELECT count(*) FROM runs),(SELECT count(*) FROM runs r JOIN lease l ON
            (l.project_id,l.id)=(r.project_id,r.lease_id) WHERE l.actor_id<>%s),
            (SELECT count(*) FROM proposals),(SELECT count(*) FROM proposals WHERE
            jsonb_array_length(source_versions)>0),(SELECT count(*) FROM formal),
            CASE WHEN EXISTS(SELECT FROM formal) THEN (SELECT count(*) FROM confirmed_unit u JOIN formal a
                ON (u.project_id,u.analysis_id)=(a.project_id,a.aggregate_id)) END,
            (SELECT sum(jsonb_array_length(f.archive->'objects'->(f.archive->'plan'->>'sampling_plan_ref')))
              FROM frozen_snapshot f WHERE project_id=%s AND package->>'goal'=%s),
            (SELECT max(occurred_at) FROM domain_event WHERE project_id=%s)""",
                    (
                        ctx.project,
                        goal,
                        self.c.ref("study/pack"),
                        ctx.project,
                        goal,
                        ctx.project,
                        str(goal),
                        self.c.ref("program"),
                        ctx.project,
                        str(goal),
                        ctx.project,
                    ),
                )
            )
            costs = db.execute(
                """SELECT unit_ref,limit_units,spent,held,unknown_held FROM budget_account
                WHERE project_id=%s AND kind='resource' ORDER BY unit_ref""",
                (ctx.project,),
            ).fetchall()
            return dict(
                zip(
                    (
                        "logical_tasks",
                        "validated_tasks",
                        "attempts",
                        "other_executor_attempts",
                        "proposals",
                        "proposals_with_versioned_sources",
                        "formal_analyses",
                        "new_independent_units",
                        "planned_independent_units",
                        "event_watermark",
                    ),
                    row,
                    strict=True,
                ),
                cost_accounts=[
                    dict(unit=u, limit=n, spent=s, held=h, unknown=x) for u, n, s, h, x in costs
                ],
            )

    def tick(self) -> bool:
        # Session-scoped advisory ownership spans independent commands, never a project transaction
        # or project lock during object I/O. Process death releases ownership. Commands fence writes.
        with psycopg.connect(self._conninfo, autocommit=True) as owner:
            if not _one(
                owner.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
                    ("study/" + str(self.c.ref("project")),),
                )
            )[0]:
                return False
            job = self.next_job()
            if not job:
                return False
            self.deployment.database_binding()
            self.deployment.check_denials()
            try:
                handler = {
                    "Workflow": self.execute,
                    "Validation": self.validate,
                    "Research": self.research,
                }[job.consumer]
                reason = handler(job)
            except (Rejected, psycopg.DatabaseError, ClientError, BotoCoreError) as exc:
                reason = failure_reason(exc)
                self.finish(job, reason, retry=True)
                logger.warning("study_wait source=%s reason=%s", job.event, reason)
            else:
                self.finish(job, reason)
            return True


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("run", "check", "status", "replay", "reuse", "method-gaps", "method-propose"),
        default="run",
        nargs="?",
    )
    parser.add_argument("--analysis", type=UUID)
    parser.add_argument("--snapshot", type=UUID)
    parser.add_argument("--knowledge", type=UUID)
    parser.add_argument("--intent", type=UUID)
    parser.add_argument("--version", type=int, default=1)
    args = parser.parse_args()
    command = args.command
    deployment = Deployment.load()
    from eureka.private_bounded import advance, installed

    if command in ("run", "check", "status") and installed(deployment):
        deployment.check()
        if command == "check":
            return
        if command == "status":
            from eureka.bounded_host import BoundedHost

            host = BoundedHost(deployment.connections.pg, deployment.store)
            ctx = deployment.config.context("manager")
            with host.authorized(ctx) as db:
                history = host.history(db, ctx, deployment.config.ref("goal"))
            print(json.dumps(history[-1][1].model_dump(mode="json") if history else {}))
            return
        while not stop.is_set():
            try:
                advance(deployment, deployment.config.ref("project"))
            except (Rejected, psycopg.DatabaseError, ClientError, BotoCoreError) as exc:
                logger.warning("bounded_study_paused reason=%s", failure_reason(exc))
                stop.wait(5)
            else:
                stop.wait()
        return
    app = Study(deployment, SyntheticProposer())
    if command == "reuse":
        if not args.knowledge:
            parser.error("reuse requires --knowledge")
        app.check()
        print(json.dumps(app.reuse_counterexample(args.knowledge), default=str))
        return
    if command == "replay":
        if not args.analysis or not args.snapshot:
            parser.error("replay requires --analysis and --snapshot")
        app.check()
        print(json.dumps(app.replay(args.analysis, args.snapshot), default=str))
        return
    if command == "check":
        app.check()
        app.current_policy(app.c.context("researcher"))
        return
    if command == "method-gaps":
        app.check()
        app.deployment.check_denials()
        print(json.dumps(app.method_gaps(), default=str))
        return
    if command == "method-propose":
        if not args.intent:
            parser.error("method-propose requires --intent")
        app.check()
        try:
            result = app.propose_configuration_method(args.intent, args.version)
        except Rejected as exc:
            raise SystemExit(f"method_propose_failed reason={exc}") from None
        print(json.dumps(result, default=str))
        return
    if command == "status":
        app.deployment.check()
        print(json.dumps(app.metrics(), default=str))
        return
    initialized = False
    while not stop.is_set():
        try:
            if not initialized:
                app.check()
                initialized = True
            busy = app.tick()
        except (Rejected, psycopg.DatabaseError, ClientError, BotoCoreError) as exc:
            initialized = False
            logger.warning(
                "study_scan_paused reason=%s",
                failure_reason(exc),
            )
            stop.wait(5)
        else:
            if not busy:
                stop.wait(0.5)


if __name__ == "__main__":
    main()
