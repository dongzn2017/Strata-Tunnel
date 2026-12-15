#include "tcp_channel.hpp"
#include <array>
#include <charconv>
#include <cstdio>
#include <vector>

using namespace strata_tunnel;

struct Transfer {
    explicit Transfer(bool keep_open = false) : resident(keep_open), active(!keep_open) {}
    bool resident, active;
    uint32_t count = 0, cut = 0;
    uint64_t total = 0, feedback = 0;

    void check_request(const Header& request) {
        if (cut == 0) cut = request.cut;
        if (resident && !active) {
            require(request.cut == cut && (request.kind == Kind::begin || request.kind == Kind::shutdown),
                    "Expected a request boundary while the bridge is idle");
            return;
        }
        require(request.cut == cut && request.position == count &&
                (request.kind == Kind::activation || request.kind == Kind::window ||
                 (resident && (request.kind == Kind::prefill || request.kind == Kind::checkpoint)) ||
                 (request.kind == Kind::finish && count != 0)), "Unexpected bridge request");
    }

    bool record(const Header& request, const Header& response, const void* reply) {
        if (request.kind == Kind::shutdown) return false;
        if (request.kind == Kind::begin) { count = request.position; active = true; return true; }
        if (request.kind == Kind::checkpoint) return true;
        if (request.kind == Kind::finish) {
            if (!resident) return false;
            report();
            count = 0;
            total = feedback = 0;
            active = false;
            return true;
        }
        total += request.bytes;
        if (request.kind == Kind::window) {
            Verdict verdict{};
            std::memcpy(&verdict, reply, sizeof(verdict));
            require(verdict.keep > 0 && verdict.keep <= static_cast<uint32_t>(request.input), "Invalid verdict commit length");
            count += verdict.keep;
            feedback += response.bytes;
        } else if (request.kind == Kind::prefill) {
            count += static_cast<uint32_t>(request.input);
        } else {
            ++count;
        }
        return true;
    }

    int report() const {
        if (count == 0) return 0;
        std::printf("BRIDGED %u %llu\n", count, static_cast<unsigned long long>(total));
        if (feedback) std::printf("BRIDGE_FEEDBACK %llu\n", static_cast<unsigned long long>(feedback));
        std::fflush(stdout);
        return 0;
    }
};

static size_t reply_room(const Header& request) {
    return (request.kind == Kind::window || request.kind == Kind::prefill) ? capacity : sizeof(int32_t);
}

static void ready() {
    std::puts("BRIDGE_READY");
    std::fflush(stdout);
}

static int local(const std::string& id) {
    const auto base = prefix(id);
    Channel head_tx(base + "-1_TX", true), head_rx(base + "-1_RX", true);
    Channel tail_tx(base + "-2_TX", true), tail_rx(base + "-2_RX", true);
    std::vector<uint8_t> payload(capacity);
    Transfer transfer;
    ready();
    for (;;) {
        const auto request = head_tx.receive(payload.data(), payload.size(), transfer.count == 0 ? startup_timeout : frame_timeout);
        transfer.check_request(request);
        tail_rx.send(request, payload.data());
        const auto reply = tail_tx.receive(payload.data(), reply_room(request));
        check_reply(request, reply);
        head_rx.send(reply, payload.data());
        if (!transfer.record(request, reply, payload.data())) return transfer.report();
    }
}

static uint16_t port_number(const char* text, bool allow_zero) {
    const auto end = text + std::strlen(text);
    uint16_t value = 0;
    const auto result = std::from_chars(text, end, value);
    require(result.ec == std::errc{} && result.ptr == end && (allow_zero || value != 0), "Invalid TCP port");
    return value;
}

static void check_session(const TcpSocket& peer, const std::string& id) {
    std::array<char, 32> received{};
    peer.receive_bytes(received.data(), received.size());
    require(id.compare(0, id.size(), received.data(), received.size()) == 0, "TCP run ID mismatch");
}

static int tcp_listen(const std::string& id, const char* ip, uint16_t port, bool resident) {
    const auto base = prefix(id);
    Channel tail_tx(base + "-2_TX", true), tail_rx(base + "-2_RX", true);
    Winsock winsock;
    TcpSocket listener;
    const auto bound = listener.listen(ip, port);
    std::printf("BRIDGE_LISTENING %u\n", bound);
    std::fflush(stdout);
    const auto peer = listener.accept();
    peer.configure();
    check_session(peer, id);
    peer.send_bytes(id.data(), id.size());
    ready();

    Transfer transfer(resident);
    std::vector<uint8_t> payload(capacity);
    peer.receive_timeout(startup_timeout);
    for (;;) {
        if (resident) peer.receive_timeout(transfer.active ? frame_timeout : 0);
        const auto request = peer.receive_frame(payload.data(), payload.size());
        if (!resident && transfer.count == 0) peer.receive_timeout(frame_timeout);
        transfer.check_request(request);
        tail_rx.send(request, payload.data());
        const auto reply = tail_tx.receive(payload.data(), reply_room(request));
        check_reply(request, reply);
        peer.send_frame(reply, payload.data());
        if (!transfer.record(request, reply, payload.data())) return transfer.report();
    }
}

