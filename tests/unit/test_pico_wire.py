"""Strict wire refusals and real Pico encoder/endpoint integration (no RF)."""

import copy
import json
import os
import queue
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest

from wsprrypi_qualification.offline import validate_document
from wsprrypi_qualification.pico_event_plan import validate_event_job
from wsprrypi_qualification.pico_wire import (
    ManagementClient,
    PicoWireError,
    WtpClient,
    crc32c,
    encode,
    loads,
    read_exact,
    validate_contract,
    wtp_frame,
)


class MemoryStream:
    def __init__(self, data=b"", fragment=3):
        self.data = bytearray(data)
        self.writes = []
        self.fragment = fragment

    def read(self, maximum, deadline):
        size = min(maximum, self.fragment)
        part = bytes(self.data[:size])
        del self.data[:size]
        return part

    def write(self, data, deadline):
        self.writes.append(data)

    def close(self):
        pass


def test_crc_independent_standard_vector():
    assert crc32c(b"123456789") == 0xE3069283


@pytest.mark.parametrize("value", [b"[]", b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}'])
def test_strict_json(value):
    with pytest.raises(ValueError):
        loads(value)


def test_exact_reader_partial_disconnect_and_deadline():
    assert read_exact(MemoryStream(b"abcdef", 1), 6, time.monotonic() + 1) == b"abcdef"
    with pytest.raises(ConnectionError):
        read_exact(MemoryStream(b"abc"), 6, time.monotonic() + 1)
    with pytest.raises(TimeoutError):
        read_exact(MemoryStream(b"abcdef"), 6, time.monotonic() - 1)


def response(client, body=None):
    return dict(
        type="response",
        protocol="WTP/1",
        session_id=client.session,
        request_id="0" * 31 + "1",
        op="PING",
        ok=True,
        body=body or {},
    )


@pytest.mark.parametrize(
    "mutation",
    [
        lambda m: m.update(protocol="WTP/2"),
        lambda m: m.update(session_id="f" * 32),
        lambda m: m.update(op="STATUS"),
        lambda m: m.update(request_id="e" * 32),
        lambda m: m.update(extra=True),
        lambda m: m.update(ok=1),
    ],
)
def test_bad_response_never_replays(mutation):
    stream = MemoryStream()
    client = WtpClient(stream)
    value = response(client)
    mutation(value)
    stream.data.extend(wtp_frame(value))
    with pytest.raises(PicoWireError):
        client.request("PING", {})
    assert len(stream.writes) == 1


@pytest.mark.parametrize("kind", ["crc", "magic", "length", "encoding"])
def test_bad_frames_refuse(kind):
    stream = MemoryStream()
    client = WtpClient(stream)
    frame = bytearray(wtp_frame(response(client)))
    if kind == "crc":
        frame[-1] ^= 1
    elif kind == "magic":
        frame[0] ^= 1
    elif kind == "encoding":
        frame[5] = 2
    else:
        frame[8:12] = struct.pack(">I", 65537)
    stream.data.extend(frame)
    with pytest.raises(PicoWireError):
        client.request("PING", {})


@pytest.mark.parametrize("split", [0, 1, 8, 15, 16, 17, -1])
def test_event_poll_preserves_fragment_across_deadline(split):
    class InterruptedFrame(MemoryStream):
        def __init__(self):
            super().__init__(fragment=65536)
            self.position = 0
            self.split = 0
            self.interrupted = False

        def read(self, maximum, deadline):
            if self.position == self.split and not self.interrupted:
                self.interrupted = True
                raise TimeoutError("poll deadline")
            if not self.interrupted:
                maximum = min(maximum, self.split - self.position)
            part = super().read(maximum, deadline)
            self.position += len(part)
            return part

    stream = InterruptedFrame()
    client = WtpClient(stream)
    event = dict(
        type="event",
        protocol="WTP/1",
        session_id=client.session,
        boot_id="b" * 32,
        event_id="1",
        event="JOB_STATE",
        body=dict(job_id="c" * 32, state="complete", output_active=False),
    )
    frame = wtp_frame(event)
    stream.split = len(frame) - 1 if split == -1 else split
    following = dict(event, event_id="2")
    stream.data.extend(frame + wtp_frame(following))
    with pytest.raises(TimeoutError):
        client.next_message(1)
    assert client.next_message(1) == event
    assert client.next_message(1) == following
    assert not stream.writes  # A poll timeout never replays a request.


def test_wrong_request_refuses_before_write():
    stream = MemoryStream()
    with pytest.raises(PicoWireError):
        WtpClient(stream).request("ARM", {"job_id": "a" * 32, "extra": True})
    assert not stream.writes


def ump_reply(identifier, body, *, delivery=False, status=200):
    value = dict(
        schema="usb-management/1",
        id=identifier,
        status=status,
        session="c" * 32,
        target=dict(scope="member", device_id="a" * 32, boot_id="b" * 32),
        body=json.dumps(body),
        etag="revision",
        delivery_required=delivery,
    )
    return value


def ump_frame(value):
    payload = encode(value)
    return b"UMP1" + len(payload).to_bytes(4, "big") + payload


def ump_hello():
    return ump_reply(
        1,
        dict(
            schema="usb-management-discovery/1",
            product="WsprryPico",
            firmware="fixture",
            max_request_bytes=32768,
            max_response_bytes=65536,
        ),
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda v: v.update(id=True),
        lambda v: v.update(extra=True),
        lambda v: v.update(schema="usb-management/2"),
        lambda v: v.update(session="not-a-session"),
        lambda v: v["target"].update(boot_id="bad"),
        lambda v: v["target"].update(device_id="e" * 32),
        lambda v: v["target"].update(scope="fleet"),
        lambda v: v.update(delivery_required=0),
        lambda v: v.update(status=True),
        lambda v: v.update(etag=None),
    ],
)
def test_management_malformed_discovery_never_accesses_resources(change):
    hello = ump_hello()
    change(hello)
    stream = MemoryStream(ump_frame(hello))
    with pytest.raises(PicoWireError):
        ManagementClient(stream, "a" * 32).connect()
    assert len(stream.writes) == 1


