// Hardware-free governance fixture. The native scheduler owns execution. The
// controller can advance simulated time and send production USB management frames.
#include "network/local_usb_api.hpp"
#include "network_support.hpp"
#include "pico_encoder_identity.hpp"
#include "rf/waveform.hpp"
#include "usb/management_endpoint.hpp"

#include <iostream>

using namespace wsprrypico;
using namespace wsprrypico::execution;
constexpr std::uint64_t epoch = 1786449600000000000ULL;
constexpr std::uint64_t second = 1'000'000'000ULL;

struct ScheduleClock : network_test::Clock {
    ClockState state = ClockState::Synchronized;
    std::uint64_t observed = 0;
    ClockSnapshot snapshot() const override {
        auto value = network_test::Clock::snapshot();
        value.state = state;
        value.sync_age_ns = state == ClockState::Holdover ? now - observed : 0;
        return value;
    }
};
struct Execution {
    Job job;
    std::uint64_t start, until;
};

struct RecordingEngine : RfEngine {
    standalone::DryRunEngine inhibited;
    network_test::Clock& clock;
    std::vector<Execution> executions;
    explicit RecordingEngine(network_test::Clock& source) : clock(source) {}
    PadObservation pad{};
    bool simulated_active = false;
    PadObservation pad_observation() const override {
        return pad;
    }
    PrepareResult prepare(const Job& job) override {
        if (job.mode != "tone")
            return inhibited.prepare(job);
        if (job.events.size() != 1 || !job.events[0].frequency_nhz)
            return {};
        const auto hz = *job.events[0].frequency_nhz;
        const auto increment = rf::frequency_increment(hz);
        if (!increment)
            return {};
        return {true, {{0, hz, rf::realized_nhz(*increment)}}};
    }
    bool schedules_locally() const override {
        return true;
    }
    bool begin(const Job&, std::uint64_t) override {
        return false;
    }
    bool schedule(const Job& job, std::uint64_t start,
                  const LocalStartConditions& conditions) override {
        if (!inhibited.schedule(job, start, conditions))
            return false;
        executions.push_back({job, start, start});
        pad = {static_cast<unsigned>(executions.size()), clock.now, 2, 4};
        return true;
    }
    EngineReport poll(std::uint64_t now) override {
        auto result = inhibited.poll(now);
        simulated_active = false;
        if (!executions.empty() &&
            (result.state == EngineState::Running || result.state == EngineState::Complete)) {
            auto& run = executions.back();
            run.until = std::max(run.start, std::min(now, run.start + run.job.total_duration_ns));
            if (result.state == EngineState::Running && now >= run.start) {
                const auto elapsed = now - run.start;
                for (const auto& event : run.job.events) {
                    if (elapsed >= event.offset_ns &&
                        elapsed - event.offset_ns < event.duration_ns) {
                        simulated_active = event.rf_on;
                        break;
                    }
                }
            }
            result.output_active = simulated_active;
        }
        return result;
    }
    bool disable(std::uint64_t deadline) override {
        (void)poll(clock.now);
        simulated_active = false;
        return inhibited.disable(deadline);
    }
    bool output_active() const override {
        return simulated_active;
    }
};
std::vector<std::uint8_t> unhex(std::string_view s) {
    std::vector<std::uint8_t> result;
    auto digit = [](char c) { return c <= '9' ? c - '0' : c - 'a' + 10; };
    for (std::size_t i = 0; i + 1 < s.size(); i += 2)
        result.push_back(static_cast<std::uint8_t>((digit(s[i]) << 4) | digit(s[i + 1])));
    return result;
}
std::string hex(std::span<const std::uint8_t> bytes) {
    std::string result;
    constexpr char digits[] = "0123456789abcdef";
    for (auto b : bytes) {
        result += digits[b >> 4];
        result += digits[b & 15];
    }
    return result;
}
int main(int argc, char** argv) {
    const std::string mode = argc == 2 ? argv[1] : "qrss";
    if (argc > 2 ||
        (mode != "tone" && mode != "wspr" && mode != "qrss" && mode != "dfcw" && mode != "fskcw"))
        return 4;
    network_test::Flash flash;
    standalone::Store store(flash);
    if (!store.load())
        return 2;
    auto config = standalone::factory_config();
    config.enabled = mode == "wspr";
    config.gpio_drive_ma = 4;
    config.callsign = "K1ABC";
    config.locator = "FN42";
    config.power_dbm = 37;
    config.wspr_dial_frequency_hz = 14095600;
    config.schedules = {{240, static_cast<unsigned>((epoch / second + 120) % 240)}};
    if (!store.save(config))
        return 2;
    if (mode != "wspr" && mode != "tone") {
        standalone::MessageSchedule saved;
        saved.enabled = true;
        saved.period_s = 120;
        saved.first_start_utc_ns = epoch + 30 * second;
        auto& m = saved.message;
        m.mode = mode;
        m.text = "ET";
        m.mark_frequency_nhz = 14097100 * second;
        m.space_frequency_nhz =
            mode == "qrss" ? 0 : (mode == "dfcw" ? 14097105 : 14097095) * second;
        m.dot_ns = 700000000;
        m.dash_ns = 3 * m.dot_ns;
        m.intra_gap_ns = mode == "dfcw" ? 233333100 : m.dot_ns;
        m.character_gap_ns = mode == "dfcw" ? m.dot_ns : 3 * m.dot_ns;
        m.word_gap_ns = (mode == "dfcw" ? 3 : 7) * m.dot_ns;
        m.repeat_count = 1;
        m.allow_frequency_adjustment = true;
        if (!store.save_message_schedule(saved))
            return 2;
    }
    ScheduleClock clock;
    clock.utc = epoch;
    clock.now = 0;
    struct FixtureIdentity : IdentitySource {
        std::string new_boot_id() override {
            return std::string(32, 'b');
        }
    } identity;
    RecordingEngine engine(clock);
    ServiceConfig limits;
    limits.maximum_holdover_age_ns = 60 * second;
    limits.capability_engine = "pio-dma-gp2";
    limits.minimum_frequency_nhz = rf::minimum_frequency_nhz;
    limits.maximum_frequency_nhz = rf::maximum_frequency_nhz;
    standalone::FrequencyPolicyEngine policy(engine, store, limits.minimum_frequency_nhz,
                                             limits.maximum_frequency_nhz);
    JobService service(clock, policy, identity, limits);
    standalone::Scheduler scheduler(store, service);
    network_test::Network network;
    constexpr auto device = "1a528102027ce5a44fcb0b2d85b5e9e9";
    network::BrowserApi browser(service, store, scheduler, network, device, "governance-fixture");
    browser.test_tone_policy(policy);
    network::LocalUsbApi api(browser);
    usb::ManagementEndpoint endpoint(
        device, service.status().boot_id, "governance-fixture",
        [&](const network::HttpRequest& request, std::uint64_t sequence) {
            return api.handle(request, sequence);
        },
        [&](std::uint64_t sequence, bool delivered) { api.finish(sequence, delivered); });
    std::string line;
    while (std::getline(std::cin, line)) {
        auto value = json::parse(line);
        if (!value)
            return 2;
        auto get = [&](std::string_view k) { return value->get(k).value_or(json::Value{}); };
        const auto action = get("action").string();
        if (action == "connect")
            endpoint.connect(std::string(32, 'c'));
        else if (action == "clock") {
            std::uint64_t next{};
            if (!json::decimal(get("now_ns"), next) || next < clock.now)
                return 3;
            clock.now = next;
            if (auto state = value->get("clock_state")) {
                if (state->string() == "holdover")
                    clock.state = ClockState::Holdover;
                else if (state->string() == "unsynchronized")
                    clock.state = ClockState::Unsynchronized;
                else if (state->string() == "synchronized") {
                    clock.state = ClockState::Synchronized;
                    clock.observed = next;
                } else
                    return 3;
            }
            scheduler.poll();
            browser.poll_test_tone();
        } else if (action == "disconnect")
            endpoint.disconnect();
        else if (action != "send" && action != "inspect")
            return 4;
        auto now = clock.now / 1000000ULL;
        endpoint.poll(now);
        auto input = unhex(get("hex").string());
        std::vector<std::uint8_t> output;
        for (unsigned i = 0; i < 100000; ++i) {
            bool progress = false;
            if (!input.empty()) {
                auto n = endpoint.receive(input, now);
                input.erase(input.begin(), input.begin() + static_cast<std::ptrdiff_t>(n));
                progress = n != 0;
            }
            if (!endpoint.output().empty()) {
                auto bytes = endpoint.output();
                output.insert(output.end(), bytes.begin(), bytes.end());
                endpoint.consume_output(bytes.size());
                progress = true;
            }
            if (!progress)
                break;
        }
        std::cout << "{\"hex\":\"" << hex(output)
                  << "\",\"closed\":" << (endpoint.closed() ? "true" : "false") << ",\"running\":"
                  << (service.status().state == State::Running ? "true" : "false")
                  << ",\"executions\":[";
        if (action == "inspect") {
            bool first = true;
            for (const auto& run : engine.executions) {
                if (!first)
                    std::cout << ',';
                first = false;
                std::cout << "{\"job_id\":" << json::quote(run.job.job_id) << ",\"start_ns\":\""
                          << run.start << "\",\"until_ns\":\"" << run.until << "\",\"events\":[";
                bool first_event = true;
                for (const auto& e : run.job.events) {
                    if (!first_event)
                        std::cout << ',';
                    first_event = false;
                    std::cout << "{\"offset_ns\":\"" << e.offset_ns << "\",\"duration_ns\":\""
                              << e.duration_ns << "\",\"rf_on\":" << (e.rf_on ? "true" : "false")
                              << ",\"frequency_nhz\":\"" << e.frequency_nhz.value_or(0) << "\"}";
                }
                std::cout << "]}";
            }
        }
        std::cout << "],\"fixture_contract\":\"wspq-pico-governance/"
                     "1\",\"source_revision\":\""
                  << WSPQ_PICO_REVISION << "\",\"source_files\":" << wspq_pico_encoder_inputs
                  << "}\n"
                  << std::flush;
    }
    endpoint.disconnect();
}
