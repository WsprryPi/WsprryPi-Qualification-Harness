"""Identify a scheduled occurrence from management observations without acquiring it."""

from __future__ import annotations

from typing import Any

from wsprrypi_qualification.pico_wire import PicoWireError, validate_contract, wire_uint64


class NativeExecutionError(PicoWireError):
    """The Pico reported an unsuccessful terminal outcome."""


def next_occurrence(
    operations: dict[str, Any], target: dict[str, Any], specification: dict[str, Any]
) -> int:
    if operations.get("target") != target or operations.get("schema") != "operations":
        raise PicoWireError("Schedule observation belongs to another device or boot")
    station = operations["standalone"]
    messages = operations["message_schedule"]
    mode = specification["mode"]
    if (
        station["boot_id"] != target["boot_id"]
        or station["suspended"]
        or station["reboot_required"]
    ):
        raise PicoWireError("Native scheduler is unavailable")
    if mode == "wspr":
        if (
            not station["enabled"]
            or not station["schedules"]
            or wire_uint64(station["schedule_dial_frequency_nhz"]) + 1500 * 10**9
            != wire_uint64(specification["frequency_nhz"])
            or station["wspr_pair_pending"]
            or (messages["saved"] and messages["saved"]["enabled"])
            or station["station"]
            != {k: specification[k] for k in ("callsign", "locator", "power_dbm")}
        ):
            raise PicoWireError("No matching saved WSPR schedule")
        return wire_uint64(operations["next_wspr_start_utc_ns"])
    if mode not in {"qrss", "dfcw", "fskcw"}:
        raise PicoWireError("Unsupported scheduled observation")
    saved = messages["saved"]
    if (
        not saved
        or not saved["enabled"]
        or messages["pause_pending"]
        or messages["state"] not in {"waiting", "armed"}
        or saved["message"] != {k: v for k, v in specification.items() if k != "job_id"}
    ):
        raise PicoWireError("No matching saved keyed-message schedule")
    return wire_uint64(messages["next_start_utc_ns"])


def occurrence_id(mode: str, start_ns: int) -> str:
    return ("e" if mode == "wspr" else "d") * 16 + f"{start_ns:016x}"


def accepted_occurrence(
    operations: dict[str, Any], target: dict[str, Any], job: dict[str, Any], start_ns: int
) -> str:
    mode = job["mode"]
    identifier = occurrence_id(mode, start_ns)
    status = operations["job"]
    accepted = operations["accepted"]
    if (
        operations["target"] != target
        or status["boot_id"] != target["boot_id"]
        or status["owner_id"] != "e" * 32
        or status["job_id"] != identifier
        or any(
            operations["standalone"][key] != status[key]
            for key in ("owner_id", "job_id", "output_active")
        )
        or status["state"] not in {"armed", "running"}
        or accepted is None
        or accepted["start_utc_ns"] != str(start_ns)
        or accepted["mode"] != mode
        or accepted["event_count"] != len(job["events"])
        or accepted["duration_ns"] != job["total_duration_ns"]
        or accepted["frequencies_truncated"]
        or set(accepted["frequencies_nhz"])
        != {event["frequency_nhz"] for event in job["events"] if event["rf_on"]}
    ):
        raise PicoWireError("Native occurrence differs from the expected frame")
    if mode == "wspr":
        if (operations["standalone"]["wspr_frame"], operations["standalone"]["wspr_frames"]) != (
            1,
            1,
        ):
            raise PicoWireError("WSPR observation requires the matching single frame")
    else:
        saved = operations["message_schedule"]["saved"]
        if not saved or not saved["enabled"]:
            raise PicoWireError("Accepted message schedule is unavailable")
        message = saved["message"]
        if accepted["message"] != dict(
            text=message["message"],
            frequency_nhz=message["frequency_nhz"],
            space_frequency_nhz=message["space_frequency_nhz"],
            dot_ns=message["timing"]["dot_ns"],
            dash_ns=message["timing"]["dot_ns" if mode == "dfcw" else "dash_ns"],
            repeat_gap_ns=message["repeat_gap_ns"],
            repeat_count=message["repeat_count"],
        ):
            raise PicoWireError("Accepted keyed message differs from its saved schedule")
    return identifier


