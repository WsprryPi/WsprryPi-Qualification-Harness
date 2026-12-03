"""Private bounded USB byte evidence; evidence failures never prevent cleanup."""

from __future__ import annotations

import json
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any

from wsprrypi_qualification.pico_wire import (
    ByteStream,
    PicoWireError,
    loads,
    validate_contract,
)


class WireAudit:
    def __init__(self, path: Path) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.file = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        self.lock = threading.Lock()
        self.sequence = 0
        self.error: str | None = None
        self.cleaning_up = False

    def record(
        self, carrier: str, phase: str, io_id: int, data: bytes = b"", error: str | None = None
    ) -> None:
        with self.lock:
            self.sequence += 1
            value = dict(
                schema_version=1,
                sequence=self.sequence,
                monotonic_ns=str(time.monotonic_ns()),
                carrier=carrier,
                phase=phase,
                io_id=io_id,
                data_hex=data.hex(),
                error=error,
            )
            try:
                self.file.write(json.dumps(value, separators=(",", ":")) + "\n")
                self.file.flush()
                os.fsync(self.file.fileno())
            except OSError as caught:
                self.error = str(caught)
        if self.error is not None and not self.cleaning_up:
            raise PicoWireError(
                "Pico wire evidence unavailable; cleanup remains permitted: " + self.error
            )

    def close(self) -> None:
        self.cleaning_up = True
        try:
            self.record("management", "sealed", 0)
        finally:
            self.file.close()
        if self.error is not None:
            raise PicoWireError("Pico wire evidence could not be sealed: " + self.error)


class AuditedStream:
    def __init__(self, stream: ByteStream, audit: WireAudit, carrier: str) -> None:
        self.stream, self.audit, self.carrier = stream, audit, carrier
        self.io_id = 0

    def read(self, maximum: int, deadline: float) -> bytes:
        self.io_id += 1
        try:
            data = self.stream.read(maximum, deadline)
        except BaseException as error:
            self.audit.record(
                self.carrier,
                "read_timeout" if isinstance(error, TimeoutError) else "read_failed",
                self.io_id,
                error=type(error).__name__,
            )
            raise
        self.audit.record(self.carrier, "read", self.io_id, data)
        return data

    def write(self, data: bytes, deadline: float) -> None:
        self.io_id += 1
        self.audit.record(self.carrier, "write_requested", self.io_id, data)
        try:
            self.stream.write(data, deadline)
        except BaseException as error:
            self.audit.record(self.carrier, "write_failed", self.io_id, error=type(error).__name__)
            raise
        self.audit.record(self.carrier, "write_complete", self.io_id)

    def close(self) -> None:
        self.stream.close()


def _frames(data: bytes, direction: str) -> list[dict[str, Any]]:
    result = []
    while data:
        header_size = 8
        if len(data) < header_size:
            raise PicoWireError("Truncated USB evidence frame")
        if data[:4] != b"UMP1":
            raise PicoWireError("Invalid management evidence framing")
        count = int.from_bytes(data[4:8], "big")
        limit = 32768 if direction == "out" else 65536
        if not 0 < count <= limit or len(data) < header_size + count:
            raise PicoWireError("Invalid USB evidence length")
        payload, data = data[header_size : header_size + count], data[header_size + count :]
        result.append(loads(payload))
    return result