def test_management_error_response_is_acked_without_replay():
    stream = MemoryStream(
        ump_frame(ump_hello())
        + ump_frame(ump_reply(2, {"error": "absent"}, delivery=True, status=404))
        + ump_frame(ump_reply(2, {"acknowledged": True}))
    )
    client = ManagementClient(stream, "a" * 32)
    client.connect()
    with pytest.raises(PicoWireError):
        client.get("config", "config-read")
    requests = [loads(frame[8:]) for frame in stream.writes]
    assert [r["operation"] for r in requests] == ["hello", "request", "ack"]
    assert requests[1]["id"] == requests[2]["id"] == 2


@pytest.mark.parametrize("kind", ["missing", "boot", "id", "status", "body"])
def test_management_lost_or_wrong_ack_is_not_success(kind):
    ack = ump_reply(2, {"acknowledged": True})
    if kind == "boot":
        ack["target"]["boot_id"] = "d" * 32
    if kind == "id":
        ack["id"] = 3
    if kind == "status":
        ack["status"] = 409
    if kind == "body":
        ack["body"] = '{"acknowledged":false}'
    wire = ump_frame(ump_hello()) + ump_frame(
        ump_reply(2, {"contract": "Wsprry-Control/1", "config": None}, delivery=True)
    )
    stream = MemoryStream(wire + (b"" if kind == "missing" else ump_frame(ack)))
    client = ManagementClient(stream, "a" * 32)
    client.connect()
    with pytest.raises((PicoWireError, ConnectionError)):
        client.get("config", "config-read")
    assert len(stream.writes) == 3


def test_bad_decimal_and_utf8_limits_are_strict():
    value = dict(
        job_id="a" * 32,
        state="complete",
        output_active=False,
        ended_monotonic_ns="18446744073709551616",
    )
    with pytest.raises(PicoWireError):
        validate_contract(value, "wtp", "terminalRecord")
    value = dict(versions=["WTP/1"], client_name="é" * 64, client_version="1")
    with pytest.raises(PicoWireError):
        validate_contract(value, "wtp", "helloRequest")


