"""Native scheduler UTC observations and source evidence for a bound occurrence."""

from __future__ import annotations

from typing import Any

from wsprrypi_qualification.pico_wire import (
    PicoWireError,
    validate_contract,
    validate_diagnostic,
    wire_uint64,
)

CLOCK_POLICY = {"version": 1, "authority": "native-execution-clock", "acquisition": "diagnostic"}


def uses_holdover(plan: dict[str, Any]) -> bool:
    return plan.get("gps_clock_admission") == CLOCK_POLICY


def validate_native_clock(
    accepted: dict[str, Any], before: dict[str, Any], after: dict[str, Any]
) -> None:
    """Check the accepted native job clock and its bracketing source observations."""
    capabilities = before["capabilities"]["execution"]
    validate_contract(capabilities, "control", "native-execution")
    if capabilities != after["capabilities"]["execution"]:
        raise PicoWireError("Native clock policy changed during observed execution")
    clock = accepted["standalone"]
    target = before["target"]
    if (
        after["target"] != target
        or accepted["target"] != target
        or clock["boot_id"] != target["boot_id"]
        or accepted["job"]["state"] not in {"armed", "running"}
        or accepted["job"]["job_id"] != after["status"]["job"]["job_id"]
    ):
        raise PicoWireError("Native clock observation is not bound to the accepted job")
    age = wire_uint64(clock["sync_age_ns"])
    if (
        clock["clock_state"] not in {"synchronized", "holdover"}
        or not wire_uint64(clock["utc_now_ns"])
        or age > wire_uint64(clock["monotonic_now_ns"])
        or (
            clock["clock_state"] == "holdover"
            and (
                not int(capabilities["maximum_holdover_age_ns"])
                or age > int(capabilities["maximum_holdover_age_ns"])
            )
        )
    ):
        raise PicoWireError("Native clock has no usable synchronized/holdover authority")
    if wire_uint64(clock["uncertainty_ns"]) > int(capabilities["maximum_arm_uncertainty_ns"]):
        raise PicoWireError("Native clock uncertainty exceeds its admission limit")
    for snapshot in (before, after):
        source = snapshot["ntp-observations"]
        validate_diagnostic(source)
        if (
            source["target"] != target
            or source["active_source"] != "gps"
            or source["source_disagreement"]
        ):
            raise PicoWireError("Native clock observation lacks a consistent GPS source")
    if int(after["ntp-observations"]["clock_generation"]) < int(
        before["ntp-observations"]["clock_generation"]
    ):
        raise PicoWireError("Clock model generation moved backward")
