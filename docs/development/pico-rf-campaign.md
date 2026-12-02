# Pico RF campaigns

Use the management USB interface to observe the Pico's native WSPR or keyed-message schedule. Match the enabled station, frequency, mode, and waveform to the selected campaign row before rehearsal. The Pico schedules each occurrence independently. The harness observes acceptance and completion and records the receiver samples. Select Test Tone separately with saved schedules disabled. The management client reviews the requested finite tone and drive, starts with the assessment revision, and checks terminal status and inactive output.

## Host and prerequisites

Portable composition, rehearsal, result validation, and signal analysis support native Windows, macOS, and Linux. Live USB supports native macOS and Linux only. It fails before device access on Windows and WSL. Execute on the host that physically owns both Pico USB and the SDR; this route does not delegate USB/SDR access over SSH. A controller can invoke the installed command on that host through its independently authorized management connection.

Use an installed Python 3.11+ Harness environment, a real Soapy-enabled capture helper, and an installed `wsprd` for WSPR. Build the offline compiler against the intended Pico checkout, without downloading an SDK or building firmware:

```text
cmake -S HARNESS_SOURCE -B COMPILER_BUILD -DWSPQ_BUILD_SOAPY=OFF -DWSPQ_PICO_SOURCE=PICO_SOURCE
cmake --build COMPILER_BUILD --config Release --target wspq-pico-compile
```

The compiler embeds the Pico Git revision and hashes of its actual encoder and native execution source inputs. Composition checks those hashes against the selected checkout and refuses a stale compiler. The plan binds the compiler binary, encoder inputs, selected installer/discovery script, and a separate content identity for Harness controller/analyzer sources. The target's observed firmware version and boot identity are retained separately. A compiler source revision alone does not establish which bytes are installed on a board.

Install or upgrade firmware separately through Pico's shared USB installer and retain the exact developer/release bundle and same-board reference. Campaigns never flash, restart, provision, change an engine, or rewrite saved settings. The selected configuration must already be active and usable.

### Continuous UTC observations

Leave existing NTP services and Pico SNTP/GPS updates running. A recorded snapshot is an observation, not a request to freeze the clock. GPS-enabled rows continue using GPS; an already operational SNTP source may be selected for GPS-disabled rows without a controller-time dependency.

An explicitly selected `controller` route binds refresh policy version 1 into the composed plan. Firmware controller observations expire after 90 seconds; the harness refreshes them every 30 seconds through its single owned management client. It services the existing main-thread preparation/polling path during WSPR slot waits, capture readiness, and armed/running jobs, and reacquires time before admission or the next job after lengthy offline analysis. It creates no competing USB owner or unsynchronized background reader. A competing job owner blocks a time submission. Cleanup does not depend on another clock update.

The current host-time capability discovers `chronyc`, pins its executable identity, and observes bounded tracking CSV without changing the service. The controller checks host qualification and time-transfer uncertainty throughout the observation. Each qualified sample and management acknowledgment is retained. For a GPS-selected observation the accepted native job supplies the clock state, age, uncertainty, and boot identity. The harness compares these with advertised execution limits and the surrounding source observations. The applied RF correction has separate provenance in the job-bound calibration evidence.

### Receiver cancellation receipts

The native capture helper observes a cooperative stop file at its metadata path plus `.cancel`. The local capture launcher exclusively creates that plan-derived file on cancellation or its outer timeout, then gives the owned helper at most five seconds to finish cleanup and publish native failure metadata. A cancellation already requested before launch is published before the helper can configure a receiver. The native capture loop checks the stop request around configuration and bounded reads, closes/releases its actual resources, removes incomplete IQ, and writes the existing failure receipt.

An unresponsive helper is still terminated within the bounded stop deadline. Process exit alone never proves native SDR cleanup: a missing, malformed, or failed native receipt continues to make cleanup unsuccessful. Preserve both the process-execution diagnostic and the native receipt, including their distinct timeout/cancellation causes. This protocol requires the corrected native helper; stage and bind its newly built executable rather than reusing an older helper that ignores cooperative cancellation. No firmware, clock service, or receiver-service change is involved.

## Prepare a configuration

Copy [the illustrative configuration](../../examples/pico-campaign-configuration.json) to a private location outside Git. Replace every machine, device, port, path, station, and RF-path field with current facts. The example is hardware-free input, not an authorization receipt or a description of a connected bench.

