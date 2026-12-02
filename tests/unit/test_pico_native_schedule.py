import copy
import os
from pathlib import Path

import pytest

from tests.support.pico_governance import binary_path
from tests.support.pico_native_management import NativeManagementStream
from tests.unit.test_pico_campaign import configuration
from wsprrypi_qualification.pico_campaign import compose_pico_campaign
from wsprrypi_qualification.pico_schedule import (
    accepted_occurrence,
    completed_occurrence,
    next_occurrence,
)
from wsprrypi_qualification.pico_wire import ManagementClient, PicoWireError


@pytest.mark.parametrize("mode", ["wspr", "qrss", "fskcw", "dfcw"])
def test_read_only_native_occurrence(mode):
    compiler = os.environ.get("WSPQ_PICO_COMPILER")
    if not compiler:
        pytest.skip("Selected native Pico build required")
    native = binary_path(Path(compiler).parent, "wspq-pico-governance")
    config = configuration()
    config["protocol"].update(message="ET", dot_seconds=0.7)
    row = compose_pico_campaign(config, Path(compiler), modes=(mode,))["modes"][0]
    stream = NativeManagementStream(native, mode)
    try:
        client = ManagementClient(stream, config["pico"]["device_id"])
        client.connect()
        target = client.hello["target"]
        stream.command(action="clock", now_ns="0")
        planned = client.operations()
        start = next_occurrence(planned, target, row["specification"])
        epoch = int(planned["standalone"]["utc_now_ns"])
        elapsed = start - epoch
        assert elapsed > 0
        for tick in (max(0, elapsed - 6_000_000_000), elapsed):
            stream.command(action="clock", now_ns=str(tick))
        accepted = client.operations()
        job = row["jobs"][0]
        identifier = accepted_occurrence(accepted, target, job, start)
        for key, bad in (("start_utc_ns", "1"), ("mode", "tone"), ("frequencies_truncated", True)):
            forged = copy.deepcopy(accepted)
            forged["accepted"][key] = bad
            with pytest.raises(PicoWireError):
                accepted_occurrence(forged, target, job, start)
        stream.command(action="clock", now_ns=str(elapsed + int(job["total_duration_ns"])))
        terminal = client.get("status", "status")["job"]
        assert completed_occurrence(terminal, target, identifier)
        assert not completed_occurrence(terminal, target, "f" * 32)
        emitted = [
            run
            for run in stream.command(action="inspect")["executions"]
            if int(run["until_ns"]) > int(run["start_ns"])
        ]
        assert [run["job_id"] for run in emitted] == [identifier]
    finally:
        stream.close()


@pytest.mark.parametrize("stop", [False, True])
def test_reviewed_finite_tone(stop):
    compiler = os.environ.get("WSPQ_PICO_COMPILER")
    if not compiler:
        pytest.skip("Selected native Pico build required")
    native = binary_path(Path(compiler).parent, "wspq-pico-governance")
    stream = NativeManagementStream(native, "tone")
    try:
        client = ManagementClient(stream, configuration()["pico"]["device_id"])
        client.connect()
        tone = dict(engine="pio-dma-gp2", carrier_hz=14097100, duration_ms=5000)
        review = client.tone_request("review", {"tone": dict(tone, proposed_drive_ma=4)})
        assert review["admission"] == "ready", review["reasons"]
        rid = "7" * 32
        start = dict(request_id=rid, tone=dict(tone, expected_drive_ma=4))
        with pytest.raises(PicoWireError):
            client.tone_request("start", start, revision='"stale"')
        assert not stream.command(action="inspect")["executions"]
        accepted = client.tone_request("start", start, revision=review["assessment_revision"])
        job = accepted["job"]
        assert job["phase"] == "accepted"
        at = int(job["scheduled_monotonic_ns"])
        stream.command(action="clock", now_ns=str(at))
        assert client.tone_status(rid)["job"]["phase"] == "running"
        if stop:
            client.tone_request(
                "stop", dict(job_id=job["job_id"]), revision=job["control_revision"]
            )
        else:
            stream.command(action="clock", now_ns=str(at + 5000000000))
        terminal = client.tone_status(rid)
        assert terminal["job"]["outcome"] == ("stopped" if stop else "completed")
        assert terminal["job"]["output_inactive_confirmed"]
        assert not terminal["current"]["output_active"]
        assert len(stream.command(action="inspect")["executions"]) == 1
    finally:
        stream.close()


def test_lost_start_is_reconciled_only_by_status_and_bound_stop():
    from types import SimpleNamespace

    from wsprrypi_qualification.pico_live import PicoLiveAdapter

    compiler = os.environ.get("WSPQ_PICO_COMPILER")
    if not compiler:
        pytest.skip("Selected native Pico build required")
    stream = NativeManagementStream(
        binary_path(Path(compiler).parent, "wspq-pico-governance"), "tone"
    )
    calls = []

    class LostStart(ManagementClient):
        def tone_request(self, operation, fields, *, revision=""):
            calls.append(operation)
            response = super().tone_request(operation, fields, revision=revision)
            if operation == "start":
                raise TimeoutError("simulated loss after acceptance")
            return response

    try:
        adapter = object.__new__(PicoLiveAdapter)
        adapter.plan = {"configuration": configuration()}
        adapter.management = LostStart(stream, adapter.plan["configuration"]["pico"]["device_id"])
        adapter.management.connect()
        adapter.audit = SimpleNamespace(cleaning_up=False)
        adapter.usb = SimpleNamespace(begin_cleanup=lambda: None)
        job = {
            "events": [
                dict(rf_on=True, frequency_nhz="14097100000000000", duration_ns="5000000000")
            ]
        }
        before = {"status": adapter.management.get("status", "status")}
        with pytest.raises(TimeoutError):
            adapter.observe_tones(job, before, lambda: None)
        assert calls == ["review", "start", "stop"]
        status = adapter.management.get("status", "status")["job"]
        assert not status["output_active"] and status["owner_id"] is None
        assert len(stream.command(action="inspect")["executions"]) == 1
    finally:
        stream.close()


@pytest.mark.parametrize(
    "state,offset,permitted",
    [
        ("synchronized", 0, True),
        ("holdover", 0, True),
        ("unsynchronized", 0, False),
        ("holdover", 120, False),
    ],
)
def test_native_schedule_uses_actual_clock_state(tmp_path, state, offset, permitted):
    from tests.support.pico_governance import Clock, EndpointStream

    compiler = os.environ.get("WSPQ_PICO_COMPILER")
    if not compiler:
        pytest.skip("Selected native Pico build required")
    clock = Clock()
    stream = EndpointStream(
        binary_path(Path(compiler).parent, "wspq-pico-governance"),
        tmp_path,
        clock,
        arguments=("qrss",),
    )
    try:
        client = ManagementClient(stream, configuration()["pico"]["device_id"])
        client.connect()
        for seconds in (0, 20, 24, 30):
            stream.command(
                dict(action="clock", now_ns=str((seconds + offset) * 10**9), clock_state=state)
            )
        ops = client.operations()
        assert ops["standalone"]["clock_state"] == state
        assert bool(ops["accepted"]) == permitted
        assert bool(stream.command(dict(action="inspect"))["executions"]) == permitted
    finally:
        stream.close()