static int tcp_connect(const std::string& id, const char* ip, uint16_t port, bool resident) {
    const auto base = prefix(id);
    Channel head_tx(base + "-1_TX", true), head_rx(base + "-1_RX", true);
    Winsock winsock;
    TcpSocket peer;
    peer.connect(ip, port);
    peer.configure();
    peer.send_bytes(id.data(), id.size());
    check_session(peer, id);
    ready();

    Transfer transfer(resident);
    std::vector<uint8_t> payload(capacity);
    for (;;) {
        const DWORD wait = resident && !transfer.active ? INFINITE : transfer.count == 0 ? startup_timeout : frame_timeout;
        const auto request = head_tx.receive(payload.data(), payload.size(), wait);
        transfer.check_request(request);
        peer.send_frame(request, payload.data());
        const auto reply = peer.receive_frame(payload.data(), reply_room(request));
        check_reply(request, reply);
        head_rx.send(reply, payload.data());
        if (!transfer.record(request, reply, payload.data())) return transfer.report();
    }
}

static int check() {
#if defined(_WIN32)
    const auto name = std::string("Local\\StrataTunnel-check-") + std::to_string(GetCurrentProcessId());
#else
    const auto name = std::string("/StrataTunnel-check-") + std::to_string(getpid());
#endif
    Channel owner(name, true), peer(name, false);
    bool duplicate = false, oversized = false, stale = false;
    try { Channel other(name, true); } catch (const std::runtime_error&) { duplicate = true; }
    std::vector<uint8_t> sent(51216, 0xA5), received(sent.size());
    const auto request = frame(Kind::activation, 24, 3, 19, static_cast<uint32_t>(sent.size()));
    try { owner.send(frame(Kind::activation, 24, 3, 19, capacity + 1), sent.data()); } catch (const std::runtime_error&) { oversized = true; }
    try { check_reply(request, frame(Kind::token, 24, 2, 19, 4)); } catch (const std::runtime_error&) { stale = true; }
    owner.send(request, sent.data());
    const auto reply = peer.receive(received.data(), received.size(), 1000);
    require(duplicate && oversized && stale && reply.position == 3 && reply.bytes == sent.size() && sent == received, "SHM protocol check failed");

    sent.assign(6 * (51216 + 20480) + sizeof(Window), 0x5A);
    received.resize(sent.size());
    const auto window = frame(Kind::window, 24, 0, 6, static_cast<uint32_t>(sent.size()));
    owner.send(window, sent.data());
    const auto batch = peer.receive(received.data(), received.size(), 1000);
    Transfer transfer;
    transfer.check_request(batch);
    const Verdict verdict{2, 0, {}, {}};
    peer.send(frame(Kind::verdict, 24, 0, 6, sizeof(Verdict)), &verdict);
    Verdict accepted{};
    const auto response = owner.receive(&accepted, sizeof(accepted), 1000);
    check_reply(window, response);
    transfer.record(batch, response, &accepted);
    transfer.check_request(frame(Kind::finish, 24, 2, -1, 0));
    require(sent == received && transfer.count == 2 && transfer.total == sent.size(), "SHM speculative protocol check failed");

    Transfer resident(true);
    const auto begin = frame(Kind::begin, 24, 0, -1, 0);
    const auto begun = frame(Kind::begun, begin.cut, 0, -1, 0);
    resident.check_request(begin);
    check_reply(begin, begun);
    resident.record(begin, begun, nullptr);

    sent.assign(max_prefill * 40964, 0x3C);
    received.resize(sent.size());
    const auto prompt = frame(Kind::prefill, begin.cut, 0, max_prefill, static_cast<uint32_t>(sent.size()));
    owner.send(prompt, sent.data());
    const auto chunk = peer.receive(received.data(), received.size(), 1000);
    resident.check_request(chunk);
    peer.send(frame(Kind::prefilled, chunk.cut, chunk.position, chunk.input, 0), nullptr);
    const auto prefilled = owner.receive(nullptr, 0, 1000);
    check_reply(prompt, prefilled);
    resident.record(chunk, prefilled, nullptr);
    resident.check_request(frame(Kind::activation, chunk.cut, max_prefill, 19, 51216));
    require(sent == received && resident.count == max_prefill && resident.total == sent.size(), "SHM prompt protocol check failed");
    return 0;
}

int main(int argc, char** argv) try {
    if (argc == 2 && std::string(argv[1]) == "check") return check();
    if (argc == 3 && std::string(argv[1]) == "local") return local(argv[2]);
    if (argc == 4 || argc == 5) {
        const char* ip = argc == 5 ? argv[4] : "127.0.0.1";
        const std::string operation = argv[1];
        if (operation == "tcp-listen" || operation == "tcp-listen-resident")
            return tcp_listen(argv[2], ip, port_number(argv[3], true), operation == "tcp-listen-resident");
        if (operation == "tcp-connect" || operation == "tcp-connect-resident")
            return tcp_connect(argv[2], ip, port_number(argv[3], false), operation == "tcp-connect-resident");
    }
    throw std::runtime_error("Usage: strata_bridge local RUN_ID | tcp-listen RUN_ID PORT [IPV4] | tcp-connect RUN_ID PORT [IPV4] | check");
} catch (const std::exception& error) { std::fprintf(stderr, "%s\n", error.what()); return 1; }
