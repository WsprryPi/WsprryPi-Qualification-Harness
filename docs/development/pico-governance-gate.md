# Pico software governance gate

The original Step 1 development gate exercises one short QRSS job and one WSPR job with its carrier prerequisite through `PicoLiveAdapter.observe`, the real framed WTP client, the selected Pico source's production Endpoint and JobService, production measurement writers, cleanup, and retained observation validation. It does not execute a three-observation campaign or change live qualification policy.

The intended question is whether the harness can govern a bounded test and report its outcome. Firmware transmission correctness, physical USB, real SDR acquisition, RF timing, calibration, spectra, and the configuration matrix remain outside this gate.

The separate `--connected-capture` Step 2 below replaces the virtual receiver worker with the production process/capture stack. It selects exactly three cases and does not run WSPR. The following baseline sections describe Step 1 unless explicitly stated otherwise.

## Run

Use the harness development environment, a local Pico source checkout whose contracts match the harness, CMake and a C++20 compiler, and a real WSJT-X `wsprd`. No SDK, firmware build, bench host, or device is needed. Source trees are read-only inputs. Choose build and output directories outside both source trees; the output directory must not already exist. The script and its test support are development tools, not an installed live command.

```text
cmake -S HARNESS_SOURCE -B BUILD -DWSPQ_BUILD_SOAPY=OFF -DWSPQ_BUILD_TESTS=ON -DWSPQ_PICO_SOURCE=PICO_SOURCE
cmake --build BUILD --config Release --parallel 2
python scripts/pico_governance_gate.py --source PICO_SOURCE --native BUILD --wsprd ABSOLUTE_WSPRD --output NEW_OUTPUT
python scripts/pico_governance_gate.py --validate --output NEW_OUTPUT
```

The command prints a nonqualifying summary and exits unsuccessfully if a required scenario or retained validation fails. `--scenario keyed|wspr|receiver|cancel` runs one diagnostic slice; each slice is independently validated before a successful exit. A slice is not the complete gate. The default `all` includes the evidence corruption checks. A fresh process validates each scenario from retained files, using the maintained `_validate_frame`, transaction, capture-metadata, analysis, audio, and decoder semantics rather than a replacement measurement validator.

The gate requires one representative `pio-dma-gp2` configuration with GPS and automatic correction disabled. It compiles `ET` with a 0.7-second dot for QRSS and checks WSPR identity `K1ABC FN42 37` with the independent WSJT-X decoder. Job IDs remain independent and live campaign observation counts remain three.

## Substitutions and evidence

The fixture seeds a saved station or keyed-message schedule before the management session. A simulated clock advances the production Pico scheduler and native job service. A hardware-inhibited engine records each executed interval, and the receiver fixture renders IQ from those intervals. USB management frames pass through the production endpoint and local USB API. Additional peripheral diagnostics use maintained fixture responses. The software gate retains the target and boot, matched occurrence, accepted job, terminal record, raw USB exchanges, captured IQ, independent analysis, cleanup receipts, and inventory.

The default gate exercises QRSS, WSPR, unavailable receiver, and cancellation. Cancellation ends observation. Firmware retains ownership of the saved schedule and can finish its own transmission. A fresh validator rejects missing transactions, contradictions in rehashed evidence, missing native cleanup, and claims of hardware qualification. The host-only finite Test Tone tests separately exercise review, revision-bound start, terminal status, explicit stop, and reconciliation of a lost start reply.

## Connected receiver process

```text
python scripts/pico_governance_gate.py --source PICO_SOURCE --native BUILD --wsprd ABSOLUTE_WSPRD --output NEW_OUTPUT --connected-capture
python scripts/pico_governance_gate.py --validate --output NEW_OUTPUT
```

The connected fixture runs the production capture worker, native writer, QRSS analyzer, and retained-evidence validator using an execution-driven receiver sample source. The three cases cover success, receiver failure before readiness, and receiver loss during a scheduled occurrence. Native capture metadata, prefix readiness, process exit, and receiver cleanup are checked independently. A forged cleanup success or missing native metadata fails independent validation.

## One-job runner and the physical gate

The smoke runner observes one matching short QRSS occurrence from a previously enabled native schedule. It compares settings before and after observation, binds the reviewed plan to the target and actual execution, and requires a separate authorization for physical RF.

### Precisely authorized physical invocation

Prepare and review one current QRSS plan with the maintained Pico plan composer, using the current installed compiler/source artifacts, actual selected backend and settings, the management USB role and SDR identity, and the operator-confirmed RF path. Do not substitute a fixture plan or an old run bundle. Obtain its digest with `pico_campaign.plan_digest`; the runner confirms that exact digest before constructing a physical adapter. Run on the selected USB/SDR host only, after the independently authorized host/device preflight.

```text
python -m wsprrypi_qualification.pico_smoke run --help
python -m wsprrypi_qualification.pico_smoke run --plan PLAN.json --output-parent PRIVATE_OUTPUT --operator OPERATOR --expected-plan-sha256 REVIEWED_DIGEST --enable-rf
python -m wsprrypi_qualification.pico_smoke validate PRIVATE_RUN_DIRECTORY
```

The physical command requires a separate explicit authorization; the offline checks do not grant it. An attempt receipt is written before physical adapter construction. An invocation consumes its attempt even if opening or admission fails, and contains no retry loop. Do not invoke it again under the same one-attempt authorization. It never flashes firmware, changes backend/settings, operates services, or performs a carrier prerequisite or another protocol job. The output directory and exact progress-viewer command are printed before device access.

### Deadline and ownership composition

The operation cancellation token has one 120-second absolute deadline shared by construction, management reads, readiness, and capture supervision. It is not a fresh allowance for every request. Cleanup uses a separate 45-second absolute deadline, created once and rebound to the management stream after every production cleanup reset. The existing capture unwind has a fifteen-second drain bound. Device closure precedes analysis; unchanged production analysis runs in a fresh isolated subprocess with a sixty-second timeout. Fresh retained validation has a thirty-second timeout. Both subprocess allowances are additionally clamped to the remaining 300-second software budget. The nominal allowances total 270 seconds, leaving thirty seconds for local publication and overhead; these are failure bounds, not waits to consume. This is cooperative software supervision with bounded transport/process operations, not a guarantee against a stalled OS or filesystem.

The schema-backed result is distinct from campaign qualification evidence. Passing publication requires a fresh validator to accept the inventory, original authorized plan and permitted initial-revision binding, transaction completion and release, complete capture/analysis, final inactive unowned state, unchanged settings, and sealed USB audit. All four admission/settings snapshots are compared with their retained management GET response bodies and ACK sequence. A provisional passing result is kept separate until validation returns; validation failure publishes an unsuccessful result. Partial failure bundles preserve primary and cleanup errors separately and check retained transaction and receiver-failure evidence without inventing missing proof.

## Receiver-loss negative gate

The maintained [receiver-loss development tool](pico-negative-gate.md) wraps this unchanged one-job runner with a single owned-child injection, read-only preparation, generated offline regressions, and independent retained assessment. Its physical path requires separate authorization and does not promote receiver cleanup failure into success.
