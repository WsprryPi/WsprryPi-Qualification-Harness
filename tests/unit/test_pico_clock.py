"""Usable GPS holdover, retained correction, and audited clock admission."""

import copy

import pytest

from tests.unit.test_pico_campaign import (
    configuration,
    frozen_input_case,
    make_plan,
    make_snapshot,
)
from wsprrypi_qualification.pico_campaign import (
    check_admission,
    check_prepared_correction,
    validate_pico_plan,
)
from wsprrypi_qualification.pico_clock import CLOCK_POLICY, validate_native_clock
from wsprrypi_qualification.pico_live import _snapshot
from wsprrypi_qualification.pico_wire import PicoWireError


def plan(engine="pio-dma-gp2", automatic=False):
    value = make_plan(configuration(engine, True, automatic))
    value["gps_clock_admission"] = dict(CLOCK_POLICY)
    return value


@pytest.mark.parametrize("defect", ["version", "route", "unknown-field"])
def test_clock_policy_is_closed_and_bound_to_gps(defect):
    value = plan()
    if defect == "version":
        value["gps_clock_admission"]["version"] = 2
    elif defect == "route":
        value["configuration"]["pico"]["utc_source"] = "controller"
    else:
        value["gps_clock_admission"]["retry_seconds"] = 3
    with pytest.raises(ValueError):
        validate_pico_plan(value)


@pytest.mark.parametrize("engine", ["pio-dma-gp2", "si5351"])
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("age", [2_999_999_999, 3_000_000_000, 3_459_048_982, 5_000_000_000])
def test_acquisition_gap_does_not_revoke_usable_clock(engine, automatic, age):
    value = make_snapshot(engine, True, automatic)
    value["capabilities"]["execution"]["maximum_holdover_age_ns"] = "3600000000000"
    value["gps"]["runtime"].update(
        age_ns=str(age),
        error="pairing_acquisition",
        time_valid=False,
        serial_present=False,
        pps_present=False,
    )
    value["status"]["standalone"].update(clock_state="holdover", sync_age_ns=str(age))
    check_admission(plan(engine, automatic), value)
    with pytest.raises(PicoWireError):
        check_admission(make_plan(configuration(engine, True, automatic)), value)


@pytest.mark.parametrize("engine", ["pio-dma-gp2", "si5351"])
def test_advancing_learning_does_not_require_a_snapshot_retry(engine):
    value = make_snapshot(engine, True, True)
    value["rf-calibration"]["selection"].update(next_generation="8", next_ppb=999)
    calls = []

    class Client:
        def __init__(self):
            self.hello = {"target": value["target"]}
            self.etags = {"config": value["revision"]}

        def get(self, resource, definition):
            calls.append(resource)
            return copy.deepcopy(value[resource])

    observed = _snapshot(Client(), holdover=True)
    assert calls.count("gps") == calls.count("rf-calibration") == 1
    check_admission(plan(engine, True), observed)


@pytest.mark.parametrize("engine", ["pio-dma-gp2", "si5351"])
def test_prepared_job_uses_frozen_input_during_reacquisition(engine):
    selected, value, bracket, _ = frozen_input_case(engine)
    selected["gps_clock_admission"] = dict(CLOCK_POLICY)
    value["status"]["job"].update(owner_id="c" * 32, job_id="a" * 32, state="loaded")
    value["gps"]["runtime"].update(time_valid=False, error="pairing_acquisition")
    # Subsequent learning need not remain available to validate an accepted job.
    value["rf-calibration"]["selection"].update(reason="gps_calibration_required")
    check_admission(selected, value, owned=True)
    check_prepared_correction(
        selected,
        value,
        [value["gps"]],
        job_id="a" * 32,
        load_bracket=bracket,
        owner_id="c" * 32,
    )
    value["rf-calibration"]["selection"]["prepared_input"]["job_id"] = "f" * 32
    with pytest.raises(PicoWireError):
        check_prepared_correction(
            selected,
            value,
            [value["gps"]],
            job_id="a" * 32,
            load_bracket=bracket,
            owner_id="c" * 32,
        )


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "age",
        "disabled",
        "uncertainty",
        "unsynchronized",
        "future",
        "source",
        "boot",
        "job",
        "generation",
        "policy",
    ],
)
def test_native_clock_admission_evidence(defect):
    before = make_snapshot(gps=True)
    caps = before["capabilities"]["execution"]
    caps["maximum_holdover_age_ns"] = "3600000000000"
    after = copy.deepcopy(before)
    after["status"]["job"]["job_id"] = "d" * 32
    clock = dict(
        boot_id=before["target"]["boot_id"],
        clock_state="holdover",
        utc_now_ns="1786449600000000000",
        monotonic_now_ns="7200000000000",
        sync_age_ns=caps["maximum_holdover_age_ns"],
        uncertainty_ns=caps["maximum_arm_uncertainty_ns"],
    )
    accepted = dict(
        target=before["target"], standalone=clock, job=dict(state="armed", job_id="d" * 32)
    )
    if defect == "age":
        clock["sync_age_ns"] = str(int(clock["sync_age_ns"]) + 1)
    elif defect == "disabled":
        caps["maximum_holdover_age_ns"] = after["capabilities"]["execution"][
            "maximum_holdover_age_ns"
        ] = "0"
    elif defect == "uncertainty":
        clock["uncertainty_ns"] = str(int(clock["uncertainty_ns"]) + 1)
    elif defect == "unsynchronized":
        clock["clock_state"] = defect
    elif defect == "future":
        clock["monotonic_now_ns"] = "0"
    elif defect == "source":
        after["ntp-observations"]["source_disagreement"] = True
    elif defect == "boot":
        clock["boot_id"] = "c" * 32
    elif defect == "job":
        accepted["job"]["job_id"] = "e" * 32
    elif defect == "generation":
        before["ntp-observations"]["clock_generation"] = str(
            int(after["ntp-observations"]["clock_generation"]) + 1
        )
    elif defect == "policy":
        after["capabilities"]["execution"]["maximum_holdover_age_ns"] = "0"
    if defect:
        with pytest.raises(PicoWireError):
            validate_native_clock(accepted, before, after)
    else:
        validate_native_clock(accepted, before, after)


def test_clock_domain_fault_still_refuses():
    s = make_snapshot(gps=True)
    s["gps"]["runtime"]["error"] = "pps_capture_clock_changed"
    with pytest.raises(PicoWireError):
        check_admission(plan(), s)
