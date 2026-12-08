"""Private, host-issued DARE research commands. The project lock serializes revisions."""

from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.domain.materials import MaterialObject
from eureka.dare.foundation_evidence import check_frozen_criteria
from eureka.dare.foundation_refs import checked_sources, validate_draft, version_ancestry
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres import (
    Grant,
    PostgresAuthority,
    _audit,
    _authorize,
    _digest,
    _one,
    _replay,
    _request,
    _retry_contention,
)
from eureka.dare.research_foundation import (
    CodeSnapshot,
    ContextManifest,
    EvidenceProfile,
    ExperimentPlan,
    ManifestReceipt,
    ResearchDraft,
    ResearchFinding,
    ResearchManifest,
)


def _prior(db: Connection, ctx: CommandContext, request: str, grant: Grant) -> UUID | None:
    row = db.execute(
        """SELECT request_sha256,result_ref FROM research_command
        WHERE (project_id,actor_id,command_id)=(%s,%s,%s)""",
        (ctx.project, ctx.actor, ctx.command_id),
    ).fetchone()
    if row:
        _authorize(db, ctx, grant, Scope.READ)
        if row[0] != request:
            raise Rejected("command_conflict")
        return UUID(str(row[1]))
    _replay(db, ctx, request, grant)
    return None


def _finish(
    db: Connection, ctx: CommandContext, grant: Grant, operation: str, request: str, result: UUID
) -> UUID:
    db.execute(
        "INSERT INTO research_command VALUES (%s,%s,%s,%s,%s)",
        (ctx.project, ctx.actor, ctx.command_id, request, result),
    )
    _audit(db, ctx, operation, request, "research_recorded", None)
    _authorize(db, ctx, grant, Scope.ADMIN)
    return result