def _validate_wire_audit(
    path: Path,
    job_ids: set[str],
    target: dict[str, Any],
    time_evidence: Path | None = None,
    native_records: list[dict[str, Any]] | None = None,
    snapshot_pairs: dict[str, tuple[dict[str, Any], dict[str, Any]]] | None = None,
) -> None:
    raw = path.read_bytes()
    if not raw.endswith(b"\n"):
        raise PicoWireError("USB evidence is unsealed or truncated")
    records = [loads(line) for line in raw.splitlines()]
    if not records or records[-1]["phase"] != "sealed":
        raise PicoWireError("USB evidence lacks its final seal")
    streams = {"in": bytearray(), "out": bytearray()}
    pending: set[tuple[str, int]] = set()
    seen_io: set[tuple[str, int]] = set()
    previous_ns = 0
    owned_intervals: list[tuple[int, int]] = []
    for index, record in enumerate(records, 1):
        validate_contract(record, "usb-io")
        if (
            set(record)
            != {
                "schema_version",
                "sequence",
                "monotonic_ns",
                "carrier",
                "phase",
                "io_id",
                "data_hex",
                "error",
            }
            or type(record["schema_version"]) is not int
            or record["schema_version"] != 1
            or record["sequence"] != index
        ):
            raise PicoWireError("USB evidence shape or sequence differs")
        carrier, phase = record["carrier"], record["phase"]
        if carrier != "management" or int(record["monotonic_ns"]) < previous_ns:
            raise PicoWireError("USB evidence carrier or time ordering differs")
        previous_ns = int(record["monotonic_ns"])
        key = (carrier, record["io_id"])
        if phase == "sealed" and index != len(records):
            raise PicoWireError("USB evidence contains an early seal")
        if phase in {"write_requested", "read", "read_timeout"}:
            if key in seen_io:
                raise PicoWireError("USB IO identity reused")
            seen_io.add(key)
        if phase == "write_requested":
            if key in pending:
                raise PicoWireError("USB write identity reused")
            pending.add(key)
            streams["out"].extend(bytes.fromhex(record["data_hex"]))
        elif phase == "write_complete":
            if key not in pending:
                raise PicoWireError("USB write completion has no matching request")
            pending.remove(key)
        elif phase == "read":
            streams["in"].extend(bytes.fromhex(record["data_hex"]))
        elif phase not in {"read_timeout", "sealed"}:
            raise PicoWireError("Passing campaign contains failed USB IO")
    if pending:
        raise PicoWireError("USB evidence contains ambiguous writes")
    if job_ids and native_records is None:
        raise PicoWireError("Native execution evidence is required for every job")
    sent = _frames(bytes(streams["out"]), "out")
    received = _frames(bytes(streams["in"]), "in")
    if len(sent) != len(received) or not sent:
        raise PicoWireError("Management response/ACK coverage is incomplete")
    session = received[0]["session"]
    awaiting_ack = False
    time_exchanges: list[tuple[dict[str, Any], dict[str, Any]]] = []
    evidence_reads: list[tuple[str, dict[str, Any]]] = []
    tone_starts: set[str] = set()
    observed_times = {
        q["id"]: int(record["monotonic_ns"])
        for record in records
        if record["phase"] == "write_requested" and record["carrier"] == "management"
        for q in _frames(bytes.fromhex(record["data_hex"]), "out")
        if q["operation"] == "request"
    }
    native_intervals: dict[str, list[int]] = {}
    for index, (request, response) in enumerate(zip(sent, received, strict=True)):
        operation = request["operation"]
        if operation != ("hello" if index == 0 else "ack" if awaiting_ack else "request"):
            raise PicoWireError("Management delivery sequence differs")
        if operation == "request":
            if response["delivery_required"] is not True:
                raise PicoWireError("Management response lacks delivery confirmation")
            awaiting_ack = True
        else:
            awaiting_ack = False
        if (
            response["id"] != request["id"]
            or response["target"] != target
            or response["session"] != session
            or (
                operation != "hello"
                and (request["target"] != target or request["session"] != session)
            )
            or response["status"]
            != (
                202
                if native_records is not None
                and request.get("path") == "/api/control/v1/test-tone/start"
                else 200
            )
        ):
            raise PicoWireError("Management response binding differs")
        if request["operation"] == "request":
            if request["path"] in {"/api/usb/v1/time/sample", "/api/usb/v1/time/submit"}:
                time_exchanges.append((request, response))
                if time_evidence is None:
                    raise PicoWireError("USB time observations lack bound host-clock evidence")
            resource_path = request["path"]
            data = loads(response["body"])
            tone_action = resource_path.removeprefix("/api/control/v1/test-tone/")
            finite_tone = native_records is not None and tone_action in {"review", "start", "stop"}
            if native_records is not None:
                evidence_reads.append((resource_path, data))
                if request["method"] == "POST" and finite_tone:
                    body = loads(request["body"])
                    validate_contract(body, "control", "test-tone-" + tone_action + "-request")
                    if body["target"] != target or data["target"] != target:
                        raise PicoWireError("Test Tone exchange belongs to another target")
                    if tone_action == "start":
                        job = data["job"]
                        if (
                            job["job_id"] in tone_starts
                            or job["request_id"] != body["request_id"]
                            or job["admission_revision"] != request["if_match"]
                            or any(
                                body["tone"][key] != job[key]
                                for key in ("duration_ms", "carrier_hz", "engine")
                            )
                            or body["tone"]["expected_drive_ma"] != job["boot_drive_ma"]
                        ):
                            raise PicoWireError(
                                "Test Tone start was repeated or its binding differs"
                            )
                        tone_starts.add(job["job_id"])
                    if tone_action == "stop":
                        raise PicoWireError("Passing capture contains an interrupted Test Tone")
                if resource_path == "/api/control/v1/operations":
                    observed_job = data["job"]
                elif resource_path.startswith("/api/control/v1/test-tone/") and data.get("job"):
                    observed_job = dict(
                        job_id=data["job"]["job_id"], state=data["job"]["native_state"]
                    )
                else:
                    observed_job = {}
                identifier = observed_job.get("job_id")
                if identifier in job_ids and observed_job.get("state") in {
                    "armed",
                    "running",
                    "complete",
                }:
                    now = observed_times[request["id"]]
                    interval = native_intervals.setdefault(identifier, [now, now])
                    interval[1] = now
            if (
                request["method"] != "GET"
                and not (finite_tone and request["method"] == "POST")
                and (request["method"] != "POST" or request["path"] != "/api/usb/v1/time/submit")
            ):
                raise PicoWireError("Pico campaign contains a forbidden settings mutation")
        if request["operation"] == "ack" and (
            response["delivery_required"] is not False
            or loads(response["body"]) != {"acknowledged": True}
        ):
            raise PicoWireError("Management delivery ACK is unconfirmed")

    if native_records is not None:
        expected_starts = set()

        def require_reply(path: str, value: dict[str, Any]) -> None:
            if (path, value) not in evidence_reads:
                raise PicoWireError("Native transaction differs from the USB response bytes")

        for record in native_records:
            if record["kind"] == "native_schedule":
                for field in ("planned", "accepted"):
                    require_reply("/api/control/v1/operations", record[field])
                if snapshot_pairs is not None:
                    before, prepared = snapshot_pairs[record["job_id"]]
                    planned_at = evidence_reads.index(
                        ("/api/control/v1/operations", record["planned"])
                    )
                    accepted_at = evidence_reads.index(
                        ("/api/control/v1/operations", record["accepted"]), planned_at + 1
                    )
                    for snapshot, exchanges in (
                        (before, evidence_reads[:planned_at]),
                        (prepared, evidence_reads[accepted_at + 1 :]),
                    ):
                        for resource in (
                            "gps",
                            "rf-calibration",
                            "capabilities",
                            "ntp-observations",
                            "status",
                            "config",
                        ):
                            if ("/api/control/v1/" + resource, snapshot[resource]) not in exchanges:
                                raise PicoWireError(
                                    "Native snapshot differs from its USB observations"
                                )
                for field in ("terminal", "released_status"):
                    if not any(
                        path == "/api/control/v1/status"
                        and all(record[field].get(k) == v for k, v in value["job"].items())
                        for path, value in evidence_reads
                    ):
                        raise PicoWireError("Native terminal evidence differs from USB status")
            else:
                for receipt in record["receipts"]:
                    require_reply("/api/control/v1/test-tone/review", receipt["review"])
                    require_reply("/api/control/v1/test-tone/start", receipt["started"])
                    rid = receipt["started"]["job"]["request_id"]
                    require_reply(
                        f"/api/control/v1/test-tone/status?device_id={target['device_id']}&boot_id={target['boot_id']}&request_id={rid}",
                        receipt["terminal"],
                    )
                    expected_starts.add(receipt["started"]["job"]["job_id"])
        if expected_starts != tone_starts or set(native_intervals) != job_ids:
            raise PicoWireError("Native job coverage differs from USB evidence")
        owned_intervals = [(first, last) for first, last in native_intervals.values()]
    if awaiting_ack:
        raise PicoWireError("Management delivery remains unacknowledged")
    if time_evidence is not None:
        from wsprrypi_qualification.pico_time import validate_time_evidence

        if len(owned_intervals) != len(job_ids):
            raise PicoWireError("Controller time evidence lacks complete owned RF intervals")
        validate_time_evidence(time_evidence, target, time_exchanges, received[0], owned_intervals)


def validate_wire_audit(
    path: Path,
    job_ids: set[str],
    target: dict[str, Any],
    *,
    time_evidence: Path | None = None,
    native_records: list[dict[str, Any]] | None = None,
    snapshot_pairs: dict[str, tuple[dict[str, Any], dict[str, Any]]] | None = None,
) -> None:
    try:
        _validate_wire_audit(
            path, job_ids, target, time_evidence, native_records, snapshot_pairs
        )
    except (KeyError, TypeError, IndexError, OverflowError, struct.error, UnicodeError) as error:
        raise PicoWireError("Malformed Pico USB evidence") from error
