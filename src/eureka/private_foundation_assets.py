"""Install the fixed WP-01 code artifact inside a new synthetic Preview bootstrap transaction."""

import hashlib
import json
import re
from os import environ
from pathlib import Path

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.domain.authority import Rejected, Scope
from eureka.dare.materials import validate_fields
from eureka.dare.research_foundation import CodeSnapshot
from eureka.private_bootstrap import source_version
from eureka.private_config import PrivateConfig
from eureka.private_runtime import PreviewBuild

# A complete program with a filename and language, separately versioned from observational data.
CODE = "def count_items(items):\n    return len(items)\n"
ARCHIVE = {"language": "python", "path": "counter.py", "source": CODE}
CODE_BYTES = json.dumps(ARCHIVE, sort_keys=True, separators=(",", ":")).encode()
CODE_SHA256 = hashlib.sha256(CODE_BYTES).hexdigest()
CODE_NAME = "wp01/code/sha256/" + CODE_SHA256
BUILD_FILE = Path("/run/eureka-preview/build.json")


def install_preview_code(
    db: Connection, config: PrivateConfig, *, mechanism: bool = False
) -> CodeSnapshot:
    """Called by the trusted installer after install_project, before its outer transaction commits."""
    if environ.get("EUREKA_PRIVATE_PREVIEW") != "1":
        raise Rejected("synthetic_preview_required")
    build = PreviewBuild.model_validate_json(BUILD_FILE.read_bytes())
    if (
        build.work_package != ("WP-03" if mechanism else "WP-01")
        or build.freshness != "current"
        or not re.fullmatch("preview_[0-9a-f]{12}", db.info.dbname or "")
    ):
        raise Rejected("synthetic_preview_required")
    return _install_code(db, config, mechanism)


def install_agenda_code(db: Connection, config: PrivateConfig) -> CodeSnapshot:
    if environ.get("EUREKA_PRIVATE_PREVIEW") == "1":
        raise Rejected("private_development_only")
    return _install_code(db, config, True)


def _install_code(db: Connection, config: PrivateConfig, mechanism: bool) -> CodeSnapshot:
    ctx = config.context("manager")
    # Both bootstrap anchors were inserted atomically and have immutable transaction IDs.
    if not db.execute(
        """SELECT 1 FROM recovery_control c, project p
        JOIN research_goal g ON g.project_id=p.id
        JOIN artifact_version a ON a.project_id=p.id
        JOIN grant_record r ON r.project_id=p.id AND r.id=%s
        WHERE c.phase='live' AND c.lineage=%s AND (SELECT count(*) FROM project)=1
        AND (p.id,g.id,a.id,r.actor_id)=(%s,%s,%s,%s)
        AND g.created_xid=pg_current_xact_id() AND a.created_xid=pg_current_xact_id()
        AND r.scopes @> %s::text[] AND r.revoked_at IS NULL AND NOT r.pending
        AND r.expires_at>clock_timestamp()""",
        (
            ctx.grant,
            config.lineage,
            ctx.project,
            config.ref("goal"),
            config.ref("source"),
            ctx.actor,
            [Scope.ADMIN, Scope.JUDGMENT_APPEND],
        ),
    ).fetchone():
        raise Rejected("fresh_authorized_preview_required")
    # The versioned conditional put verifies bytes on retry, including after an aborted install.
    archive, raw, sha, name = ARCHIVE, CODE_BYTES, CODE_SHA256, CODE_NAME
    if mechanism:
        from eureka.counter_experiment import code_archive

        archive = code_archive()
        raw = json.dumps(archive, sort_keys=True, separators=(",", ":")).encode()
        sha = hashlib.sha256(raw).hexdigest()
        name = "wp03/code/sha256/" + sha
    fields: dict[str, object] = {key: [value] for key, value in archive.items()}
    validate_fields(raw, fields)
    version = source_version(config, name, raw)
    ref = config.ref(name)
    schema = config.ref("wp03/code-schema/v1" if mechanism else "wp01/code-schema/v1")
    db.execute(
        "INSERT INTO material_schema VALUES (%s,%s,'task_artifact',%s)",
        (ctx.project, schema, Jsonb(fields)),
    )
    db.execute(
        """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,media_type,visibility,schema_id)
        VALUES (%s,%s,%s,%s,%s,'application/json','public',%s)""",
        (ctx.project, ref, version, sha, len(raw), schema),
    )
    return CodeSnapshot(artifact_ref=ref, object_version=version, sha256=sha, form="full_source")
