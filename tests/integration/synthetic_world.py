"""Private QA environment. Only publish() produces research-visible inputs."""

import hashlib
import json
import secrets
from contextlib import closing
from dataclasses import asdict, dataclass
from uuid import UUID, uuid4

from mypy_boto3_s3 import S3Client

from eureka.material_buckets import HIDDEN, MATERIALS

from .synthetic_proposer import Observation


@dataclass(frozen=True)
class SealedWorld:
    ref: str
    version: str
    digest: str

    @classmethod
    def register(cls, admin: S3Client, family: str, outage: bool) -> "SealedWorld":
        ref = str(uuid4())
        params = {
            "family": family,
            "base": secrets.randbelow(64) + 16,
            "holdout_base": secrets.randbelow(64) + 96,
            "orientation": secrets.choice((-1, 1)),
            "residual": 3 + secrets.randbelow(6) if family in ("A", "C") else 0,
            "bias": 3 + secrets.randbelow(6) if family in ("B", "C") else 0,
            "noise": secrets.choice((-1, 0, 1)) if family == "D" else 0,
            "comparable": not (family == "D" and outage),
            "unit": str(uuid4()),
            "key": secrets.token_hex(32),
        }
        raw = json.dumps(params, sort_keys=True).encode()
        put = admin.put_object(Bucket=HIDDEN, Key=ref, Body=raw, IfNoneMatch="*")
        return cls(ref, put["VersionId"], hashlib.sha256(raw).hexdigest())

    def _read(self, admin: S3Client) -> dict[str, object]:
        obj = admin.get_object(Bucket=HIDDEN, Key=self.ref, VersionId=self.version)
        with closing(obj["Body"]) as body:
            raw = body.read()
        if hashlib.sha256(raw).hexdigest() != self.digest:
            raise ValueError("world commitment changed")
        params: dict[str, object] = json.loads(raw)
        return params

    def publish(self, admin: S3Client, project: UUID, source: UUID) -> tuple[str, str, int]:
        p = self._read(admin)
        base, residual, bias, noise = (
            int(str(p[k])) for k in ("base", "residual", "bias", "noise")
        )
        current = base + residual + noise
        observation = Observation(
            base,
            current,
            base,
            current + bias,
            "input@1",
            "input@1" if p["comparable"] else "unknown",
        )
        raw = json.dumps(asdict(observation), sort_keys=True).encode()
        put = admin.put_object(
            Bucket=MATERIALS,
            Key=f"{project}/{source}",
            Body=raw,
            ContentType="application/json",
            IfNoneMatch="*",
        )
        return put["VersionId"], hashlib.sha256(raw).hexdigest(), len(raw)

    def confirmation_inputs(self, admin: S3Client) -> tuple[bytes, UUID]:
        data = self._read(admin)
        return bytes.fromhex(str(data["key"])), UUID(str(data["unit"]))

    def blind_subject(self, admin: S3Client) -> "CounterSubject":
        data = self._read(admin)
        return CounterSubject(
            int(str(data["holdout_base"])),
            int(str(data["residual"])),
            int(str(data["orientation"])),
        )

    def reveal(self, admin: S3Client) -> tuple[str, bool]:
        p = self._read(admin)
        return str(p["family"]), bool(p["comparable"])


@dataclass(frozen=True)
class CounterSubject:
    """Offline measured controller. Input and orientation are independent of the scoring key."""

    stimulus: int
    displacement: int
    orientation: int

    def action(self, arm: str) -> int:
        reading = self.stimulus + (self.displacement if arm == "candidate" else 0)
        return self.orientation if reading > self.stimulus + 1 else -self.orientation