def completed_occurrence(status: dict[str, Any], target: dict[str, Any], identifier: str) -> bool:
    if status["boot_id"] != target["boot_id"]:
        raise PicoWireError("Native completion belongs to a different boot")
    records = [entry for entry in status["terminal_records"] if entry["job_id"] == identifier]
    if not records:
        return False
    if len(records) != 1 or records[0]["state"] != "complete" or records[0]["output_active"]:
        raise NativeExecutionError("Native occurrence ended without a confirmed completion")
    return True


def verify_native_record(
    record: dict[str, Any],
    target: dict[str, Any],
    job: dict[str, Any],
    specification: dict[str, Any],
) -> set[str]:
    """Recheck planned, accepted, and completed evidence independently of the adapter."""
    released = record["released_status"]
    if (
        released["boot_id"] != target["boot_id"]
        or released["output_active"]
        or released["owner_id"] is not None
        or released["state"] not in {"empty", "complete"}
    ):
        raise PicoWireError("Native output release is unverified")
    if job["mode"] != "tone":
        if (
            set(record)
            != {
                "kind",
                "planned",
                "accepted",
                "terminal",
                "job_id",
                "start_utc_ns",
                "released_status",
            }
            or record["kind"] != "native_schedule"
        ):
            raise PicoWireError("Invalid native schedule evidence")
        start = next_occurrence(record["planned"], target, specification)
        identifier = accepted_occurrence(record["accepted"], target, job, start)
        if (
            type(record["start_utc_ns"]) is not int
            or start != record["start_utc_ns"]
            or identifier != record["job_id"]
            or not completed_occurrence(record["terminal"], target, identifier)
        ):
            raise PicoWireError("Scheduled completion or identity differs")
        return {identifier}
    if (
        set(record) != {"kind", "receipts", "start_utc_ns", "released_status"}
        or record["kind"] != "finite_test_tone"
    ):
        raise PicoWireError("Invalid finite Test Tone evidence")
    pulses = [e for e in job["events"] if e["rf_on"]]
    if len(record["receipts"]) != len(pulses):
        raise PicoWireError("Finite Test Tone pulse count differs")
    ids: set[str] = set()
    for receipt, pulse in zip(record["receipts"], pulses, strict=True):
        if set(receipt) != {"review", "started", "terminal"}:
            raise PicoWireError("Unexpected finite Test Tone receipt fields")
        review, started, terminal = (receipt[k] for k in ("review", "started", "terminal"))
        for value, definition in (
            (review, "test-tone-review-read"),
            (started, "test-tone-status"),
            (terminal, "test-tone-status"),
        ):
            validate_contract(value, "control", definition)
            if value["target"] != target:
                raise PicoWireError("Finite Test Tone target differs")
        a, b = started["job"], terminal["job"]
        if (
            review["admission"] != "ready"
            or a is None
            or b is None
            or started["receipt"] != "known"
            or terminal["receipt"] != "known"
            or review["requires_restart"]
            or a["admission_revision"] != review["assessment_revision"]
            or a["boot_drive_ma"] != review["boot_drive_ma"]
            or any(
                a[key] != b[key]
                for key in (
                    "engine",
                    "carrier_hz",
                    "duration_ms",
                    "boot_drive_ma",
                    "admission_revision",
                )
            )
            or b["phase"] != "terminal"
            or a["job_id"] in ids
            or b["job_id"] != a["job_id"]
            or b["request_id"] != a["request_id"]
            or b["engine"] != review["engine"]
            or b["carrier_hz"] * 10**9 != int(pulse["frequency_nhz"])
            or b["duration_ms"] * 10**6 != int(pulse["duration_ns"])
            or a["scheduled_utc_ns"] != b["scheduled_utc_ns"]
            or b["outcome"] != "completed"
            or not b["output_inactive_confirmed"]
            or b["recovery_required"]
            or terminal["current"]["output_active"]
        ):
            raise PicoWireError("Finite Test Tone evidence contradicts the observation")
        if not ids and int(b["scheduled_utc_ns"]) != record["start_utc_ns"]:
            raise PicoWireError("First Test Tone start differs")
        ids.add(a["job_id"])
    return ids
