"""Production Pico USB/Soapy coordinator used by complete-test.

Persisted setup remains read-only. Controller UTC explicitly maintains qualified
runtime observations through the same owned management channel; GPS and SNTP
continue independently. All waveform jobs execute locally on RP2350.
"""

from __future__ import annotations

import concurrent.futures
import copy
import math
import platform
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from wsprrypi_qualification.audio import AudioParameters, create_slot_wav, slot_wav_name
from wsprrypi_qualification.capture_metadata import load_capture_metadata
from wsprrypi_qualification.carrier import (
    CarrierParameters,
    _aligned_tone_intervals,
    analyze_carrier,
)
from wsprrypi_qualification.cw_iq import analyze_synthetic_iq
from wsprrypi_qualification.cw_reference import write_expected_events
from wsprrypi_qualification.decoder import run_wsprd
from wsprrypi_qualification.models import WsprIdentity
from wsprrypi_qualification.noise import detect
from wsprrypi_qualification.offline import artifact, validate_document, write_json_new
from wsprrypi_qualification.pico_audit import AuditedStream, WireAudit
from wsprrypi_qualification.pico_campaign import (
    check_admission,
    check_prepared_correction,
    cw_analysis_plan,
    measurement_binding,
    plan_digest,
    validate_pico_plan,
)
from wsprrypi_qualification.pico_clock import uses_holdover, validate_native_clock
from wsprrypi_qualification.pico_event_plan import validate_event_job
from wsprrypi_qualification.pico_results import settings_match, validate_pico_bundle
from wsprrypi_qualification.pico_schedule import (
    NativeExecutionError,
    accepted_occurrence,
    completed_occurrence,
    next_occurrence,
    occurrence_id,
)
from wsprrypi_qualification.pico_serial import PicoCleanupError, PicoUsb, require_supported_platform
from wsprrypi_qualification.pico_time import TIME_POLICY, ChronyClock, ControllerTimeRefresh
from wsprrypi_qualification.pico_wire import (
    ManagementClient,
    PicoWireError,
    loads,
)
from wsprrypi_qualification.progress import ProgressReporter
from wsprrypi_qualification.real_capabilities import (
    CaptureCapabilityError,
    CaptureCapabilityPlan,
    LocalTransportLauncher,
    RuntimeAuthorization,
    SoapyCaptureCapability,
    capability_plan_sha256,
)
from wsprrypi_qualification.receiver_calibration import interpret_frequency, validate_live_binding


class PicoFixtureError(PicoWireError):
    """Receiver, prerequisite, or fixture cannot support a transmitter claim."""


class PicoMeasurementError(PicoWireError):
    def __init__(self, outcome: str) -> None:
        super().__init__("Pico measurement " + outcome + "; retained analysis classifies evidence")
        self.outcome = outcome


def _error_outcome(error: BaseException) -> str:
    if isinstance(error, PicoCleanupError):
        return "cleanup_failed"
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, (KeyboardInterrupt, InterruptedError)):
            return "aborted"
        seen.add(id(cause))
        cause = cause.__cause__
    if isinstance(error, NativeExecutionError):
        return "failed"
    if isinstance(error, PicoMeasurementError):
        return error.outcome
    return "blocked"


