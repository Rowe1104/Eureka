"""Opt-in private browser presentation adapter over enrolled ARP and staff services."""

from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError
from starlette.concurrency import run_in_threadpool

from eureka.arp_evidence import OfflineEvidence
from eureka.arp_offline import bounded, decode, error, header
from eureka.dare.arp import Call, OfflineARP
from eureka.dare.arp_access import Fields, digest
from eureka.dare.display import DisplayView, Observatory
from eureka.dare.domain.authority import Rejected
from eureka.dare.executor_resources import ResourceChange
from eureka.governance import Governance
from eureka.research_reads import ResearchReads


@dataclass(frozen=True)
class BrowserIdentity:
    """The deployment pairs a separate, random browser access code with one existing bearer."""

    name: str
    access_digest: bytes
    bearer: str


class Screen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: Literal[
        "entry",
        "goals",
        "decisions",
        "decision_rounds",
        "research_foundation",
        "methods",
        "knowledge",
        "timeline",
        "events",
        "coverage",
        "evidence",
        "operations",
        "diagnostics",
        "budget",
        "executors",
        "tasks",
        "task",
        "record",
        "preview",
        "review",
        "publish",
    ]
    cursor: str = Field(default="", max_length=512)
    kind: (
        Literal[
            "research_protocol",
            "confirmation_protocol",
            "configured_method",
            "method_candidate",
            "strategy",
        ]
        | None
    ) = None
    ref: UUID | None = None
    claim_ref: UUID | None = None
    source_ref: UUID | None = None
    projection: str = Field(default="", max_length=128, pattern=r"^([a-f0-9]{64})?$")
    review: UUID | None = None
    decision: Literal["approve", "reject"] | None = None
    reason: str = Field(default="", max_length=4096)
    key: UUID | None = None


Quantity = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,18})$", strict=True)]
Unit = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class ExecutorEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: Literal["configure_executor"]
    ref: UUID
    key: UUID
    consent_version: Quantity
    version: Quantity
    disabled: Annotated[bool, Field(strict=True)]
    max_seconds: Annotated[int, Field(strict=True, ge=1, le=2147483647)] | None
    unit_limits: dict[Unit, Quantity] = Field(max_length=128)

    def change(self) -> ResourceChange:
        consent, version = int(self.consent_version), int(self.version)
        limits = {unit: int(value) for unit, value in self.unit_limits.items()}
        if not consent or max(consent, version, *limits.values()) > 2**63 - 1:
            raise Rejected("bad_request")
        return ResourceChange(self.ref, consent, version, self.disabled, self.max_seconds, limits)


_SCREEN = TypeAdapter(Screen | ExecutorEdit)


class DisplayQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view: DisplayView = "live"
    ref: UUID | None = None
    goal: UUID | None = None
    pin: UUID | None = None
    claim: UUID | None = None
    source: UUID | None = None
    offset: int = Field(default=0, ge=0, le=100_000)


def _browser_numbers(value: object) -> object:
    # Preserve PostgreSQL bigint quantities exactly through JavaScript's JSON parser.
    if isinstance(value, int) and abs(value) > 2**53 - 1:
        return str(value)
    if isinstance(value, dict):
        return {k: _browser_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_browser_numbers(v) for v in value]
    return value


