"""Strict production WTPF and UMP1 clients, independent of serial/OS adapters.

The packaged contracts are byte-for-byte copies of the selected Pico source.
No request is replayed after an uncertain response. A management ACK completes
delivery, independently of transmitter ownership acquired through WTP.
"""

from __future__ import annotations

import json
import math
import struct
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from functools import lru_cache
from importlib.resources import files
from typing import Any, Protocol, cast

from jsonschema import Draft202012Validator, ValidationError, validators
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


class PicoWireError(ValueError):
    """A peer cannot establish the current closed wire contract."""


class ByteStream(Protocol):
    """Deadline-bound byte IO; implementations must never renew the deadline."""

    def read(self, maximum: int, deadline: float) -> bytes: ...
    def write(self, data: bytes, deadline: float) -> None: ...
    def close(self) -> None: ...


def loads(data: bytes | str) -> dict[str, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise PicoWireError("Duplicate JSON member")
            result[key] = value
        return result

    def nonfinite(value: str) -> None:
        raise PicoWireError("Nonfinite JSON number: " + value)

    try:
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=nonfinite)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as error:
        raise PicoWireError("Invalid Pico JSON encoding or nesting") from error
    if not isinstance(value, dict):
        raise PicoWireError("Expected JSON object")

    def finite(node: Any) -> bool:
        if isinstance(node, float):
            return math.isfinite(node)
        if isinstance(node, dict):
            return all(finite(child) for child in node.values())
        if isinstance(node, list):
            return all(finite(child) for child in node)
        return True

    if not finite(value):
        raise PicoWireError("Nonfinite JSON number")
    return value


def encode(value: dict[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _maximum(_validator: Any, maximum: str, value: Any, _schema: Any) -> Iterator[ValidationError]:
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and int(value) > int(maximum)
    ):
        yield ValidationError("Decimal exceeds its wire bound")


def _utf8(_validator: Any, maximum: int, value: Any, _schema: Any) -> Iterator[ValidationError]:
    if isinstance(value, str) and len(value.encode("utf-8")) > maximum:
        yield ValidationError("String exceeds its UTF-8 wire bound")


@lru_cache(maxsize=32)
def _validator(contract: str, definition: str | None) -> Any:
    schema = loads(
        files("wsprrypi_qualification.schemas")
        .joinpath(f"pico-{contract}.schema.json")
        .read_bytes()
    )
    if definition is not None:
        schema = {"$defs": schema["$defs"], "$ref": "#/$defs/" + definition}
    checker = Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", lambda _checker, value: type(value) is int
    )
    cls = cast(Any, validators.extend)(
        Draft202012Validator,
        {"x-maximum": _maximum, "x-maxUtf8Bytes": _utf8},
        type_checker=checker,
    )
    registry = Registry()
    dependencies = ["control", "observation", "network-diagnostics", "rf-calibration"]
    if contract in {"wtp", "clock-admission"}:
        dependencies.append("wtp")
    for name in dependencies:
        filename = f"pico-{name}.schema.json"
        resource_schema = loads(
            files("wsprrypi_qualification.schemas").joinpath(filename).read_bytes()
        )
        # Keep the selected strict validator when following an external ref.
        # A referenced $schema otherwise selects the stock validator and loses
        # exact integer checks and the uint64 decimal-bound extension.
        resource = Resource.from_contents(
            {key: value for key, value in resource_schema.items() if key != "$schema"},
            default_specification=DRAFT202012,
        )
        registry = registry.with_resource(filename, resource)
        if "$id" in resource_schema:
            registry = registry.with_resource(resource_schema["$id"], resource)
    return cls(schema, registry=registry)


def validate_contract(value: dict[str, Any], contract: str, definition: str | None = None) -> None:
    errors = list(_validator(contract, definition).iter_errors(value))
    if errors:
        # Resource documents can contain credentials/location. Do not include
        # jsonschema's instance rendering in public exceptions.
        raise PicoWireError(f"Invalid Pico {contract} {definition or 'message'} shape")


def validate_diagnostic(
    value: dict[str, Any], *, purpose: str = "qualification", stage: str = "read"
) -> None:
    if purpose == "qualification":
        validate_contract(value, "observation")
    else:
        from wsprrypi_qualification.pico_context import validate_diagnostic_context

        validate_diagnostic_context(value, purpose, stage)


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


