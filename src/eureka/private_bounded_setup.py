"""Install the approved local exploration object and its finite resource envelope."""

import hashlib
import json
from importlib.resources import files
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from eureka.dare.domain.research import Coverage, Goal
from eureka.dare.practice_contracts import PRACTICE
from eureka.private_config import PrivateConfig
from eureka.research_sdk.bounded_sort import SUBJECT

PROTOCOL = "bounded-study@1"
# The original archive released by the bounded host before explicit permutations.
LEGACY_SOURCE_SHA256 = "45984d76d5be38e1ec0538c6ef8d180264983b19b2fb37a9d931836825326097"


def archive() -> bytes:
    source = files("eureka.research_sdk").joinpath("bounded_sort.py").read_text(encoding="utf-8")
    return json.dumps({"source": source}, sort_keys=True, separators=(",", ":")).encode()


def install(
    db: Connection, config: PrivateConfig, policy: UUID, title: str, *, practice: bool = False
) -> Goal:
    from eureka.private_bootstrap import source_version

    data = archive()
    digest = hashlib.sha256(data).hexdigest()
    name = "bounded/sort/" + digest
    project, pack, source, schema = (
        config.ref(key) for key in ("project", "bounded/pack", name, "bounded/source-schema")
    )
    version = source_version(config, name, data)
    db.execute(
        "INSERT INTO material_schema VALUES (%s,%s,'task_artifact',%s)",
        (project, schema, Jsonb({"source": [json.loads(data)["source"]]})),
    )
    db.execute(
        """INSERT INTO artifact_version(project_id,id,object_version,sha256,byte_length,
            media_type,visibility,schema_id) VALUES (%s,%s,%s,%s,%s,'application/json','public',%s)""",
        (project, source, version, digest, len(data), schema),
    )
    profile = dict(
        kind="observation_pack",
        version_ref=PROTOCOL,
        subject_identity_rule_ref=SUBJECT,
        probe_ref=digest,
        comparison_policy_ref="exact-comparison-count@1",
        window_policy_ref=PRACTICE if practice else "development-inputs-only@1",
        budget_policy_ref="C1-129",
        source_refs=[str(source)],
    )
    db.execute(
        """INSERT INTO approved_method VALUES
        (%s,%s,%s,%s,'pilot','bounded-reading@1',%s)""",
        (project, config.ref("bounded/method"), policy, PROTOCOL, digest),
    )
    db.execute(
        """INSERT INTO research_pack VALUES
            (%s,%s,%s,%s,%s,'bounded-observe','bounded-reading@1',1800,%s,8)""",
        (project, pack, policy, PROTOCOL, Jsonb(profile), Jsonb({"action": 10})),
    )
    return Goal(
        config.ref("goal"),
        title,
        pack,
        (Coverage(SUBJECT, "development", config.created, source, SUBJECT),),
    )