class PostgresResearchFoundation(PostgresAuthority):
    def __init__(self, conninfo: str, store: MaterialStore) -> None:
        super().__init__(conninfo)
        self.store = store

    def code_snapshot(self, ctx: CommandContext, artifact_ref: UUID) -> CodeSnapshot:
        """Resolve an authorized, immutable full-source artifact registered by the host."""
        with self._authorized(ctx, Scope.RESEARCH_READ) as (db, _, grant):
            checked_sources(db, ctx, [artifact_ref])
            version, digest = _one(
                db.execute(
                    """SELECT a.object_version,a.sha256 FROM artifact_version a
                JOIN material_schema s ON (s.project_id,s.id)=(a.project_id,a.schema_id)
                WHERE (a.project_id,a.id)=(%s,%s) AND s.kind='task_artifact'""",
                    (ctx.project, artifact_ref),
                )
            )
            _authorize(db, ctx, grant, Scope.RESEARCH_READ)
            return CodeSnapshot(
                artifact_ref=artifact_ref, object_version=version, sha256=digest, form="full_source"
            )

    def record_research_version(self, ctx: CommandContext, draft: ResearchDraft) -> UUID:
        if isinstance(draft.payload, ResearchFinding) and draft.payload.cycle is not None:
            raise Rejected("agenda_cycle_host_required")
        if (
            isinstance(draft.payload, ContextManifest)
            and draft.payload.bounded_practice is not None
        ):
            raise Rejected("practice_host_required")
        if isinstance(draft.payload, ContextManifest) and draft.payload.bounded_study is not None:
            raise Rejected("bounded_host_required")
        if isinstance(draft.payload, ContextManifest) and (
            draft.payload.agenda is not None or draft.payload.agenda_submission is not None
        ):
            raise Rejected("agenda_host_required")
        if isinstance(draft.payload, ResearchManifest):
            raise Rejected("host_freeze_required")
        return self._record(ctx, draft, "record_research_version")

    def freeze_research_manifest(self, ctx: CommandContext, draft: ResearchDraft) -> UUID:
        if not isinstance(draft.payload, ResearchManifest):
            raise Rejected("invalid_manifest")
        # Authorize before object I/O, release all authority locks during the read,
        # then fence again in the committing transaction. Exact S3 versions are immutable.
        manifest = draft.payload
        with self._authorized(ctx, Scope.ADMIN) as (db, _, grant):
            request = _request(ctx, "freeze_research_manifest", draft.model_dump(mode="json"))
            if prior := _prior(db, ctx, request, grant):
                withdrawn, sources = version_ancestry(db, ctx, prior)
                checked_sources(db, ctx, sources)
                if withdrawn:
                    raise Rejected("withdrawn_reference")
                return prior
            validate_draft(db, ctx, draft)
            refs = {manifest.code.artifact_ref, *manifest.data_versions}
            rows = db.execute(
                """SELECT a.id,coalesce(r.physical_version,a.object_version),a.sha256,a.byte_length,
                    a.media_type,a.schema_id,a.object_version,s.kind FROM artifact_version a
                JOIN material_schema s ON (s.project_id,s.id)=(a.project_id,a.schema_id)
                LEFT JOIN restored_object r ON (r.project_id,r.id)=(a.project_id,a.id)
                WHERE a.project_id=%s AND a.id=ANY(%s)""",
                (ctx.project, list(refs)),
            ).fetchall()
            objects = [MaterialObject(*row[:6]) for row in rows]
            code = next(row for row in rows if row[0] == manifest.code.artifact_ref)
            if code[7] != "task_artifact":
                raise Rejected("code_artifact_required")
            if (code[6], code[2]) != (manifest.code.object_version, manifest.code.sha256):
                raise Rejected("snapshot_digest_mismatch")
        for obj in objects:
            self.store.verify_version(ctx.project, obj)
        return self._record(ctx, draft, "freeze_research_manifest")

    @_retry_contention
    def _record(self, ctx: CommandContext, draft: ResearchDraft, operation: str) -> UUID:
        request = _request(ctx, operation, draft.model_dump(mode="json"))
        payload = draft.payload
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
            if prior := _prior(db, ctx, request, grant):
                withdrawn, source_ids = version_ancestry(db, ctx, prior)
                checked_sources(db, ctx, source_ids)
                if withdrawn:
                    raise Rejected("withdrawn_reference")
                return prior
            sources, claim_version = validate_draft(db, ctx, draft)
            previous = db.execute(
                """SELECT goal_ref,revision,version_ref FROM research_version
                WHERE (project_id,kind,record_id)=(%s,%s,%s) ORDER BY revision DESC LIMIT 1""",
                (ctx.project, payload.kind, draft.record_id),
            ).fetchone()
            if ctx.expected_version != (previous[1] if previous else 0) or (
                previous
                and (previous[0] != draft.goal_ref or isinstance(payload, ResearchManifest))
            ):
                raise Rejected("version_conflict")
            if previous:
                withdrawn, source_ids = version_ancestry(db, ctx, previous[2])
                checked_sources(db, ctx, source_ids)
                if withdrawn:
                    raise Rejected("withdrawn_reference")
            if isinstance(payload, ResearchManifest):
                self._verify_manifest(db, ctx, draft, payload)
            version = uuid4()
            revision = ctx.expected_version + 1
            record = draft.model_dump(mode="json")
            if claim_version is not None:
                record["payload"]["claim_version_ref"] = str(claim_version)
            digest = _digest([ctx.project, record, sources, revision, ctx.actor])
            db.execute(
                """INSERT INTO research_version(project_id,goal_ref,kind,record_id,revision,
                version_ref,schema_version,payload,links,source_refs,sha256,actor_ref)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    draft.goal_ref,
                    payload.kind,
                    draft.record_id,
                    revision,
                    version,
                    draft.schema_version,
                    Jsonb(record["payload"]),
                    Jsonb(record["links"]),
                    Jsonb(sources),
                    digest,
                    ctx.actor,
                ),
            )
            return _finish(db, ctx, grant, operation, request, version)

    def _verify_manifest(
        self, db: Connection, ctx: CommandContext, draft: ResearchDraft, manifest: ResearchManifest
    ) -> None:
        plan_refs = [link.version_ref for link in draft.links if link.role == "experiment_plan"]
        profiles = [link.version_ref for link in draft.links if link.role == "evidence_profile"]
        if len(plan_refs) != 1 or len(profiles) != 1:
            raise Rejected("invalid_manifest")
        (profile_payload,) = _one(
            db.execute(
                """SELECT payload FROM research_version WHERE project_id=%s AND version_ref=%s
            AND links @> %s""",
                (
                    ctx.project,
                    profiles[0],
                    Jsonb([{"role": "experiment_plan", "version_ref": str(plan_refs[0])}]),
                ),
            )
        )
        (plan_payload,) = _one(
            db.execute(
                "SELECT payload FROM research_version WHERE project_id=%s AND version_ref=%s",
                (ctx.project, plan_refs[0]),
            )
        )
        experiment = ExperimentPlan.model_validate(plan_payload)
        if (manifest.snapshot_ref is not None) != (experiment.mode == "confirmation"):
            raise Rejected("confirmation_snapshot_required")
        if manifest.snapshot_ref is not None:
            (archive,) = _one(
                db.execute(
                    "SELECT archive FROM frozen_snapshot WHERE project_id=%s AND id=%s",
                    (ctx.project, manifest.snapshot_ref),
                )
            )
            check_frozen_criteria(
                archive, EvidenceProfile.model_validate(profile_payload), experiment, manifest
            )
        if (
            manifest.snapshot_ref
            and db.execute(
                """SELECT FROM research_version WHERE project_id=%s
            AND kind='research_manifest' AND payload->>'snapshot_ref'=%s""",
                (ctx.project, str(manifest.snapshot_ref)),
            ).fetchone()
        ):
            raise Rejected("snapshot_already_bound")

    def append_manifest_receipt(
        self, ctx: CommandContext, manifest_version_ref: UUID, receipt: ManifestReceipt
    ) -> UUID:
        if receipt.counter_result is not None:
            raise Rejected("host_counter_analysis_required")
        return self._append(ctx, manifest_version_ref, receipt, None)

    def retract_research_version(self, ctx: CommandContext, version_ref: UUID, reason: str) -> UUID:
        if not 0 < len(reason.strip()) <= 4096:
            raise Rejected("invalid_reason")
        return self._append(ctx, version_ref, None, reason)

    @_retry_contention
    def _append(
        self,
        ctx: CommandContext,
        version: UUID,
        receipt: ManifestReceipt | None,
        reason: str | None,
    ) -> UUID:
        operation = "receipt" if receipt else "withdraw"
        payload = receipt.model_dump(mode="json") if receipt else {"reason": reason}
        request = _request(ctx, operation, [version, payload])
        with self._authorized(ctx, Scope.ADMIN, write_project=True) as (db, _, grant):
            (kind,) = _one(
                db.execute(
                    "SELECT kind FROM research_version WHERE (project_id,version_ref)=(%s,%s)",
                    (ctx.project, version),
                )
            )
            withdrawn, inherited = version_ancestry(db, ctx, version)
            sources = checked_sources(
                db, ctx, [*inherited, *(receipt.source_refs if receipt else ())]
            )
            if prior := _prior(db, ctx, request, grant):
                return prior
            if withdrawn or (receipt and kind != "research_manifest"):
                raise Rejected("withdrawn_reference" if withdrawn else "invalid_manifest")
            (seq,) = _one(
                db.execute(
                    "SELECT count(*) FROM research_append WHERE (project_id,version_ref)=(%s,%s)",
                    (ctx.project, version),
                )
            )
            if ctx.expected_version != seq:
                raise Rejected("version_conflict")
            ref = uuid4()
            db.execute(
                """INSERT INTO research_append(project_id,version_ref,receipt_ref,operation,sequence,payload,source_refs,actor_ref)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.project,
                    version,
                    ref,
                    operation,
                    seq + 1,
                    Jsonb(payload),
                    Jsonb(sources),
                    ctx.actor,
                ),
            )
            return _finish(db, ctx, grant, operation, request, ref)