def wtp_frame(value: dict[str, Any]) -> bytes:
    payload = encode(value)
    if not 0 < len(payload) <= 65536:
        raise PicoWireError("WTP payload exceeds wire limit")
    return b"WTPF\x01\x01\x00\x00" + struct.pack(">II", len(payload), crc32c(payload)) + payload


def read_exact(stream: ByteStream, count: int, deadline: float) -> bytes:
    result = bytearray()
    while len(result) < count:
        if time.monotonic() >= deadline:
            raise TimeoutError("Pico response deadline")
        part = stream.read(count - len(result), deadline)
        if not part:
            raise ConnectionError("Pico transport disconnected")
        if len(part) > count - len(result):
            raise PicoWireError("Transport exceeded requested read")
        result.extend(part)
    return bytes(result)


WTP_REQUEST_TIMEOUT_S = 8
MANAGEMENT_REQUEST_TIMEOUT_S = 10


class WtpClient:
    """One explicit WTP connection; responses and events share a bounded stream."""

    def __init__(self, stream: ByteStream) -> None:
        self.stream = stream
        self.session = uuid.uuid4().hex
        self.pending: deque[dict[str, Any]] = deque()
        self.sequence = 0
        self._received = bytearray()
        self.owner_id: str | None = None

    def _fill(self, count: int, deadline: float) -> None:
        # A polling deadline can split either header or payload. Keep consumed
        # bytes for the next poll; the caller's absolute deadline never changes.
        while len(self._received) < count:
            if time.monotonic() >= deadline:
                raise TimeoutError("Pico response deadline")
            remaining = count - len(self._received)
            part = self.stream.read(remaining, deadline)
            if not part:
                raise ConnectionError("Pico transport disconnected")
            if len(part) > remaining:
                raise PicoWireError("Transport exceeded requested read")
            self._received.extend(part)

    def _receive(self, deadline: float) -> dict[str, Any]:
        self._fill(16, deadline)
        header = self._received[:16]
        if header[:8] != b"WTPF\x01\x01\x00\x00":
            raise PicoWireError("Unsupported WTP framing")
        size, checksum = struct.unpack(">II", header[8:])
        if not 0 < size <= 65536:
            raise PicoWireError("Invalid WTP length")
        self._fill(16 + size, deadline)
        data = bytes(self._received[16 : 16 + size])
        if crc32c(data) != checksum:
            raise PicoWireError("WTP CRC mismatch")
        value = loads(data)
        validate_contract(value, "wtp")
        if value["session_id"] != self.session or value["type"] not in {"response", "event"}:
            raise PicoWireError("WTP session/type mismatch")
        del self._received[: 16 + size]
        return value

    def request(
        self, operation: str, body: dict[str, Any], timeout: float = WTP_REQUEST_TIMEOUT_S
    ) -> dict[str, Any]:
        self.sequence += 1
        request_id = f"{self.sequence:032x}"
        request = dict(
            type="request",
            protocol="WTP/1",
            session_id=self.session,
            request_id=request_id,
            op=operation,
            body=body,
        )
        validate_contract(request, "wtp", "request")
        deadline = time.monotonic() + timeout
        self.stream.write(wtp_frame(request), deadline)
        while True:
            message = self._receive(deadline)
            if message["type"] == "event":
                if len(self.pending) >= 256:
                    raise PicoWireError("Unbounded WTP event backlog")
                self.pending.append(message)
                continue
            if message["request_id"] != request_id or message["op"] != operation:
                raise PicoWireError("WTP request/operation mismatch; outcome uncertain")
            if not message["ok"]:
                raise PicoWireError("Pico WTP refusal: " + message["error"]["code"])
            if operation == "CLAIM":
                self.owner_id = body["owner_id"]
            elif operation == "RELEASE":
                self.owner_id = None
            return dict(message["body"])

    def next_message(self, timeout: float) -> dict[str, Any]:
        if self.pending:
            return self.pending.popleft()
        message = self._receive(time.monotonic() + timeout)
        if message["type"] != "event":
            raise PicoWireError("Unsolicited WTP response")
        return message


