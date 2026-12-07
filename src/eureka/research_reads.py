"""Authenticated research read service and the two ARP 1.0 project query operations."""

import hashlib
import hmac
import json
from dataclasses import replace
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from psycopg import Connection

from eureka.arp_evidence import OfflineEvidence
from eureka.dare.arp import Call
from eureka.dare.arp_access import Fields, digest
from eureka.dare.arp_tasks import page
from eureka.dare.domain.authority import CommandContext, Rejected, Scope
from eureka.dare.executor_resources import ResourceChange, configure, profiles
from eureka.dare.foundation_views import foundation_page
from eureka.dare.method_views import catalog
from eureka.dare.postgres import _authorize, _clock, _global, _grants, _project, _retry_contention
from eureka.dare.research_views import (
    ResearchView,
    decision_round_rows,
    knowledge_record,
    operations,
    research_events,
    research_rows,
)

READ_OPERATIONS = {"getProjectOperations", "getProjectBudgetAccounts"}
_BUDGET_PAGE = 20
_BUDGET_TTL = timedelta(minutes=5)
_EVENT_PAGE = 20


class ResearchReads(OfflineEvidence):
    """Same trusted enrollment/staff boundary as the per-record evidence adapter."""

    # Private composition may bind an additional read-only grant for selected experimental outputs.
    result_materials: tuple[UUID, UUID] | None = None

    @_retry_contention
    def browser_entry(self, bearer: str) -> Fields:
        """Check the current grant before disclosing the project or choosing a landing page."""
        with self._transaction(self.project, None) as db:
            role, ctx, scopes, expires, _ = self._authenticate(
                db, Call("entry", "", "", bearer, "", {}, {})
            )
            if role == "executor":
                raise Rejected("scope_denied")
            if Scope.RESEARCH_READ in scopes:
                landing = "timeline"
            elif role == "agent" and "tasks:read" in scopes:
                landing = "tasks"
            elif role == "staff" and Scope.OPERATIONS_READ in scopes:
                landing = "operations"
            elif role == "staff" and scopes.intersection(
                {Scope.PUBLICATION_REVIEW, Scope.PUBLICATION_APPROVE}
            ):
                landing = "governance"
            else:
                raise Rejected("scope_denied")
            can_read_events = role == "staff" and Scope.RESEARCH_READ in scopes
            event_authorization = None
            if can_read_events:
                grant = _grants(db, ctx)[ctx.grant]
                _authorize(db, ctx, grant, Scope.RESEARCH_READ)
                event_authorization = self._event_authorization(
                    ctx, bearer, scopes, grant.row_version, expires
                )
            return dict(
                project_id=str(ctx.project),
                landing=landing,
                event_authorization=event_authorization,
                can_read_research=Scope.RESEARCH_READ in scopes,
                can_read_goals=role == "staff" and Scope.RESEARCH_READ in scopes,
                can_read_knowledge=role == "staff" and Scope.RESEARCH_READ in scopes,
                can_read_methods=role == "staff" and Scope.RESEARCH_READ in scopes,
                can_read_tasks=role == "agent" and "tasks:read" in scopes,
                can_read_operations=role == "staff" and Scope.OPERATIONS_READ in scopes,
                can_manage_executors=role == "staff"
                and {Scope.OPERATIONS_READ, Scope.ADMIN} <= scopes,
                can_review=role == "staff" and Scope.PUBLICATION_REVIEW in scopes,
                can_publish=role == "staff" and Scope.PUBLICATION_APPROVE in scopes,
            )

    def query(
        self, view: ResearchView, project: UUID, bearer: str, *, limit: int = 20, cursor: str = ""
    ) -> Fields:
        if not 1 <= limit <= 100:
            raise Rejected("bad_request")
        return self._read(
            Call(view, str(project), "", bearer, "", {}, {"limit": limit, "cursor": cursor})
        )

    def methods(self, bearer: str, cursor: str, kind: str = "", ref: str = "") -> Fields:
        return self._read(
            Call(
                "methods",
                str(self.project),
                "",
                bearer,
                "",
                {"kind": kind, "ref": ref},
                {"limit": 20, "cursor": cursor},
            )
        )

    def decision_rounds(self, bearer: str, cursor: str, ref: UUID | None) -> Fields:
        return self._read(
            Call(
                "decision_rounds",
                str(self.project),
                "",
                bearer,
                "",
                {"ref": str(ref) if ref else ""},
                {"limit": 20, "cursor": cursor},
            )
        )

    def research_foundation(self, bearer: str, cursor: str, ref: UUID | None) -> Fields:
        return self._read(
            Call(
                "research_foundation",
                str(self.project),
                "",
                bearer,
                "",
                {"ref": str(ref) if ref else ""},
                {"cursor": cursor},
            )
        )

    def browser_events(self, bearer: str, cursor: str) -> Fields:
        return self._read(Call("events", str(self.project), "", bearer, "", {}, {"cursor": cursor}))

    @_retry_contention
    def executor_resources(
        self,
        bearer: str,
        *,
        cursor: str = "",
        key: UUID | None = None,
        change: ResourceChange | None = None,
    ) -> Fields:
        call = Call(
            "studioExecutorResources",
            str(self.project),
            f"studio-executors/{key}" if key else "",
            bearer,
            "",
            {},
            {},
        )
        with self._transaction(self.project, None) as db:
            if change is not None:
                if digest(bearer) not in self._staff:
                    raise Rejected("scope_denied")
                _global(db)
                _project(db, self.project, exclusive=True)
            role, ctx, scopes, expires, _ = self._authenticate(db, call)
            if role != "staff" or Scope.OPERATIONS_READ not in scopes:
                raise Rejected("scope_denied")
            if change is not None and (Scope.ADMIN not in scopes or key is None):
                raise Rejected("scope_denied")
            grant = _grants(db, ctx)[ctx.grant]
            _authorize(db, ctx, grant, Scope.OPERATIONS_READ)
            if change is not None:
                _authorize(db, ctx, grant, Scope.ADMIN)
                result = configure(db, ctx, change)
            else:
                partition = self._event_authorization(
                    ctx, bearer, scopes, grant.row_version, expires
                )
                result = page(
                    profiles(db, ctx.project),
                    {"cursor": cursor},
                    "executors:" + partition,
                    self._key,
                )
            if expires <= _clock(db):
                raise Rejected("revoked")
            return result

    def dispatch(self, call: Call) -> Fields:
        if call.op not in READ_OPERATIONS:
            raise Rejected("not_found")
        return self._read(call)

    def knowledge_history(self, bearer: str, ref: UUID) -> Fields:
        return self._read(
            Call("knowledge", str(self.project), "", bearer, "", {"ref": str(ref)}, {})
        )

    @_retry_contention
    def _read(self, call: Call) -> Fields:
        with self._database_transaction(self.project, None, consistent_snapshot=True) as db:
            role, ctx, scopes, expires, _ = self._authenticate(db, call)
            operations_read = call.op in READ_OPERATIONS or call.op == "diagnostics"
            if role == "executor" or (operations_read and role != "staff"):
                raise Rejected("scope_denied")
            scope = Scope.OPERATIONS_READ if operations_read else Scope.RESEARCH_READ
            if scope not in scopes:
                raise Rejected("scope_denied")
            grant = _grants(db, ctx)[ctx.grant]
            _authorize(db, ctx, grant, scope)
            if (
                call.op
                in (
                    "goals",
                    "decisions",
                    "decision_rounds",
                    "methods",
                    "knowledge",
                    "events",
                    "research_foundation",
                )
                and role != "staff"
            ):
                raise Rejected("scope_denied")
            if call.op in ("decisions", "decision_rounds"):
                if Scope.OPERATIONS_READ not in scopes:
                    raise Rejected("scope_denied")
                _authorize(db, ctx, grant, Scope.OPERATIONS_READ)
            if call.rid != str(ctx.project):
                raise Rejected("not_found")
            db.execute("SELECT set_config('eureka.actor_id',%s,true)", (str(ctx.actor),))
            if (
                call.op == "research_foundation"
                and self.result_materials
                and ctx.actor == self.result_materials[0]
            ):
                material_grant = self.result_materials[1]
                if db.execute(
                    "SELECT 1 FROM grant_record WHERE (project_id,id,actor_id)=(%s,%s,%s)",
                    (ctx.project, material_grant, ctx.actor),
                ).fetchone():
                    ctx = replace(ctx, grant=material_grant)
                    selected = _grants(db, ctx)[ctx.grant]
                    _authorize(db, ctx, selected, Scope.RESEARCH_READ)
                    expires = min(expires, selected.expires_at)
            as_of: datetime = db.execute("SELECT transaction_timestamp()").fetchall()[0][0]
            partition = json.dumps(
                [
                    call.op,
                    role,
                    str(ctx.project),
                    str(ctx.actor),
                    str(ctx.grant),
                    ctx.consent_version,
                    ctx.global_generation,
                    ctx.project_generation,
                    digest(call.bearer).hex(),
                    sorted(scopes),
                ]
            )
            allowed = (
                self._staff[digest(call.bearer)].budget_scope_refs if operations_read else None
            )
            if call.op == "events":
                authorization = self._event_authorization(
                    ctx, call.bearer, scopes, grant.row_version, expires
                )
                result = self._event_page(
                    research_events(db, ctx.project), call.query, authorization
                )
                result.update(
                    project_id=str(ctx.project),
                    as_of=as_of.isoformat(),
                    event_authorization=authorization,
                )
            elif call.op == "research_foundation":
                ref = call.body["ref"]
                result = foundation_page(
                    db,
                    ctx,
                    UUID(ref) if ref else None,
                    call.query,
                    partition,
                    self._key,
                    self._staff[digest(call.bearer)].budget_scope_refs
                    if Scope.OPERATIONS_READ in scopes
                    else frozenset(),
                )
            elif call.op == "knowledge":
                record = knowledge_record(db, ctx.project, call.body["ref"])
                if record is None:
                    raise Rejected("not_found")
                result = {
                    k: v.isoformat() if isinstance(v, datetime) else v for k, v in record.items()
                }
            elif call.op == "getProjectBudgetAccounts":
                result = self._budget(db, ctx, partition, allowed, as_of, expires, call.query)
            elif call.op == "getProjectOperations":
                stats = operations(db, ctx.project)
                delivered, total = stats.pop("delivered"), stats.pop("authoritative")
                result = dict(
                    project_id=str(ctx.project),
                    as_of=as_of.isoformat(),
                    **stats,
                    projection_ref=f"task-events:{delivered}/{total}",
                )
                if stats["oldest_ready_seconds"] is None:
                    if stats["ready_count"]:
                        raise Rejected("unavailable")
                    result["oldest_ready_seconds"] = 0
            else:
                ref = call.body.get("ref", "") if call.op in ("methods", "decision_rounds") else ""
                if call.op == "methods":
                    rows = catalog(db, ctx, call.body["kind"], ref)
                elif call.op == "decision_rounds":
                    rows = decision_round_rows(db, ctx.project, ref)
                else:
                    rows = research_rows(
                        db,
                        ctx.project,
                        cast(ResearchView, call.op),
                        ["public", "restricted"] if role == "staff" else ["public"],
                        list(allowed) if allowed is not None else None,
                    )
                items = [
                    {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}
                    for row in rows
                ]
                if ref and not items:
                    raise Rejected("not_found")
                result = items[0] if ref else page(items, call.query, partition, self._key)
                result.update(
                    project_id=str(ctx.project),
                    as_of=as_of.isoformat(),
                    snapshot_ref=self._mac(partition, json.dumps(items, sort_keys=True)),
                )
                if not ref:
                    result["total"] = len(items)
            if expires <= _clock(db):
                raise Rejected("revoked")
            return result

    def _mac(self, partition: str, value: str) -> str:
        return hmac.new(
            self._key.encode(), json.dumps([partition, value]).encode(), hashlib.sha256
        ).hexdigest()

    def _event_authorization(
        self,
        ctx: CommandContext,
        bearer: str,
        scopes: frozenset[str],
        version: int,
        expires: datetime,
    ) -> str:
        return self._mac(
            "studio-events@1",
            json.dumps(
                [
                    str(ctx.project),
                    str(ctx.actor),
                    str(ctx.grant),
                    ctx.consent_version,
                    ctx.global_generation,
                    ctx.project_generation,
                    version,
                    expires.isoformat(),
                    digest(bearer).hex(),
                    sorted(scopes),
                ]
            ),
        )

    def _event_page(self, rows: list[Fields], query: Fields, authorization: str) -> Fields:
        # The operations projection's delivery count has no ordering information.
        # Verify the accepted prefix of the currently visible ordered event set instead.
        # A late commit or visibility change inside that prefix requires a fresh view.
        start, reset = 0, False
        prefix = hashlib.sha256()
        if token := query.get("cursor"):
            try:
                size, checkpoint, signature = token.split(".")
                start = int(size)
                if not hmac.compare_digest(
                    signature.encode(), self._mac(authorization, f"{size}.{checkpoint}").encode()
                ):
                    raise ValueError
            except ValueError:
                raise Rejected("version_conflict") from None
            for row in rows[:start]:
                prefix.update(row["event_ref"].encode())
            reset = start > len(rows) or prefix.hexdigest() != checkpoint
            if reset:
                start, prefix = 0, hashlib.sha256()
        end = min(start + _EVENT_PAGE, len(rows))
        items = rows[start:end]
        for item in items:
            prefix.update(item["event_ref"].encode())
            item["occurred_at"] = item["occurred_at"].isoformat()
        watermark = f"{end}.{prefix.hexdigest()}"
        return dict(
            items=items,
            cursor=f"{watermark}.{self._mac(authorization, watermark)}",
            has_more=end < len(rows),
            reset=reset,
        )

    def _budget(
        self,
        db: Connection,
        ctx: CommandContext,
        identity: str,
        allowed: frozenset[UUID] | None,
        as_of: datetime,
        expires: datetime,
        query: Fields,
    ) -> Fields:
        scopes = sorted(map(str, allowed)) if allowed is not None else None
        partition = self._mac(identity, json.dumps(scopes))
        token = query.get("cursor")
        start = 0
        if token:
            try:
                sid_text, offset, signature = token.split(".")
                sid = UUID(sid_text)
                start = int(offset)
                if start <= 0 or not hmac.compare_digest(
                    signature.encode(), self._mac(partition, f"{sid}.{start}").encode()
                ):
                    raise ValueError
            except (ValueError, UnicodeError):
                raise Rejected("bad_request") from None
            row = db.execute(
                """
                SELECT as_of,jsonb_array_length(accounts),
                    ARRAY(SELECT value FROM jsonb_array_elements(accounts) WITH ORDINALITY AS a(value,n)
                          WHERE n>%s AND n<=%s ORDER BY n)
                FROM budget_read_snapshot WHERE project_id=%s AND id=%s AND actor_id=%s
                    AND grant_id=%s AND partition=%s AND expires_at>clock_timestamp()
                    AND NOT EXISTS (
                        SELECT FROM jsonb_array_elements(accounts) saved
                        WHERE NOT EXISTS (SELECT FROM budget_account a
                            WHERE a.project_id=budget_read_snapshot.project_id
                              AND a.id=(saved->>'account_ref')::uuid
                              AND a.scope_ref=(saved->>'scope_ref')::uuid)
                    )
                """,
                (start, start + _BUDGET_PAGE, ctx.project, sid, ctx.actor, ctx.grant, partition),
            ).fetchone()
            if row is None or start >= row[1]:
                raise Rejected("bad_request")
            as_of, count, accounts = row
        else:
            sid = uuid4()
            db.execute(
                "DELETE FROM budget_read_snapshot WHERE project_id=%s AND actor_id=%s AND expires_at<=clock_timestamp()",
                (ctx.project, ctx.actor),
            )
            # Materialize only multi-page snapshots, once, from this transaction's authorized accounts.
            row = db.execute(
                """
                WITH authorized AS (
                    SELECT id::text AS account_ref,unit_ref,window_ref::text,scope_ref::text,
                           limit_units AS "limit",spent,held,unknown_held
                    FROM budget_account WHERE project_id=%(project)s
                      AND (%(scopes)s::uuid[] IS NULL OR scope_ref=ANY(%(scopes)s::uuid[]))
                ), ordered AS (
                    SELECT account_ref,to_jsonb(a) AS item FROM authorized a
                ), saved AS (
                    INSERT INTO budget_read_snapshot(project_id,id,actor_id,grant_id,partition,as_of,expires_at,accounts)
                    SELECT %(project)s,%(sid)s,%(actor)s,%(grant)s,%(partition)s,%(at)s,%(expires)s,
                           jsonb_agg(item ORDER BY account_ref)
                    FROM ordered HAVING count(*)>%(limit)s
                )
                SELECT count(*),ARRAY(SELECT item FROM ordered ORDER BY account_ref LIMIT %(limit)s) FROM ordered
                """,
                dict(
                    project=ctx.project,
                    actor=ctx.actor,
                    grant=ctx.grant,
                    scopes=scopes,
                    sid=sid,
                    partition=partition,
                    at=as_of,
                    expires=min(expires, as_of + _BUDGET_TTL),
                    limit=_BUDGET_PAGE,
                ),
            ).fetchall()[0]
            count, accounts = row
        end = start + len(accounts)
        next_cursor = f"{sid}.{end}.{self._mac(partition, f'{sid}.{end}')}" if end < count else None
        return dict(
            project_id=str(ctx.project),
            as_of=as_of.isoformat(),
            snapshot_ref=str(sid),
            next_cursor=next_cursor,
            accounts=accounts,
        )
