"""Canonical offline event plan validation and digest."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def job_digest(job: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(job, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def validate_event_job(
    job: dict[str, Any], *, maximum_events: int = 512, maximum_duration_ns: int = 86_400_000_000_000
) -> None:
    """Validate offline event arithmetic before adapter access."""
    if set(job) != {
        "job_id",
        "profile",
        "mode",
        "events",
        "total_duration_ns",
        "allow_frequency_adjustment",
    }:
        raise ValueError("Unexpected job fields")
    identifier = job["job_id"]
    if (
        not isinstance(identifier, str)
        or len(identifier) != 32
        or any(c not in "0123456789abcdef" for c in identifier)
        or int(identifier, 16) == 0
    ):
        raise ValueError("Invalid job identity")
    if (
        job["profile"] != "rf-events/1"
        or job["mode"] not in {"tone", "wspr", "qrss", "fskcw", "dfcw", "cw"}
        or type(job["allow_frequency_adjustment"]) is not bool
    ):
        raise ValueError("Invalid job profile or mode")

    def decimal(value: Any) -> int:
        if (
            not isinstance(value, str)
            or not value.isascii()
            or not value.isdecimal()
            or len(value) > 20
            or (len(value) > 1 and value.startswith("0"))
        ):
            raise ValueError("Invalid decimal")
        number = int(value)
        if number > 2**64 - 1:
            raise ValueError("decimal exceeds uint64")
        return number

    total = decimal(job["total_duration_ns"])
    events = job["events"]
    if (
        not 0 < total <= maximum_duration_ns
        or not isinstance(events, list)
        or not 0 < len(events) <= maximum_events
    ):
        raise ValueError("Unbounded event job")
    offset = 0
    for event in events:
        if not isinstance(event, dict) or type(event.get("rf_on")) is not bool:
            raise ValueError("Invalid RF state")
        fields = {"offset_ns", "duration_ns", "rf_on"}
        if event["rf_on"]:
            fields.add("frequency_nhz")
            if decimal(event.get("frequency_nhz")) == 0:
                raise ValueError("Zero RF frequency")
        if set(event) != fields:
            raise ValueError("Unexpected event fields")
        duration = decimal(event["duration_ns"])
        if decimal(event["offset_ns"]) != offset or duration <= 0:
            raise ValueError("Discontinuous or empty event")
        offset += duration
        if offset > total:
            raise ValueError("Event exceeds job bound")
    if offset != total:
        raise ValueError("Events do not fill the job")