class ManagementClient:
    """Control/1 reads and supported UTC observations, with mandatory ACKs."""

    def __init__(
        self, stream: ByteStream, device_id: str, *, purpose: str = "qualification"
    ) -> None:
        if not _identifier(device_id):
            raise PicoWireError("Explicit Pico device identity must be 32 lowercase hex characters")
        self.stream, self.device_id = stream, device_id
        self.validation_purpose = purpose
        self.sequence = 0
        self.hello: dict[str, Any] | None = None
        self.etags: dict[str, str] = {}
        self.resource_request_ids: dict[str, int] = {}

    def _exchange(self, fields: dict[str, Any], deadline: float) -> dict[str, Any]:
        request = dict(schema="usb-management/1", id=self.sequence, **fields)
        if self.hello is not None:
            request.update(session=self.hello["session"], target=self.hello["target"])
        payload = encode(request)
        if not 0 < len(payload) <= 32768:
            raise PicoWireError("UMP1 request length")
        self.stream.write(b"UMP1" + struct.pack(">I", len(payload)) + payload, deadline)
        header = read_exact(self.stream, 8, deadline)
        size = int.from_bytes(header[4:], "big")
        if header[:4] != b"UMP1" or not 0 < size <= 65536:
            raise PicoWireError("UMP1 response framing/length")
        value = loads(read_exact(self.stream, size, deadline))
        if (
            set(value)
            != {"schema", "id", "status", "session", "target", "body", "etag", "delivery_required"}
            or value["schema"] != "usb-management/1"
            or type(value["id"]) is not int
            or value["id"] != self.sequence
            or type(value["status"]) is not int
            or not 100 <= value["status"] <= 599
            or type(value["delivery_required"]) is not bool
            or not isinstance(value["body"], str)
            or not isinstance(value["etag"], str)
            or not isinstance(value["session"], str)
            or not _identifier(value["session"])
            or not isinstance(value["target"], dict)
            or set(value["target"]) != {"scope", "device_id", "boot_id"}
            or value["target"]["scope"] != "member"
            or value["target"]["device_id"] != self.device_id
            or not _identifier(value["target"]["boot_id"])
        ):
            raise PicoWireError("UMP1 closed response/identity mismatch")
        if self.hello is not None and (
            value["session"] != self.hello["session"] or value["target"] != self.hello["target"]
        ):
            raise PicoWireError("UMP1 boot/session changed")
        return value

    def connect(self) -> dict[str, Any]:
        if self.hello is not None:
            raise PicoWireError("Management session already negotiated")
        self.sequence += 1
        value = self._exchange({"operation": "hello"}, time.monotonic() + 10)
        body = loads(value["body"])
        if (
            value["status"] != 200
            or value["delivery_required"] is not False
            or set(body)
            != {"schema", "product", "firmware", "max_request_bytes", "max_response_bytes"}
            or body["schema"] != "usb-management-discovery/1"
            or body["product"] != "WsprryPico"
            or not isinstance(body["firmware"], str)
            or not body["firmware"]
            or len(body["firmware"].encode("utf-8")) > 64
            or type(body["max_request_bytes"]) is not int
            or body["max_request_bytes"] != 32768
            or type(body["max_response_bytes"]) is not int
            or body["max_response_bytes"] != 65536
        ):
            raise PicoWireError("Unsupported USB management discovery")
        self.hello = value
        return body

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        if_match: str = "",
        expected_status: int = 200,
        body: dict[str, Any] | None = None,
        deadline: float | None = None,
        observed: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if self.hello is None or self.sequence >= 2147483647:
            raise PicoWireError("Management session unavailable")
        self.sequence += 1
        deadline = time.monotonic() + MANAGEMENT_REQUEST_TIMEOUT_S if deadline is None else deadline
        response = self._exchange(
            dict(
                operation="request",
                method=method,
                path=path,
                body="" if body is None else encode(body).decode(),
                if_match=if_match,
            ),
            deadline,
        )
        if response["delivery_required"] is not True:
            raise PicoWireError("Resource response omitted delivery requirement")
        try:
            if observed is not None:
                observed()
        finally:
            ack = self._exchange({"operation": "ack"}, deadline)
            if (
                ack["status"] != 200
                or ack["delivery_required"] is not False
                or loads(ack["body"]) != {"acknowledged": True}
            ):
                raise PicoWireError("UMP1 resource ACK unconfirmed")
        if response["status"] != expected_status:
            raise PicoWireError("Required Pico operation refused: " + path)
        self.etags[path.rsplit("/", 1)[-1]] = response["etag"]
        return loads(response["body"])

    def get(
        self, resource: str, definition: str, *, deadline: float | None = None
    ) -> dict[str, Any]:
        value = self._request("/api/control/v1/" + resource, deadline=deadline)
        self.resource_request_ids[resource] = self.sequence
        if definition == "diagnostic":
            if value.get("schema") != resource:
                raise PicoWireError("Diagnostic response does not match the requested resource")
            validate_diagnostic(value, purpose=self.validation_purpose)
        else:
            validate_contract(value, "control", definition)
            if value.get("contract") != "Wsprry-Control/1":
                raise PicoWireError("Control resource omitted its current contract")
        return value

    def operations(self) -> dict[str, Any]:
        value = self._request("/api/control/v1/operations")
        fields = {
            "contract",
            "schema",
            "target",
            "job",
            "accepted",
            "standalone",
            "message_schedule",
            "next_wspr_start_utc_ns",
            "correction",
            "reset_allowed",
            "network",
            "transport",
        }
        if (
            self.hello is None
            or set(value) != fields
            or value["schema"] != "operations"
            or value["target"] != self.hello["target"]
            or type(value["reset_allowed"]) is not bool
        ):
            raise PicoWireError("Invalid native operations document or target")
        validate_contract(
            {key: value[key] for key in ("contract", "job", "standalone", "network", "transport")},
            "control",
            "status",
        )
        if any(
            value[key]["boot_id"] != value["target"]["boot_id"] for key in ("job", "standalone")
        ):
            raise PicoWireError("Native operations status boot differs")
        validate_diagnostic(
            dict(
                value["message_schedule"],
                contract=value["contract"],
                schema="message-schedule",
                target=value["target"],
                writable=False,
            )
        )
        accepted = value["accepted"]
        if accepted is not None:
            if (
                not isinstance(accepted, dict)
                or set(accepted)
                != {
                    "mode",
                    "duration_ns",
                    "start_utc_ns",
                    "event_count",
                    "frequencies_nhz",
                    "frequencies_truncated",
                    "message",
                }
                or accepted["mode"] not in ("tone", "wspr", "qrss", "dfcw", "fskcw")
                or type(accepted["event_count"]) is not int
                or accepted["event_count"] < 1
                or type(accepted["frequencies_truncated"]) is not bool
                or not isinstance(accepted["frequencies_nhz"], list)
            ):
                raise PicoWireError("Invalid accepted native frame")
            for frequency in accepted["frequencies_nhz"]:
                wire_uint64(frequency)
            wire_uint64(accepted["duration_ns"])
            if accepted["start_utc_ns"] is not None:
                wire_uint64(accepted["start_utc_ns"])
            message = accepted["message"]
            if accepted["mode"] in ("qrss", "fskcw", "dfcw"):
                if (
                    not isinstance(message, dict)
                    or set(message)
                    != {
                        "text",
                        "frequency_nhz",
                        "space_frequency_nhz",
                        "dot_ns",
                        "dash_ns",
                        "repeat_gap_ns",
                        "repeat_count",
                    }
                    or not isinstance(message["text"], str)
                    or type(message["repeat_count"]) is not int
                    or message["repeat_count"] < 1
                ):
                    raise PicoWireError("Invalid accepted keyed message")
                for key in (
                    "frequency_nhz",
                    "space_frequency_nhz",
                    "dot_ns",
                    "dash_ns",
                    "repeat_gap_ns",
                ):
                    wire_uint64(message[key])
            elif message is not None:
                raise PicoWireError("Unexpected keyed message in accepted native frame")
        selection = _validator("rf-calibration", None)
        if not selection.evolve(schema=selection.schema["properties"]["selection"]).is_valid(
            value["correction"]
        ):
            raise PicoWireError("Invalid native operations correction")
        if value["next_wspr_start_utc_ns"] is not None:
            wire_uint64(value["next_wspr_start_utc_ns"])
        self.resource_request_ids["operations"] = self.sequence
        return value

    def tone_request(
        self, operation: str, fields: dict[str, Any], *, revision: str = ""
    ) -> dict[str, Any]:
        if self.hello is None or operation not in {"review", "start", "stop"}:
            raise PicoWireError("Finite Test Tone requires a bound management session")
        if bool(revision) != (operation in {"start", "stop"}):
            raise PicoWireError("Finite Test Tone revision mismatch")
        target = self.hello["target"]
        body = dict(
            fields, contract="Wsprry-Control/1", schema="test-tone-" + operation, target=target
        )
        validate_contract(body, "control", "test-tone-" + operation + "-request")
        value = self._request(
            "/api/control/v1/test-tone/" + operation,
            method="POST",
            body=body,
            if_match=revision,
            expected_status=202 if operation == "start" else 200,
        )
        definition = "test-tone-review-read" if operation == "review" else "test-tone-status"
        validate_contract(value, "control", definition)
        if target != value["target"]:
            raise PicoWireError("Finite Test Tone reply belongs to another device or boot")
        if operation == "review":
            if value["assessment_revision"] != self.etags[operation]:
                raise PicoWireError("Finite Test Tone assessment revision differs")
        else:
            job = value["job"]
            key = "request_id" if operation == "start" else "job_id"
            if (
                value["receipt"] != "known"
                or job is None
                or job[key] != fields[key]
                or job["control_revision"] != self.etags[operation]
            ):
                raise PicoWireError("Finite Test Tone receipt differs from the requested operation")
        return value

    def tone_status(self, request_id: str) -> dict[str, Any]:
        if self.hello is None or not _identifier(request_id):
            raise PicoWireError("Invalid finite Test Tone status selector")
        target = self.hello["target"]
        selector = (
            f"test-tone/status?device_id={target['device_id']}"
            f"&boot_id={target['boot_id']}&request_id={request_id}"
        )
        value = self.get(selector, "test-tone-status")
        job = value["job"]
        if (
            value["target"] != target
            or value["receipt"] != "known"
            or job is None
            or job["request_id"] != request_id
        ):
            raise PicoWireError("Finite Test Tone status has no matching receipt")
        return value

    def time_sample(self, deadline: float, observed: Callable[[], None]) -> dict[str, Any]:
        value = self._request("/api/usb/v1/time/sample", deadline=deadline, observed=observed)
        if (
            set(value) != {"sample", "monotonic_ns"}
            or not isinstance(value["sample"], str)
            or not 0 < len(value["sample"].encode()) <= 64
        ):
            raise PicoWireError("Invalid USB time sample")
        wire_uint64(value["monotonic_ns"])
        return value

    def time_submit(self, value: dict[str, Any], deadline: float) -> dict[str, Any]:
        validate_time_submission(value)
        response = self._request(
            "/api/usb/v1/time/submit", method="POST", body=value, deadline=deadline
        )
        validate_time_response(response)
        return response