`pico.serial` is the exact uppercase 16-character USB serial. `device_id` is the first 32 lowercase hex characters of SHA-256 over the bytes `b"WsprryPico/1" + bytes.fromhex(serial)`. Discovery must independently match the physical USB parent and management interface 4. The control carrier is USB and the board is Pico 2 W. Choose the operating mode that matches the board's enabled schedule. Observe repeated occurrences separately. A missing occurrence, changed revision, unexpected job, or missing terminal receipt prevents a passing observation. The campaign leaves saved schedules and station settings under operator control.

## Rehearse and execute

Derive options from the installed `complete-test --help`. The Pico form is:

```text
wsprrypi-qualification complete-test pico localhost --sdr driver=sdrplay,serial=RECEIVER_SERIAL --pico-configuration PRIVATE_CONFIG.json --pico-compiler COMPILER_BUILD/wspq-pico-compile --rehearse
```

The receiver host and exact SDR selector must agree with the configuration. The physical Pico serial can replace the `pico` positional selector. On a live-capable host, replace `--rehearse` with `--enable-rf` only when the current task authorizes the resolved bench and RF path. Pi backend/deployment overrides cannot be combined with Pico options. Repeat `--mode TONE`, `--mode WSPR`, `--mode QRSS`, `--mode FSKCW`, or `--mode DFCW` to select modes; omission runs all five in canonical order. Duplicate modes are refused.

`--pico-output-parent` selects a private directory outside all checkouts and symlinked directory trees. The command creates a new exclusive run directory. It prints the durable progress JSONL path and exact viewer command before long-running work. Rehearsal compiles and validates the plan offline. The observation requires a quiet preamble, a bounded capture, the matching scheduled frame or finite tone, and a confirmed inactive output. On loss of a scheduled observation, the observer releases its receiver and management resources. Firmware continues to govern the saved schedule.

## Evidence and interpretation

Validate a retained bundle without device access:

```text
wsprrypi-qualification validate-complete-test ABSOLUTE_RUN_DIRECTORY
```

The private result includes requested and frozen plans, full resource snapshots, actual USB topology, native operations, finite Test Tone receipts, and terminal journals, a sealed USB byte audit including management delivery ACKs, exact-count IQ/metadata, RF-off/preamble evidence, complete decoder stdout/stderr, mode references, analysis, correction/clock provenance, final state, and an artifact inventory. The validator checks identities, hashes, reference confinement, selected mode order, exactly three independent observations, actual job/capture uniqueness, measurement outcomes, cleanup, and settings preservation. It rejects a rehearsal or partial run presented as qualification.

Acquired carrier, WAV conversion, and decoder records carry a native Pico context with the configuration identity and digest of the complete frozen campaign plan. These records do not substitute a Pi backend or bench/test profile. The Pico result validator checks this context, each independent carrier capture and native metadata reference, and the retained timing reference. Use `validate-complete-test` for Pico bundles; the general bench/test profile readers refuse Pico evidence. Live capture metadata uses canonical UTC timestamps ending in `Z` for acquired-IQ replay.

Outcomes distinguish `passed`, `failed`, `blocked`, `inconclusive`, `aborted`, `cleanup_failed`, `unattempted`, and `rehearsed`. CLI exit codes are 0 for pass or rehearsal, 4 for measurement failure, 130 for cancellation, 5 for cleanup failure, and 3 for other unsuccessful outcomes. A result applies only to the recorded board, installed bytes, engine, band, mode, clock/correction state, receiver, and conducted path. Decode success is not calibrated power or spectral compliance.

Automatic Si5351 correction is experimental. Successful selection and operation do not demonstrate improved accuracy. The prior resolution-limited investigation is finally closed as inconclusive; improved performance is not a campaign gate, and these commands do not reopen that investigation or expand acquisition windows.

## Software acceptance

CI selects an immutable Pico source, builds its actual encoder plus production native scheduler and USB-management fixtures, and exercises the new portable and POSIX adapters without hardware. macOS and Linux run the production endpoint fixtures; Windows builds the portable compiler and exercises planning/refusal/analysis. The full Linux suite, typing, lint/format, distributions, wheel smoke test, and native mock capture CTests remain required. Pi/Pico network and USB paired integration remain separate required companion checks when product interfaces or their fixtures change. None of these software checks establishes target RF, timing, physical USB, installed-image, or release-artifact qualification.

For a short connected harness-control check, use the [Pico software governance gate](pico-governance-gate.md). It executes one keyed job and one WSPR job with simulated scheduling and retained validation, plus focused failure checks. Its results never qualify hardware or reduce live observation requirements.