def test_complete_merge_update_uses_current_closed_contract():
    value = {
        "contract": "Wsprry-Control/1",
        "schema": "config-update",
        "target": {"scope": "member", "device_id": "a" * 32, "boot_id": "b" * 32},
        "mode": "merge",
        "config": {
            "enabled": False,
            "station": {"callsign": "AA0NT", "locator": "EM18", "power_dbm": 37},
            "wifi": {"ssid": "test-network", "password": "test-password"},
            "schedules": [],
        },
    }
    validate_contract(value, "control", "config-update")
    for key, invalid in (("enabled", 1), ("schedules", {}), ("unknown", True)):
        bad = copy.deepcopy(value)
        bad["config"][key] = invalid
        with pytest.raises(PicoWireError):
            validate_contract(bad, "control", "config-update")
    bad = copy.deepcopy(value)
    bad["contract"] = "Wsprry-Control/2"
    with pytest.raises(PicoWireError):
        validate_contract(bad, "control", "config-update")


class ProcessStream:
    """Bounded test transport for actual production driver stdin/stdout."""

    def __init__(self, executable):
        self.process = subprocess.Popen(
            [str(executable)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self.incoming = queue.Queue()
        self.buffer = bytearray()

        def reader():
            while True:
                data = self.process.stdout.read(1)
                self.incoming.put(data)
                if not data:
                    return

        self.reader = threading.Thread(target=reader, daemon=True)
        self.reader.start()

    def write(self, data, deadline):
        assert time.monotonic() < deadline
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def read(self, maximum, deadline):
        try:
            first = self.incoming.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as error:
            raise TimeoutError("Production driver response") from error
        if not first:
            return first
        data = bytearray(first)
        # A serial read returns available bytes up to its bound. Do not turn
        # each queued pipe byte into an artificial fsync-heavy USB read.
        while len(data) < maximum:
            try:
                part = self.incoming.get_nowait()
            except queue.Empty:
                break
            if not part:
                self.incoming.put(part)
                break
            data.extend(part)
        return bytes(data)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=3)
        self.reader.join(timeout=3)
        self.process.stdout.close()
        self.process.stderr.close()


@pytest.fixture
def pico_build():
    value = os.environ.get("WSPQ_PICO_TEST_BUILD")
    if value is None:
        pytest.skip("Production Pico drivers require the explicit source-pair CI build")
    return Path(value)


def test_production_usb_management_ack_closed_control(pico_build):
    stream = ProcessStream(pico_build / "usb_management_driver")
    try:
        client = ManagementClient(stream, "a" * 32)
        assert client.connect()["product"] == "WsprryPico"
        caps = client.get("capabilities", "capabilities")
        assert caps["contract"] == "Wsprry-Control/1"
        config = client.get("config", "config-read")
        assert config["config"] is None
        status = client.get("status", "status")
        assert status["job"]["output_active"] is False
        assert status["network"]["configured_hostname"] == "pico-usb.local"
        for hostname in ("", "pico-c.local", "a" * 63 + ".local"):
            value = copy.deepcopy(status)
            value["network"]["configured_hostname"] = hostname
            validate_contract(value, "control", "status")
        for hostname in (
            "pico-c",
            "a" * 64 + ".local",
            "-pico.local",
            "pico-.local",
            "Pico.local",
            "pico.local.",
            "pico.other.local",
            "pico.local\n",
            None,
            1,
        ):
            value = copy.deepcopy(status)
            value["network"]["configured_hostname"] = hostname
            with pytest.raises(PicoWireError):
                validate_contract(value, "control", "status")
        assert client.sequence == 4  # ACK repeats the resource id.
        assert client.hello["target"]["boot_id"] == "b" * 32
        diagnostics = client.get("ntp-observations", "diagnostic")
        network = diagnostics["network"]
        assert network["configured_hostname"] == "pico-usb.local"
        assert "ntp_rate" in network and "ntp_pool" in network
        for mutate in (
            lambda n: n.pop("ntp_rate"),
            lambda n: n.update(unknown=True),
            lambda n: n["softap_netif"].update(unknown=True),
            lambda n: n["ntp_rate"].update(qualified=1),
            lambda n: n["ntp_pool"]["peers"][0].update(slot=4),
            lambda n: n["ntp_pool"]["peers"][0].update(slot=0.0),
            lambda n: n["ntp_rate"].update(generation="18446744073709551616"),
        ):
            bad = copy.deepcopy(diagnostics)
            mutate(bad["network"])
            with pytest.raises(PicoWireError):
                validate_contract(bad, "observation")
    finally:
        stream.close()


def test_vendored_contracts_match_candidate():
    source = os.environ.get("WSPQ_PICO_SOURCE")
    if source is None:
        pytest.skip("Explicit source-pair integration only")
    root = Path(__file__).resolve().parents[2]
    for name, filename in (
        ("control", "control-1"),
        ("network-diagnostics", "network-diagnostics"),
        ("rf-calibration", "rf-calibration-diagnostics"),
    ):
        assert (root / "schemas" / f"pico-{name}.schema.json").read_bytes() == (
            Path(source) / "engineering/protocol" / f"{filename}.schema.json"
        ).read_bytes()


def test_production_encoder_all_modes():
    executable = os.environ.get("WSPQ_PICO_COMPILER")
    if executable is None:
        pytest.skip("Production compiler requires the explicit source-pair CI build")
    base = dict(job_id="a" * 32, frequency_nhz="14097100000000000", allow_frequency_adjustment=True)
    for mode in ("tone", "wspr", "qrss", "fskcw", "dfcw"):
        value = dict(base, mode=mode)
        if mode == "tone":
            value["duration_ns"] = "12000000000"
            value.update(cycles=3, off_ns="2000000000")
        elif mode == "wspr":
            value.update(callsign="K1ABC", locator="FN42", power_dbm=37)
        else:
            value.update(
                message="TEST",
                space_frequency_nhz="14097095000000000" if mode != "qrss" else "0",
                timing=dict(
                    dot_ns="1000000000",
                    dash_ns="3000000000",
                    intra_gap_ns="1000000000",
                    character_gap_ns="3000000000",
                    word_gap_ns="7000000000",
                ),
                repeat_count=1,
                repeat_gap_ns="0",
            )
        result = subprocess.run(
            [executable],
            input=json.dumps(value),
            text=True,
            capture_output=True,
            check=True,
            timeout=5,
        )
        compiled = loads(result.stdout)
        assert len(compiled["source_revision"]) == 40
        assert len(compiled["jobs"]) == 1
        job = compiled["jobs"][0]
        assert job["mode"] == mode
        validate_event_job(job)
        validate_document(compiled, "pico-compiler-output.schema.json")
        invalid = copy.deepcopy(value)
        invalid["unknown"] = True
        refused = subprocess.run(
            [executable], input=json.dumps(invalid), text=True, capture_output=True, timeout=5
        )
        assert refused.returncode != 0 and not refused.stdout


def test_production_wspr_matches_independent_wsjtx_oracle():
    source, compiler = os.environ.get("WSPQ_PICO_SOURCE"), os.environ.get("WSPQ_PICO_COMPILER")
    if source is None or compiler is None:
        pytest.skip("Explicit source-pair compiler required")
    oracle = loads((Path(source) / "tests/wspr_oracle_vectors.json").read_bytes())
    vector = next(v for v in oracle["vectors"] if v["type"] == 2 and v["accepted"])
    value = dict(
        mode="wspr",
        job_id="a" * 32,
        frequency_nhz="14097100000000000",
        callsign=vector["call"],
        locator=vector["locator"],
        power_dbm=vector["power"],
        allow_frequency_adjustment=True,
    )
    result = subprocess.run(
        [compiler], input=json.dumps(value), capture_output=True, text=True, check=True, timeout=5
    )
    events = loads(result.stdout)["jobs"][0]["events"]
    assert (
        "".join(
            str((int(e["frequency_nhz"]) - int(value["frequency_nhz"]) + 2197265625) // 1464843750)
            for e in events
        )
        == vector["symbols"]
    )
    for index, event in enumerate(events):

        def boundary(n):
            return (n * 8192 * 1_000_000_000 + 6000) // 12000

        assert int(event["offset_ns"]) == boundary(index)
        assert int(event["duration_ns"]) == boundary(index + 1) - boundary(index)


def test_usb_audit_fault_never_blocks_cleanup(tmp_path, monkeypatch):
    import wsprrypi_qualification.pico_audit as module

    audit = module.WireAudit(tmp_path / "wire.jsonl")
    stream = MemoryStream()
    wire = module.AuditedStream(stream, audit, "wtp")

    def fail(_fd):
        raise OSError("injected full evidence disk")

    monkeypatch.setattr(module.os, "fsync", fail)
    with pytest.raises(PicoWireError, match="cleanup remains permitted"):
        wire.write(b"must not reach device", time.monotonic() + 1)
    assert stream.writes == []
    audit.cleaning_up = True
    wire.write(b"owned cleanup remains permitted", time.monotonic() + 1)
    assert stream.writes == [b"owned cleanup remains permitted"]
    with pytest.raises(PicoWireError, match="could not be sealed"):
        audit.close()


def test_production_usb_audit_reconstructs_fragmented_management(pico_build, tmp_path):
    from wsprrypi_qualification.pico_audit import AuditedStream, WireAudit, validate_wire_audit

    audit = WireAudit(tmp_path / "wire.jsonl")
    management_stream = ProcessStream(pico_build / "usb_management_driver")
    try:
        management = ManagementClient(
            AuditedStream(management_stream, audit, "management"), "a" * 32
        )
        management.connect()
        management.get("status", "status")
    finally:
        management_stream.close()
        audit.close()
    validate_wire_audit(tmp_path / "wire.jsonl", set(), management.hello["target"])
    lines = (tmp_path / "wire.jsonl").read_text().splitlines()
    lines.insert(1, lines[-1])
    # Sequence is also checked; an early/reordered seal is never accepted.
    (tmp_path / "wire.jsonl").write_text("\n".join(lines) + "\n")
    with pytest.raises(PicoWireError):
        validate_wire_audit(tmp_path / "wire.jsonl", set(), management.hello["target"])


@pytest.mark.parametrize("drop_fails", [False, True])
def test_cdc_close_drops_session_and_releases_resources_even_on_failure(monkeypatch, drop_fails):
    import sys
    from types import SimpleNamespace

    from wsprrypi_qualification.pico_serial import SerialStream

    dropped, released, closed = [], [], []

    def ioctl(fd, operation, *_args):
        if operation == 1:
            dropped.append(fd)
            if drop_fails:
                raise OSError("injected DTR failure")
        else:
            released.append(fd)

    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=ioctl))
    monkeypatch.setitem(
        sys.modules, "termios", SimpleNamespace(TIOCMBIC=1, TIOCM_DTR=2, TIOCNXCL=3)
    )
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))
    stream = SerialStream.__new__(SerialStream)
    stream.fd = 42  # An injected descriptor; no physical file/device is opened.
    stream._exclusive = True
    stream._session_started = True
    if drop_fails:
        with pytest.raises(OSError, match="DTR failure"):
            stream.close()
    else:
        stream.close()
    assert dropped == released == closed == [42]
    assert stream.fd is None
    stream.close()
    assert closed == [42]


def test_partial_cdc_open_never_drops_an_unowned_session(monkeypatch):
    import sys
    from types import SimpleNamespace

    from wsprrypi_qualification.pico_serial import SerialStream

    def forbidden(*_args):
        raise AssertionError("Cleanup modified another session before ownership")

    closed = []
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=forbidden))
    monkeypatch.setitem(sys.modules, "termios", SimpleNamespace())
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))
    stream = SerialStream.__new__(SerialStream)
    stream.fd = 42
    stream._exclusive = False
    stream._session_started = False
    stream.close()
    assert closed == [42]