def create_workspace(
    reads: ResearchReads,
    arp: OfflineARP,
    evidence: OfflineEvidence,
    governance: Governance,
    identities: tuple[BrowserIdentity, ...],
    *,
    participation_url: str | None = None,
    synthetic_preview: bool = False,
    observatory: Observatory | None = None,
) -> FastAPI:
    project = reads.project
    roster = {identity.access_digest: identity for identity in identities}
    bearers = {digest(identity.bearer) for identity in identities}
    if (
        project != arp.member.owner.project
        or project != governance.project
        or project != evidence.project
        or len(roster) != len(identities)
        or bearers.intersection(roster)
    ):
        raise ValueError("A workspace requires one project and distinct browser credentials")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/display")
    def display(request: Request) -> JSONResponse:
        if observatory is None:
            return error(Rejected("unavailable"))
        try:
            query = dict(request.query_params)
            if len(request.url.query) > 256 or len(query) != len(
                request.query_params.multi_items()
            ):
                raise Rejected("bad_request")
            params = DisplayQuery.model_validate(query)
            if (
                (params.ref is not None and params.offset)
                or (
                    params.view != "knowledge"
                    and (params.claim is not None or params.source is not None)
                )
                or (
                    params.pin is not None
                    and (params.view != "live" or params.ref or params.offset)
                )
            ):
                raise Rejected("bad_request")
            result = observatory.read(
                project,
                params.view,
                params.ref,
                params.goal,
                params.offset,
                claim=params.claim,
                source=params.source,
                pin=params.pin,
            )
            return JSONResponse(jsonable_encoder(result), headers={"Cache-Control": "no-store"})
        except ValidationError:
            return error(Rejected("bad_request"))
        except Rejected as exc:
            return error(exc)
        except (psycopg.OperationalError, OSError):
            return error(Rejected("unavailable"))

    def render(screen: Screen | ExecutorEdit, identity: BrowserIdentity) -> Fields:
        view, token = screen.view, identity.bearer
        if synthetic_preview and (
            isinstance(screen, ExecutorEdit) or view in {"review", "publish"}
        ):
            raise Rejected("scope_denied")
        if isinstance(screen, ExecutorEdit):
            return reads.executor_resources(token, key=screen.key, change=screen.change())
        if view == "executors":
            return reads.executor_resources(token, cursor=screen.cursor)
        if view == "entry":
            result = dict(identity=identity.name, **reads.browser_entry(token))
            if synthetic_preview:
                result.update(
                    data_type="synthetic",
                    can_manage_executors=False,
                    can_review=False,
                    can_publish=False,
                )
            if participation_url is not None:
                result["participation_url"] = participation_url
            return result
        if view in ("timeline", "evidence", "coverage", "diagnostics", "goals", "decisions"):
            return reads.query(view, project, token, cursor=screen.cursor)
        if view == "events":
            return reads.browser_events(token, screen.cursor)
        if view == "decision_rounds":
            if screen.ref and screen.cursor:
                raise Rejected("bad_request")
            return reads.decision_rounds(token, screen.cursor, screen.ref)
        if view == "research_foundation":
            return reads.research_foundation(token, screen.cursor, screen.ref)
        if view == "methods":
            if (screen.ref is None) != (screen.kind is None) or (screen.ref and screen.cursor):
                raise Rejected("bad_request")
            return reads.methods(
                token, screen.cursor, screen.kind or "", str(screen.ref) if screen.ref else ""
            )
        query = {"cursor": screen.cursor} if screen.cursor else {}
        if view == "knowledge":
            filters = {"claim_ref": screen.claim_ref, "source_ref": screen.source_ref}
            if screen.ref is not None:
                if screen.cursor or any(filters.values()):
                    raise Rejected("bad_request")
                return reads.knowledge_history(token, screen.ref)
            query.update({name: str(ref) for name, ref in filters.items() if ref is not None})
            return evidence.browser_knowledge(token, query)
        if view in ("operations", "budget"):
            op = "getProjectOperations" if view == "operations" else "getProjectBudgetAccounts"
            return reads.dispatch(Call(op, str(project), "", token, "", {}, query))
        if view == "tasks":
            return arp.dispatch(Call("listTasks", "", "", token, "", {}, query), "")
        if screen.ref is None:
            raise Rejected("bad_request")
        ref = str(screen.ref)
        if view == "task":
            return arp.dispatch(Call("getTask", ref, "", token, "", {}, {}), "")
        if view == "record":
            return evidence.dispatch(Call("getAuthorizedRecord", ref, "", token, "", {}, {}))
        body: Fields = {"judgment_ref": ref}
        if view == "preview":
            return governance.dispatch(Call("previewPublication", "", "", token, "", body, {}))
        if not screen.key or not screen.reason.strip() or not screen.projection:
            raise Rejected("bad_request")
        body.update(public_projection_ref=screen.projection, reason=screen.reason)
        if view == "review" and screen.decision:
            op = "recordPublicationReview"
            body["decision"] = screen.decision
        elif view == "publish" and screen.review:
            op = "publishReviewedJudgment"
            body["independent_review_ref"] = str(screen.review)
        else:
            raise Rejected("bad_request")
        return governance.dispatch(Call(op, "", str(screen.key), token, "", body, {}))

    @app.post("/workspace")
    async def workspace(request: Request) -> JSONResponse:
        try:
            scheme, _, code = header(request, "authorization").partition(" ")
            identity = roster.get(digest(code))
            if scheme != "Bearer" or not code or len(code) > 2048 or identity is None:
                raise Rejected("invalid_credential")
            screen = _SCREEN.validate_python(decode(await bounded(request, 16384)))
            result = await run_in_threadpool(render, screen, identity)
            return JSONResponse(_browser_numbers(result), headers={"Cache-Control": "no-store"})
        except ValidationError:
            return error(Rejected("bad_request"))
        except Rejected as exc:
            return error(exc)
        except (psycopg.OperationalError, OSError):
            return error(Rejected("unavailable"))

    return app
