"""Validation and deterministic replay for the synthetic insole format."""

import json
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_ORDINALS = 10_000
MAX_PAGE_SIZE = 500
CONTACT_THRESHOLD_KPA = 20
CALCULATION_VERSION = 1

Side = Literal["left", "right"]
Ordinal = Annotated[int, Field(ge=0, le=2_147_483_647)]
Pressure = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class InvalidFixture(ValueError):
    """The uploaded bytes do not meet the synthetic v1 contract."""


class FixtureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class SideBounds(FixtureModel):
    rows: Annotated[int, Field(ge=1, le=16)]
    cols: Annotated[int, Field(ge=1, le=16)]
    first_ordinal: Ordinal
    last_ordinal: Ordinal
    interval_ms: Annotated[int, Field(ge=1, le=1_000)]

    @model_validator(mode="after")
    def validate_range(self):
        if not 1 <= self.expected <= MAX_ORDINALS:
            raise ValueError("invalid ordinal range")
        return self

    @property
    def expected(self) -> int:
        return self.last_ordinal - self.first_ordinal + 1

    def offset_ms(self, ordinal: int) -> int:
        return (ordinal - self.first_ordinal) * self.interval_ms


class Sides(FixtureModel):
    left: SideBounds
    right: SideBounds

    def bounds(self, side: Side) -> SideBounds:
        return self.left if side == "left" else self.right


class Frame(FixtureModel):
    side: Side
    ordinal: Ordinal
    elapsed_ms: Annotated[int, Field(ge=0)]
    values: Annotated[list[Pressure], Field(min_length=1, max_length=256)]


class Fixture(FixtureModel):
    schema_version: int
    generator_version: Annotated[str, Field(pattern=r"^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$")]
    synthetic: bool
    capture_id: str
    started_at: Annotated[str, Field(max_length=40)]
    unit: Literal["kPa"]
    calibration: Literal["synthetic_identity"]
    sides: Sides
    frames: Annotated[list[Frame], Field(min_length=1, max_length=MAX_ORDINALS)]

    @field_validator("capture_id")
    @classmethod
    def normalize_identity(cls, value: str) -> str:
        identity = UUID(value)
        if value != str(identity):
            raise ValueError("noncanonical capture identity")
        return value

    @field_validator("started_at")
    @classmethod
    def require_utc(cls, value: str) -> str:
        if "T" not in value or datetime.fromisoformat(value).utcoffset() != timedelta(0):
            raise ValueError("expected UTC timestamp")
        return value

    @model_validator(mode="after")
    def validate_frames(self):
        if self.schema_version != 1 or not self.synthetic:
            raise ValueError("unsupported fixture type")
        if self.sides.left.expected + self.sides.right.expected > MAX_ORDINALS:
            raise ValueError("too many declared ordinals")

        last_ordinal: dict[Side, int] = {}
        for frame in self.frames:
            bounds = self.sides.bounds(frame.side)
            if not bounds.first_ordinal <= frame.ordinal <= bounds.last_ordinal:
                raise ValueError("ordinal outside recording bounds")
            if frame.ordinal <= last_ordinal.get(frame.side, -1):
                raise ValueError("nonmonotonic or duplicate ordinal")
            if frame.elapsed_ms != bounds.offset_ms(frame.ordinal):
                raise ValueError("offset differs from the declared clock")
            if len(frame.values) != bounds.rows * bounds.cols:
                raise ValueError("pressure grid mismatch")
            last_ordinal[frame.side] = frame.ordinal
        return self


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidFixture("invalid fixture")
        result[key] = value
    return result


def _reject_constant(_: str):
    raise InvalidFixture("invalid fixture")


def parse_fixture(raw: bytes) -> Fixture:
    """Validate without exposing supplied field names or values in errors."""
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise InvalidFixture("invalid fixture")
    try:
        decoded = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant,
        )
        return Fixture.model_validate(decoded)
    except (ValueError, OverflowError, RecursionError):
        raise InvalidFixture("invalid fixture") from None


def session_summary(session_id: str, digest: str, fixture: Fixture) -> dict:
    side_results = {}
    for side in ("left", "right"):
        bounds = fixture.sides.bounds(side)
        observed = sum(frame.side == side for frame in fixture.frames)
        side_results[side] = {
            **bounds.model_dump(),
            "expected": bounds.expected,
            "observed": observed,
            "gaps": bounds.expected - observed,
        }
    return {
        "id": session_id,
        "capture_id": fixture.capture_id,
        "source_sha256": digest,
        "schema_version": fixture.schema_version,
        "generator_version": fixture.generator_version,
        "started_at": fixture.started_at,
        "unit": fixture.unit,
        "calibration": fixture.calibration,
        "synthetic": fixture.synthetic,
        "sides": side_results,
        "calculation_version": CALCULATION_VERSION,
        "metrics": {
            "contact_threshold_kpa": CONTACT_THRESHOLD_KPA,
            "cadence": {"available": False, "reason": "insufficient_contiguous_samples"},
        },
    }


def frame_page(fixture: Fixture, side: Side, start: int, limit: int) -> list[dict]:
    bounds = fixture.sides.bounds(side)
    frames = {frame.ordinal: frame for frame in fixture.frames if frame.side == side}
    page = []
    for ordinal in range(
        max(start, bounds.first_ordinal), min(start + limit, bounds.last_ordinal + 1)
    ):
        entry = {"ordinal": ordinal, "elapsed_ms": bounds.offset_ms(ordinal)}
        frame = frames.get(ordinal)
        if frame is None:
            page.append({**entry, "status": "missing"})
        else:
            page.append(
                {
                    **entry,
                    "status": "present",
                    "values": frame.values,
                    "max_kpa": max(frame.values),
                    "contact_count": sum(value >= CONTACT_THRESHOLD_KPA for value in frame.values),
                },
            )
    return page