def _snapshot(
    client: ManagementClient,
    *,
    require_idle: bool = False,
    service_time: Callable[[], None] = lambda: None,
    holdover: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    gps_deadline: float | None = None

    def gps_observation() -> dict[str, Any]:
        nonlocal gps_deadline
        value = client.get("gps", "gps")
        active = value["boot_active"]
        if holdover or active is None or active["enabled"] is not True:
            return value
        if gps_deadline is None:
            gps_deadline = time.monotonic() + 2
        while True:
            runtime = value["runtime"]
            if (
                runtime is not None
                and all(runtime[k] is True for k in ("serial_present", "pps_present", "time_valid"))
                and int(runtime["age_ns"]) <= 3_000_000_000
                and runtime["error"] == ""
            ):
                return value
            remaining = gps_deadline - time.monotonic()
            if remaining <= 0:
                return value  # Admission retains its strict refusal and reason.
            time.sleep(min(0.02, remaining))
            service_time()
            value = client.get("gps", "gps")

    for resource, definition in (
        ("status", "status"),
        ("capabilities", "capabilities"),
        ("config", "config-read"),
        ("hardware", "application/$defs/hardware_read"),
        ("si5351", "si5351"),
        ("ntp-observations", "diagnostic"),
        ("gps", "gps"),
        ("rf-calibration", "diagnostic"),
        ("message-schedule", "diagnostic"),
    ):
        service_time()
        result[resource] = (
            gps_observation() if resource == "gps" else client.get(resource, definition)
        )
        if resource == "status" and require_idle:
            job = result[resource]["job"]
            if (
                job["owner_id"] is not None
                or job["output_active"]
                or job["state"] not in {"empty", "complete", "aborted", "missed"}
            ):
                raise PicoFixtureError(
                    "Pico is occupied; leave its existing owner and output unchanged"
                )
    # GPS estimates can advance between separate read-only resources. Retain
    # one matching current pair; never relax generation equality at admission.
    for _ in range(0 if holdover else 3):
        selection = result["rf-calibration"]["selection"]
        if selection is None or selection["next_source"] != "gps":
            break
        runtime = result["gps"]["runtime"]
        key = (
            "synthesizer_calibration"
            if result["rf-calibration"]["execution_engine"] == "si5351"
            else "timer_calibration"
        )
        estimate = runtime[key] if runtime is not None else None
        if estimate is not None and estimate["generation"] == selection["next_generation"]:
            break
        result["gps"] = gps_observation()
        result["rf-calibration"] = client.get("rf-calibration", "diagnostic")
    if client.hello is None:
        raise PicoWireError("Management hello missing")
    result["target"] = client.hello["target"]
    result["revision"] = client.etags["config"]
    verified = client.get("config", "config-read")
    if verified != result["config"] or client.etags["config"] != result["revision"]:
        raise PicoWireError("Configuration changed during Pico resource snapshot")
    return result


def _non_wspr_start_ns(now_ns: int, gps_enabled: bool) -> int:
    # WTP's exclusive deadline is the end of the requested UTC second,
    # rather than one rolling second after an arbitrary fractional instant.
    lead_ns = 7_000_000_000 if gps_enabled else 5_000_000_000
    return ((now_ns + lead_ns + 999_999_999) // 1_000_000_000) * 1_000_000_000


def _prepared_non_wspr_start_ns(
    job: dict[str, Any], capture_duration_s: float, capture_requested_monotonic: float
) -> int:
    """Choose a GPS start after USB preparation, with bounded retained quiet time."""
    now_ns = time.time_ns()
    start_ns = _non_wspr_start_ns(now_ns, True)
    elapsed = time.monotonic() - capture_requested_monotonic
    required = (start_ns - now_ns + int(job["total_duration_ns"])) / 1e9 + 2
    if elapsed < 0 or required > capture_duration_s - elapsed:
        raise PicoFixtureError("Receiver capture has insufficient post-job quiet margin")
    return start_ns


def _wait_for_arm_preparation(
    start_ns: int, receiver_ready: Callable[[], None], cancel: threading.Event
) -> None:
    """Keep the final resource snapshot fresh inside the unchanged ARM bound."""
    deadline = time.monotonic() + 45
    while True:
        receiver_ready()
        if cancel.is_set():
            raise InterruptedError("Pico controller cancelled before ARM preparation")
        remaining = (start_ns - time.time_ns()) / 1e9 - 9
        if remaining <= 0:
            return
        if time.monotonic() >= deadline:
            raise PicoFixtureError("Controller UTC moved during ARM preparation")
        cancel.wait(min(0.1, remaining))


def _private_destination(parent: Path) -> Path:
    parent = parent.absolute()
    for ancestor in (parent, *parent.parents):
        if ancestor.is_symlink() or (ancestor / ".git").exists():
            raise PicoWireError("Pico evidence must be outside checkouts and symlinked directories")
    parent.mkdir(parents=True, exist_ok=True)
    output = parent / ("pico-" + uuid.uuid4().hex)
    output.mkdir(mode=0o700)
    return output


def _authenticate_plan(plan: dict[str, Any]) -> None:
    if (
        plan["configuration"]["pico"]["utc_source"] == "controller"
        and plan.get("controller_time_refresh") != TIME_POLICY
    ):
        raise PicoWireError("Live controller UTC requires the maintained refresh policy")
    validate_document(plan, "pico-campaign-plan.schema.json")
    for item in (
        plan["compiler"],
        plan["installer"],
        *plan["encoder_sources"],
        *plan["analyzer_source"]["files"],
    ):
        if artifact(Path(item["path"])) != item:
            raise PicoWireError("Selected compiler/source binding changed before live access")
    receiver = plan["configuration"]["receiver"]
    if receiver["host"].lower().removesuffix(".local") not in {
        "localhost",
        "127.0.0.1",
        socket.gethostname().lower().split(".")[0],
        socket.getfqdn().lower().split(".")[0],
    }:
        raise PicoWireError(
            "Run Pico complete-test on the selected USB/SDR host; "
            "remote live delegation is unsupported"
        )
    for name in (
        ("capture_helper", "wsprd")
        if any(row["mode"] == "wspr" for row in plan["modes"])
        else ("capture_helper",)
    ):
        if not Path(receiver[name]).is_absolute() or not Path(receiver[name]).is_file():
            raise PicoWireError("Pico campaign requires installed absolute capture/decoder paths")
    # Current maintained wsprd identity parser qualifies ordinary Type 1 WSPR.
    # The production compiler still validates Type 2/3 plans without claiming
    # that the Type 1 decoder can qualify paired messages.
    if any(row["mode"] == "wspr" and len(row["jobs"]) != 1 for row in plan["modes"]):
        raise PicoWireError("Live Pico WSPR qualification currently requires a Type 1 station")
    validate_live_binding(
        plan["receiver_calibration"],
        receiver={
            **receiver,
            "device": receiver["serial"],
        },
        indicated_frequencies_hz=[plan["configuration"]["protocol"]["frequency_hz"]],
    )


class PicoLiveAdapter:
    """Own bounded USB and capture lifetimes, including failed acquisitions."""

    validation_purpose = "qualification"

    def __init__(
        self,
        plan: dict[str, Any],
        output: Path,
        reporter: ProgressReporter,
        cancellation: threading.Event,
    ) -> None:
        self.plan, self.output, self.reporter, self.cancel = plan, output, reporter, cancellation
        receiver = plan["configuration"]["receiver"]
        self.tools = {
            name: artifact(Path(receiver[name]))
            for name in (
                ("capture_helper", "wsprd")
                if any(row["mode"] == "wspr" for row in plan["modes"])
                else ("capture_helper",)
            )
        }
        write_json_new(
            output / "controller.json",
            dict(python=sys.version, platform=platform.platform(), tools=self.tools),
        )
        self.audit = WireAudit(output / "usb-io.jsonl")
        try:
            self.usb = PicoUsb(plan, cancellation)
            self.management = ManagementClient(
                AuditedStream(self.usb.management, self.audit, "management"),
                plan["configuration"]["pico"]["device_id"],
                purpose=self.validation_purpose,
            )
            self.discovery = self.management.connect()
            self.observed_owner: str | None = None
            self.observed_job: str | None = None
            self.time_refresh: ControllerTimeRefresh | None = None
            if plan.get("controller_time_refresh") == TIME_POLICY:
                self.time_refresh = ControllerTimeRefresh(
                    self.management, output / "controller-time.jsonl", ChronyClock()
                )
            self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        except BaseException as primary:
            errors = []
            refresh = getattr(self, "time_refresh", None)
            try:
                if refresh is not None:
                    refresh.close()
            except BaseException as cleanup:
                errors.append(cleanup)
            try:
                if hasattr(self, "usb"):
                    self.usb.close()
            except BaseException as cleanup:
                errors.append(cleanup)
            try:
                self.audit.close()
            except BaseException as cleanup:
                errors.append(cleanup)
            if errors:
                raise PicoCleanupError(primary, errors[0]) from primary
            raise
        self.capture = SoapyCaptureCapability(LocalTransportLauncher())
        self.jobs_attempted = False
        self.futures: list[concurrent.futures.Future[dict[str, object]]] = []
        self.receiver_cleanup_failed = False

    def snapshot(self, *, initial: bool = False) -> dict[str, Any]:
        self._service_time()
        value = _snapshot(
            self.management,
            require_idle=initial,
            service_time=self._service_time,
            holdover=uses_holdover(self.plan),
        )
        if self.validation_purpose == "governance":
            from wsprrypi_qualification.pico_context import check_transition

            previous = getattr(self, "_context_previous", None)
            if previous is not None:
                check_transition(previous, value)
            self._context_previous = value
        return value

    def _service_time(self) -> None:
        refresh = getattr(self, "time_refresh", None)
        if refresh is None or self.audit.cleaning_up or not refresh.due():
            return
        status = self.management.get("status", "status")
        owner = status["job"]["owner_id"]
        expected = self.observed_owner
        standalone = status["standalone"]
        # The product projects a native job into both status views.
        # Active output is ours only when both projections identify that job.
        owned_output = (
            owner is not None
            and owner == expected
            and status["job"]["job_id"] == self.observed_job
            and status["job"]["output_active"]
            and standalone["owner_id"] == owner
            and standalone["job_id"] == status["job"]["job_id"]
        )
        if (
            self.management.hello is None
            or status["job"]["boot_id"] != self.management.hello["target"]["boot_id"]
            or status["standalone"]["boot_id"] != self.management.hello["target"]["boot_id"]
            or (
                owner is not None
                and (owner != expected or status["job"]["job_id"] != self.observed_job)
            )
            or (standalone["output_active"] and not owned_output)
            or (
                owner is None
                and (
                    status["job"]["output_active"]
                    or status["job"]["state"] not in {"empty", "complete", "aborted", "missed"}
                )
            )
            or not status["standalone"]["configured"]
        ):
            raise PicoWireError("Controller time refresh refuses foreign or unresolved ownership")
        refresh.refresh(owned_job=owner is not None)

    def begin_cleanup(self) -> None:
        self.audit.cleaning_up = True
        self.usb.begin_cleanup()

    def inactive(self) -> dict[str, Any]:
        status: dict[str, Any] = self.management.get("status", "status")["job"]
        deadline = time.monotonic() + 40
        while (
            self.audit.cleaning_up
            and self.observed_owner == "e" * 32
            and self.management.hello is not None
            and status["boot_id"] == self.management.hello["target"]["boot_id"]
            and status["owner_id"] == self.observed_owner
            and status["job_id"] == self.observed_job
            and status["state"] in ("armed", "running")
            and time.monotonic() < deadline
        ):
            time.sleep(0.1)
            status = self.management.get("status", "status")["job"]
        if (
            self.management.hello is None
            or status["boot_id"] != self.management.hello["target"]["boot_id"]
        ):
            raise PicoWireError("Pico boot changed during inactivity verification")
        if status["output_active"] or status["state"] in {"loaded", "armed", "running", "failed"}:
            raise PicoWireError("Pico job/output is not quiescent")
        if self.plan["configuration"]["pico"]["engine"] == "si5351":
            si = self.management.get("si5351", "si5351")
            if (
                si["target"] != self.management.hello["target"]
                or si["runtime"] is None
                or si["runtime"]["transmit"] != "register_disabled"
            ):
                raise PicoWireError("Independent Si5351 register-disable observation failed")
            status["si5351_transmit"] = si["runtime"]["transmit"]
        return status

    def _capture_plan(self, directory: Path, name: str, duration: float) -> CaptureCapabilityPlan:
        r = self.plan["configuration"]["receiver"]
        stem = name + "-" + uuid.uuid4().hex
        plan = CaptureCapabilityPlan(
            Path(r["capture_helper"]),
            directory / f"{stem}-metadata.json",
            directory / f"{stem}.cf32",
            r["driver"],
            r["serial"],
            r["channel"],
            r["sample_rate_hz"],
            r["bandwidth_hz"],
            r["center_frequency_hz"],
            r["gain_db"],
            math.ceil(duration * r["sample_rate_hz"]),
            1_000_000,
            duration + 20,
            0.999,
        )
        write_json_new(directory / f"{name}-plan.json", plan.document())
        return plan

    def _capture(self, plan: CaptureCapabilityPlan) -> dict[str, object]:
        if artifact(plan.helper) != self.tools["capture_helper"]:
            raise PicoFixtureError("Capture helper changed during the campaign")
        authorization = RuntimeAuthorization(
            capability_plan_sha256(plan.document()),
            "pico-complete-test",
            datetime.now(UTC),
            True,
            False,
        )
        try:
            return self.capture.execute(plan, authorization, self.cancel)
        except CaptureCapabilityError as error:
            verified = False
            try:
                if error.diagnostic_path is not None:
                    diagnostic = loads(error.diagnostic_path.read_bytes())
                    native = (
                        diagnostic["native_failure_metadata"]
                        or diagnostic["rejected_capture_metadata"]
                    )
                    verified = (
                        diagnostic["execution"]["cleanup_verified"] is True
                        and native is not None
                        and load_capture_metadata(Path(native["path"])).cleanup_outcome
                        == "verified"
                    )
            except (OSError, ValueError, KeyError, TypeError):
                pass
            self.receiver_cleanup_failed |= not verified
            raise

    def observe(
        self,
        mode: str,
        job: dict[str, Any],
        directory: Path,
    ) -> dict[str, Any]:
        directory.mkdir()
        self.audit.cleaning_up = False
        self.usb.begin_operations(self.cancel)
        snapshot = self.snapshot()
        check_admission(self.plan, snapshot, purpose=self.validation_purpose)
        write_json_new(directory / "before.json", snapshot)
        caps = snapshot["capabilities"]["execution"]
        if (
            caps["engine"] != self.plan["configuration"]["pico"]["engine"]
            or mode not in caps["modes"]
        ):
            raise PicoWireError("Requested mode is unavailable on the active native engine")
        validate_event_job(
            job,
            maximum_events=caps["max_events"],
            maximum_duration_ns=int(caps["max_job_duration_ns"]),
        )
        for event in job["events"]:
            if event["rf_on"] and not any(
                int(r["minimum_nhz"]) <= int(event["frequency_nhz"]) <= int(r["maximum_nhz"])
                for r in caps["frequency_ranges"]
            ):
                raise PicoWireError("Job frequency lies outside advertised Pico ranges")
        write_json_new(directory / "capabilities.json", caps)
        off_plan = self._capture_plan(directory, "rf-off", 2)
        self._capture(off_plan)
        slot: datetime | None = None
        planned_start = None
        planned = None
        if mode != "tone":
            row = next(row for row in self.plan["modes"] if row["mode"] == mode)
            planned = self.management.operations()
            planned_start = next_occurrence(planned, snapshot["target"], row["specification"])
            wait_ns = planned_start - time.time_ns()
            if not 8_000_000_000 <= wait_ns <= 160_000_000_000:
                raise PicoFixtureError("No native occurrence inside the bounded capture window")
            if mode == "wspr":
                slot = datetime.fromtimestamp(planned_start // 120_000_000_000 * 120, UTC)
            self.observed_owner = "e" * 32
            self.observed_job = occurrence_id(mode, planned_start)
            wait_deadline = time.monotonic() + wait_ns / 1e9
            while time.time_ns() < planned_start - 8_000_000_000:
                self._service_time()
                if time.monotonic() >= wait_deadline:
                    raise PicoFixtureError("Clock moved during native occurrence preparation")
                if self.cancel.wait(0.1):
                    raise InterruptedError("Native schedule observation cancelled")
        duration = int(job["total_duration_ns"]) / 1e9 + 20
        capture_plan = self._capture_plan(directory, "rf-on", duration)
        future = self.pool.submit(self._capture, capture_plan)
        self.futures.append(future)
        incomplete = Path(str(capture_plan.output_path) + ".incomplete")

        def ready() -> None:
            if self.cancel.is_set():
                raise InterruptedError("Pico controller cancelled")
            if future.done():
                future.result()
                raise PicoFixtureError(
                    "Receiver ended before the complete transaction and quiet margin"
                )
            self._service_time()

        record: dict[str, Any] | None = None
        try:
            deadline = time.monotonic() + 12
            while (
                not incomplete.exists()
                or incomplete.stat().st_size < 2 * capture_plan.sample_rate_hz * 8
            ):
                ready()
                if time.monotonic() >= deadline:
                    raise PicoFixtureError("Receiver readiness/preamble deadline")
                self.cancel.wait(0.05)
            ready()
            prefix = np.fromfile(incomplete, dtype="<c8", count=2 * capture_plan.sample_rate_hz)
            if (
                prefix.size != 2 * capture_plan.sample_rate_hz
                or not np.all(np.isfinite(prefix))
                or np.any(np.abs(prefix.real) >= 0.999)
                or np.any(np.abs(prefix.imag) >= 0.999)
            ):
                raise PicoFixtureError("Receiver preamble is incomplete, nonfinite, or clipped")
            p = self.plan["configuration"]["protocol"]
            _channel, active, noise = detect(
                prefix,
                capture_plan.sample_rate_hz,
                capture_plan.center_frequency_hz,
                p["frequency_hz"],
                p["frequency_hz"] + (1 if mode == "dfcw" else -1) * p["shift_hz"]
                if mode in {"fskcw", "dfcw"}
                else None,
                1000,
                2,
                10,
            )
            if (
                set(noise["issues"])
                & {
                    "contaminated_noise_reference",
                    "nonstationary_noise_reference",
                    "unusable_noise_reference",
                }
                or float(np.mean(active)) > 0.01
            ):
                raise PicoFixtureError("Receiver RF-off preamble is not quiet in the DUT channel")
            prefix_path = directory / "preamble.cf32"
            prefix.tofile(prefix_path)
            write_json_new(
                directory / "readiness.json",
                dict(prefix=artifact(prefix_path), noise=noise, output_active=False),
            )
            self.jobs_attempted = True
            if mode == "tone":
                record = self.observe_tones(job, snapshot, ready)
            else:
                assert planned is not None and planned_start is not None
                record = self.observe_schedule(
                    job, snapshot, planned, planned_start, ready, directory
                )
            start_ns = record["start_utc_ns"]
            future.result(timeout=max(1, capture_plan.maximum_elapsed_s))
            metadata = load_capture_metadata(capture_plan.metadata_path)
            if metadata.retained_capture_start_utc is None:
                raise PicoFixtureError("Capture lacks retained UTC provenance")
            pre_quiet = start_ns / 1e9 - metadata.retained_capture_start_utc.timestamp()
            if pre_quiet < 2 or duration - pre_quiet - int(job["total_duration_ns"]) / 1e9 < 2:
                raise PicoFixtureError("Capture does not contain preamble/job/post-job silence")
            return self.analyze(
                mode,
                directory,
                snapshot,
                capture_plan,
                off_plan,
                slot,
                pre_quiet,
            )
        finally:
            if not future.done():
                self.cancel.set()
            try:
                future.result(timeout=15)
            except BaseException as error:
                # The capture capability retains its complete failure receipt.
                # The original transaction/analysis exception remains primary.
                if record is not None:
                    record["receiver_cleanup_pending"] = not future.done()
                write_json_new(
                    directory / "receiver-error.json",
                    dict(
                        kind=type(error).__name__,
                        detail=str(error),
                        cleanup_pending=not future.done(),
                    ),
                )
            if record is not None:
                write_json_new(directory / "transaction.json", record)

    def observe_schedule(
        self,
        job: dict[str, Any],
        before: dict[str, Any],
        planned: dict[str, Any],
        start: int,
        ready: Callable[[], None],
        directory: Path,
    ) -> dict[str, Any]:
        target = before["target"]
        deadline = time.monotonic() + int(job["total_duration_ns"]) / 1e9 + 15
        accepted = None
        identifier = ""
        while time.monotonic() < deadline:
            ready()
            current = self.management.operations()
            state = current["job"]["state"]
            if state in {"armed", "running"}:
                identifier = accepted_occurrence(current, target, job, start)
                if accepted is None:
                    accepted = current
                    self.observed_owner = current["job"]["owner_id"]
                    prepared = self.snapshot()
                    if prepared["revision"] != before["revision"]:
                        raise PicoWireError("Schedule configuration changed during execution")
                    check_prepared_correction(
                        self.plan,
                        prepared,
                        [before["gps"], prepared["gps"]],
                        job_id=identifier,
                        owner_id=self.observed_owner,
                        load_bracket=[before["gps"], prepared["gps"]],
                        purpose=self.validation_purpose,
                    )
                    if uses_holdover(self.plan):
                        validate_native_clock(current, before, prepared)
                    write_json_new(directory / "prepared.json", prepared)
            elif accepted is not None:
                finished = self.management.get("status", "status")["job"]
                if completed_occurrence(finished, target, identifier):
                    self.observed_owner = None
                    return dict(
                        kind="native_schedule",
                        planned=planned,
                        accepted=accepted,
                        terminal=finished,
                        job_id=identifier,
                        start_utc_ns=start,
                        released_status=self.inactive(),
                    )
            if self.cancel.wait(0.1):
                raise InterruptedError("Native schedule observation cancelled")
        raise PicoFixtureError("Native occurrence or its terminal record was unavailable")

    def observe_tones(
        self, job: dict[str, Any], before: dict[str, Any], ready: Callable[[], None]
    ) -> dict[str, Any]:
        engine = self.plan["configuration"]["pico"]["engine"]
        drive = (
            before["si5351"]["boot_active"]["drive_ma"]
            if engine == "si5351"
            else before["status"]["standalone"]["boot_gpio_drive_ma"]
        )
        receipts = []
        first_start = None
        for event in job["events"]:
            if not event["rf_on"]:
                continue
            ready()
            tone = dict(
                engine=engine,
                carrier_hz=int(event["frequency_nhz"]) // 10**9,
                duration_ms=int(event["duration_ns"]) // 10**6,
            )
            if first_start is not None:
                wanted = first_start + int(event["offset_ns"])
                while time.time_ns() < wanted - 1_000_000_000:
                    ready()
                    if self.cancel.wait(0.05):
                        raise InterruptedError("Finite Test Tone cancelled")
            review = self.management.tone_request(
                "review", dict(tone=dict(tone, proposed_drive_ma=drive))
            )
            if (
                review["admission"] != "ready"
                or review["requires_restart"]
                or review["boot_drive_ma"] != drive
            ):
                raise PicoWireError("Finite Test Tone review refused this carrier or drive")
            rid = uuid.uuid4().hex
            deadline = time.monotonic() + tone["duration_ms"] / 1000 + 10
            try:
                started = self.management.tone_request(
                    "start",
                    dict(request_id=rid, tone=dict(tone, expected_drive_ma=drive)),
                    revision=review["assessment_revision"],
                )
                self.observed_owner = self.observed_job = started["job"]["job_id"]
                while True:
                    status = self.management.tone_status(rid)
                    actual = status["job"]
                    if actual["job_id"] != self.observed_owner:
                        raise PicoWireError("Finite Test Tone identity changed")
                    if actual["phase"] == "terminal":
                        break
                    ready()
                    if time.monotonic() >= deadline:
                        raise PicoFixtureError("Finite Test Tone terminal receipt deadline")
                    if self.cancel.wait(0.05):
                        raise InterruptedError("Finite Test Tone cancelled")
                if (
                    actual["outcome"] != "completed"
                    or actual["recovery_required"]
                    or not actual["output_inactive_confirmed"]
                    or status["current"]["output_active"]
                ):
                    raise PicoFixtureError("Finite Test Tone completion or inactivity unconfirmed")
                receipts.append(dict(review=review, started=started, terminal=status))
                if first_start is None:
                    first_start = int(actual["scheduled_utc_ns"])
            except BaseException as primary:
                self.begin_cleanup()
                # Reconcile even when the Start ACK was lost. Never repeat Start.
                observed = self.management.tone_status(rid)
                actual = observed["job"]
                if actual["phase"] != "terminal":
                    observed = self.management.tone_request(
                        "stop", dict(job_id=actual["job_id"]), revision=actual["control_revision"]
                    )
                if (
                    not observed["job"]["output_inactive_confirmed"]
                    or observed["current"]["output_active"]
                ):
                    raise PicoFixtureError("Finite Test Tone cleanup unconfirmed") from primary
                raise
            finally:
                self.observed_owner = None
        if first_start is None:
            raise PicoFixtureError("Finite Test Tone plan has no carrier interval")
        return dict(
            kind="finite_test_tone",
            receipts=receipts,
            start_utc_ns=first_start,
            released_status=self.inactive(),
        )

    def analyze(
        self,
        mode: str,
        directory: Path,
        snapshot: dict[str, Any],
        capture: CaptureCapabilityPlan,
        off: CaptureCapabilityPlan,
        slot: datetime | None,
        pre_quiet: float,
        acquired_frequency: float | None = None,
    ) -> dict[str, Any]:
        config = self.plan["configuration"]
        p, r = config["protocol"], config["receiver"]
        if mode == "wspr":
            if slot is None:
                raise PicoFixtureError("WSPR slot missing")
            metadata = load_capture_metadata(capture.metadata_path)
            if metadata.retained_capture_start_utc is None:
                raise PicoFixtureError("WSPR capture UTC missing")
            captured = {
                **artifact(capture.metadata_path),
                "capture_id": metadata.capture_id,
                "retained_capture_start_utc": (
                    metadata.retained_capture_start_utc.isoformat().replace("+00:00", "Z")
                ),
                "retained_sample_count": metadata.retained_sample_count,
            }
            wav = directory / slot_wav_name(slot)
            create_slot_wav(
                capture.output_path,
                metadata.retained_capture_start_utc,
                slot,
                wav,
                directory / "audio.json",
                AudioParameters(
                    r["sample_rate_hz"],
                    r["center_frequency_hz"],
                    acquired_frequency if acquired_frequency is not None else p["frequency_hz"],
                ),
                capture_evidence=captured,
                profile_evidence=measurement_binding(self.plan),
            )
            if artifact(Path(r["wsprd"])) != self.tools["wsprd"]:
                raise PicoFixtureError("Decoder changed during the campaign")
            result = run_wsprd(
                wav,
                directory / "decode.json",
                WsprIdentity(p["callsign"], p["locator"][:4], p["power_dbm"]),
                executable=Path(r["wsprd"]),
                slot_utc=slot,
                capture_evidence=captured,
                profile_evidence=measurement_binding(self.plan),
                audio_evidence=artifact(directory / "audio.json"),
                data_directory=directory / "wsprd-data",
            )
            return dict(
                outcome=result["gate_outcome"],
                analysis=artifact(directory / "decode.json"),
                directory=str(directory),
            )
        run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-pico-" + uuid.uuid4().hex[:8]
        cw = cw_analysis_plan(self.plan, mode, run_id, pre_quiet)
        cw["capture_contract"]["sample_count"] = capture.sample_count
        cw["transmitter"]["drive_value"] = (
            snapshot["si5351"]["boot_active"]["drive_ma"]
            if config["pico"]["engine"] == "si5351"
            else snapshot["status"]["standalone"]["gpio_drive_ma"]
        )
        cw["transmitter"]["drive_unit"] = "mA"
        cw["transmitter"]["clock_reference"] = (
            str(snapshot["ntp-observations"]["nominal_sample_hz"])
            + " Hz nominal timer; RF reference retained in before.json"
        )
        write_json_new(directory / "mode-plan.json", cw, schema_name="cw-mode-plan.schema.json")
        write_expected_events(
            directory / "mode-plan.json",
            directory / "expected.json",
            source_revision=self.plan["analyzer_source"]["revision"],
        )
        acquired = dict(
            schema_version=1,
            evidence_type="cw_acquired_capture",
            run_id=run_id,
            mode=mode,
            plan=artifact(directory / "mode-plan.json"),
            expected_events=artifact(directory / "expected.json"),
            capture=artifact(capture.output_path),
            format="CF32LE",
            sample_count=capture.sample_count,
            sample_rate_hz=capture.sample_rate_hz,
            center_frequency_hz=capture.center_frequency_hz,
            acquired_sample_count=capture.sample_count,
            overflow_count=0,
            fixed_gain=True,
            agc_enabled=False,
            bias_tee_enabled=False,
            first_read_discarded=True,
            receiver=cw["receiver"],
            acquired_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            synthetic=False,
        )
        write_json_new(
            directory / "acquired.json", acquired, schema_name="cw-acquired-capture.schema.json"
        )
        observations, _gate = analyze_synthetic_iq(
            directory / "mode-plan.json",
            directory / "expected.json",
            directory / "acquired.json",
            directory / "observations.json",
            directory / "gate.json",
            source_revision=self.plan["analyzer_source"]["revision"],
            _metadata_schema="cw-acquired-capture.schema.json",
            _synthetic=False,
        )
        outcome = observations["analysis_outcome"]
        if mode == "tone":
            fft_size = min(262144, 2 ** int(math.log2(2 * r["sample_rate_hz"])))
            expected = loads((directory / "expected.json").read_bytes())
            carrier = analyze_carrier(
                off.output_path,
                capture.output_path,
                CarrierParameters(
                    r["sample_rate_hz"],
                    r["center_frequency_hz"],
                    p["frequency_hz"],
                    fft_size=fft_size,
                    temporal_on_intervals_s=_aligned_tone_intervals(
                        capture.output_path, cw, expected
                    ),
                ),
                directory / "carrier.json",
                rf_off_metadata_path=off.metadata_path,
                rf_on_metadata_path=capture.metadata_path,
                acquired=True,
                profile_evidence=measurement_binding(self.plan),
                temporal_cw_reference={
                    "alignment_policy": "independent_tone_duration_v1",
                    "plan": artifact(directory / "mode-plan.json"),
                    "expected_events": artifact(directory / "expected.json"),
                },
                receiver_calibration=self.plan["receiver_calibration"],
            )
            if carrier["gate_outcome"] != "passed":
                outcome = carrier["gate_outcome"]
        measured = [
            v["frequency_hz"]
            for v in observations["observations"]
            if v.get("frequency_hz") is not None
        ]
        write_json_new(
            directory / "receiver-interpretation.json",
            {
                "receiver_calibration": self.plan["receiver_calibration"],
                "frequencies": [
                    interpret_frequency(self.plan["receiver_calibration"], f) for f in measured
                ],
            },
        )
        return dict(
            outcome=outcome, analysis=artifact(directory / "gate.json"), directory=str(directory)
        )

    def close(self) -> None:
        self.begin_cleanup()
        self.cancel.set()
        pending = any(not future.done() for future in self.futures)
        self.pool.shutdown(wait=False, cancel_futures=True)
        try:
            try:
                self.usb.close()
            finally:
                try:
                    self.audit.close()
                finally:
                    refresh = getattr(self, "time_refresh", None)
                    if refresh is not None:
                        refresh.close()
        finally:
            if pending or self.receiver_cleanup_failed:
                raise PicoFixtureError("Receiver cleanup is still pending; qualification refused")


def run_pico_campaign(
    plan: dict[str, Any],
    output_parent: Path,
    reporter: ProgressReporter,
    *,
    enable_rf: bool,
    operator: str,
    rehearse: bool = False,
) -> dict[str, Any]:
    validate_pico_plan(plan)
    plan = copy.deepcopy(plan)
    if rehearse and enable_rf:
        raise PicoWireError("Rehearsal conflicts with RF authorization")
    if not rehearse and (not enable_rf or not operator.strip()):
        raise PicoWireError("Live Pico campaign requires explicit RF authority and operator")
    if not rehearse:
        require_supported_platform()
        _authenticate_plan(plan)
    output = _private_destination(output_parent)
    write_json_new(
        output / "requested-plan.json", plan, schema_name="pico-campaign-plan.schema.json"
    )
    result: dict[str, Any] = dict(
        schema_version=1,
        target_kind="pico",
        plan_sha256=plan_digest(plan),
        rehearsal=rehearse,
        qualification_claim=False,
        outcome="inconclusive",
        cleanup_verified=rehearse,
        settings_unchanged=None,
        transmitter_transaction_attempted=False,
        modes=[],
        errors=[],
        artifacts=[],
        output_directory=str(output),
    )
    adapter: PicoLiveAdapter | None = None
    cancellation = threading.Event()
    initial = None
    try:
        if rehearse:
            write_json_new(output / "plan.json", plan, schema_name="pico-campaign-plan.schema.json")
            result["modes"] = [
                dict(mode=row["mode"], observations=[], outcome="unattempted")
                for row in plan["modes"]
            ]
            result["outcome"] = "rehearsed"
        else:
            adapter = PicoLiveAdapter(plan, output, reporter, cancellation)
            initial = adapter.snapshot(initial=True)
            write_json_new(output / "initial.json", initial)
            if plan["configuration"]["pico"]["configuration_revision"] is None:
                plan["configuration"]["pico"]["configuration_revision"] = initial["revision"]
            result["plan_sha256"] = plan_digest(plan)
            write_json_new(output / "plan.json", plan, schema_name="pico-campaign-plan.schema.json")
            check_admission(plan, initial)
            write_json_new(output / "usb-topology.json", adapter.usb.identity)
            for row in plan["modes"]:
                entry: dict[str, Any] = dict(
                    mode=row["mode"], observations=[], outcome="inconclusive"
                )
                result["modes"].append(entry)
                reporter.emit("mode", "started", "Pico mode started", mode=row["mode"].upper())
                for number in range(1, 4):
                    observation: dict[str, Any] = dict(
                        number=number, frames=[], outcome="inconclusive"
                    )
                    entry["observations"].append(observation)
                    for index, job in enumerate(row["jobs"]):
                        reporter.emit(
                            "capture",
                            "started",
                            "Pico independent observation",
                            mode=row["mode"].upper(),
                            item=number,
                            item_count=3,
                        )
                        measured = adapter.observe(
                            row["mode"],
                            job,
                            output / f"{row['mode']}-{number}-{index + 1}",
                        )
                        observation["frames"].append(measured)
                        if measured["outcome"] != "passed":
                            observation["outcome"] = measured["outcome"]
                            entry["outcome"] = measured["outcome"]
                            raise PicoMeasurementError(measured["outcome"])
                    observation["outcome"] = "passed"
                entry["outcome"] = "passed"
                reporter.emit("mode", "completed", "Pico mode completed", mode=row["mode"].upper())
            result["outcome"] = "passed"
    except BaseException as error:
        result["errors"].append(dict(kind=type(error).__name__, detail=str(error)))
        result["outcome"] = _error_outcome(error)
        if adapter is None and not isinstance(error, PicoCleanupError):
            # Construction closes its owned interfaces before rethrowing.
            # No transmitter transaction has been attempted at this point.
            result["cleanup_verified"] = True
    finally:
        if adapter is not None:
            result["transmitter_transaction_attempted"] = adapter.jobs_attempted
            try:
                adapter.begin_cleanup()
                if adapter.jobs_attempted:
                    adapter.inactive()
                if adapter.jobs_attempted or initial is not None:
                    final = adapter.snapshot()
                    write_json_new(output / "final.json", final)
                    if initial is None:
                        raise PicoWireError("Initial settings snapshot unavailable")
                    result["settings_unchanged"] = settings_match(initial, final)
                result["cleanup_verified"] = (
                    result["settings_unchanged"] is True if adapter.jobs_attempted else True
                )
            except BaseException as error:
                result["errors"].append(dict(kind=type(error).__name__, detail=str(error)))
                result["outcome"] = "cleanup_failed"
            finally:
                try:
                    adapter.close()
                except BaseException as error:
                    result["errors"].append(dict(kind=type(error).__name__, detail=str(error)))
                    result["outcome"] = "cleanup_failed"
                    result["cleanup_verified"] = False
        if not (output / "plan.json").exists():
            write_json_new(output / "plan.json", plan, schema_name="pico-campaign-plan.schema.json")
        if not result["cleanup_verified"] and not rehearse:
            result["outcome"] = "cleanup_failed"
        result["qualification_claim"] = result["outcome"] == "passed" and result["cleanup_verified"]
        result["artifacts"] = [
            artifact(path) for path in sorted(output.rglob("*")) if path.is_file()
        ]
        try:
            validate_pico_bundle(output, result_document=result)
        except (OSError, ValueError, KeyError, TypeError) as error:
            result["errors"].append(dict(kind=type(error).__name__, detail=str(error)))
            result["outcome"] = "blocked" if result["cleanup_verified"] else "cleanup_failed"
            result["qualification_claim"] = False
        write_json_new(
            output / "result.json", result, schema_name="pico-campaign-result.schema.json"
        )
        reporter.emit("campaign", "completed", "Pico campaign " + result["outcome"])
    return result