def wire_uint64(value: Any) -> int:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdecimal()
        or len(value) > 20
        or str(int(value)) != value
        or int(value) >= 2**64
    ):
        raise PicoWireError("Invalid USB time decimal")
    return int(value)


def validate_time_submission(value: dict[str, Any]) -> None:
    if (
        set(value) != {"sample", "utc_ns", "uncertainty_ns", "leap"}
        or not isinstance(value["sample"], str)
        or not 0 < len(value["sample"].encode()) <= 64
        or value["leap"] != "normal"
    ):
        raise PicoWireError("Invalid USB time submission")
    if wire_uint64(value["utc_ns"]) == 0:
        raise PicoWireError("Missing USB UTC")
    wire_uint64(value["uncertainty_ns"])


def validate_time_response(value: dict[str, Any]) -> None:
    if (
        set(value) != {"accepted", "selected", "source", "uncertainty_ns", "age_ns"}
        or type(value["accepted"]) is not bool
        or type(value["selected"]) is not bool
        or value["accepted"] != value["selected"]
        or value["source"] not in ({"controller"} if value["accepted"] else {"sntp", "gps"})
    ):
        raise PicoWireError("Invalid USB time acceptance/source")
    wire_uint64(value["uncertainty_ns"])
    wire_uint64(value["age_ns"])


def _identifier(value: Any) -> bool:
    return (
        isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)
    )
