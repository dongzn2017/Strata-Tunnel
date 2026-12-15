#pragma once
#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <cstdint>
#include <cerrno>
#include <ctime>
#include <fcntl.h>
#include <pthread.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
using DWORD = uint32_t;
inline unsigned long GetCurrentProcessId() { return static_cast<unsigned long>(::getpid()); }
#ifndef INFINITE
#define INFINITE 0xFFFFFFFFu
#endif
#endif
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <string>

namespace strata_tunnel {
constexpr uint32_t protocol_magic = 0x31544853, protocol_version = 9, capacity = 96 * 1024 * 1024;
constexpr size_t vision_digest_bytes = 32, max_vision_grid_bytes = 12 + 64 * (12 + vision_digest_bytes);
constexpr uint32_t max_window = 8;
constexpr uint32_t max_prefill = 2048;
constexpr DWORD frame_timeout = 120000, startup_timeout = 600000;
enum class Kind : uint32_t { activation = 1, token, finish, finished, window, verdict, begin, begun, shutdown, stopped,
                             prefill, prefilled, checkpoint, checkpointed };
struct Window {
    uint32_t remaining;
    int32_t next_prompt;
    int32_t tokens[max_window];
};
struct Verdict {
    uint32_t keep, proposals;
    int32_t picks[max_window], drafts[max_window];
};
static_assert(sizeof(Window) == 40 && sizeof(Verdict) == 72);
struct Header {
    uint32_t magic, version;
    Kind kind;
    uint32_t cut, position;
    int32_t input;
    uint32_t bytes;
};
static_assert(sizeof(Header) == 28);
inline Header frame(Kind kind, uint32_t cut, uint32_t position, int32_t input, uint32_t bytes) {
    return {protocol_magic, protocol_version, kind, cut, position, input, bytes};
}
inline void require(bool condition, const std::string& why) { if (!condition) throw std::runtime_error(why); }
inline void validate(const Header& header, size_t room) {
    require(header.magic == protocol_magic && header.version == protocol_version, "SHM protocol mismatch");
    require(header.bytes <= capacity && header.bytes <= room, "SHM frame too large");
    const bool stop = header.kind == Kind::finish || header.kind == Kind::finished;
    const bool serial = header.input >= 0 &&
        ((header.kind == Kind::activation && header.bytes > 0) || (header.kind == Kind::token && header.bytes == sizeof(int32_t)));
    const bool speculative = header.input > 0 && header.input <= static_cast<int32_t>(max_window) &&
        ((header.kind == Kind::window && header.bytes > sizeof(Window)) || (header.kind == Kind::verdict && header.bytes >= sizeof(Verdict)));
    const bool prompt = header.input > 0 && header.input <= static_cast<int32_t>(max_prefill) &&
        ((header.kind == Kind::prefill && header.bytes > static_cast<uint32_t>(header.input) * sizeof(int32_t)) ||
         (header.kind == Kind::prefilled && header.bytes <= capacity));
    const bool control = header.input == -1 &&
        ((header.kind == Kind::begin && header.bytes <= max_vision_grid_bytes) ||
         ((header.kind == Kind::begun || header.kind == Kind::checkpoint || header.kind == Kind::checkpointed) && header.bytes == 0) ||
         ((header.kind == Kind::shutdown || header.kind == Kind::stopped) && header.position == 0 && header.bytes == 0));
    require(header.cut != 0 && (stop ? header.input == -1 && header.bytes == 0 : serial || speculative || prompt || control), "Invalid SHM frame");
}
inline std::string prefix(const std::string& id) {
    require(id.size() == 32 && id.find_first_not_of("0123456789abcdefABCDEF") == std::string::npos, "Expected a 32-digit hex run ID");
#if defined(_WIN32)
    return "Local\\StrataTunnel-v" + std::to_string(protocol_version) + "-" + id;
#else
    return "/StrataTunnel-v" + std::to_string(protocol_version) + "-" + id;
#endif
}
#if defined(_WIN32)
struct Handle {
    HANDLE value = nullptr;
    Handle() = default;
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
    ~Handle() { if (value) CloseHandle(value); }
    void bind(HANDLE handle, bool fresh, const std::string& name) {
        const DWORD error = GetLastError();
        value = handle;
        require(value && !(fresh && error == ERROR_ALREADY_EXISTS), "Cannot acquire " + name + " (Win32 " + std::to_string(error) + ")");
    }
};
class Channel {
    struct Slot { Header header; alignas(64) uint8_t payload[capacity]; };
    std::string name_;
    Handle mapping_, empty_, full_;
    Slot* slot_ = nullptr;
    void wait(HANDLE event, DWORD timeout) {
        DWORD result = WaitForSingleObject(event, timeout);
        require(result == WAIT_OBJECT_0, "SHM wait failed: " + name_ + " (wait " + std::to_string(result) + ")");
    }
    void event(Handle& dest, const std::string& suffix, bool initial, bool fresh) {
        auto name = name_ + suffix;
        HANDLE handle = fresh ? CreateEventA(nullptr, FALSE, initial, name.c_str()) : OpenEventA(SYNCHRONIZE | EVENT_MODIFY_STATE, FALSE, name.c_str());
        dest.bind(handle, fresh, name);
    }
public:
    Channel(const std::string& name, bool fresh) : name_(name) {
        HANDLE handle = fresh ? CreateFileMappingA(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE, 0, sizeof(Slot), name.c_str()) : OpenFileMappingA(FILE_MAP_ALL_ACCESS, FALSE, name.c_str());
        mapping_.bind(handle, fresh, name);
        event(empty_, ".empty", true, fresh);
        event(full_, ".full", false, fresh);
        slot_ = static_cast<Slot*>(MapViewOfFile(mapping_.value, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(Slot)));
        require(slot_ != nullptr, "Cannot map " + name);
    }
    Channel(const Channel&) = delete;
    Channel& operator=(const Channel&) = delete;
    ~Channel() { if (slot_) UnmapViewOfFile(slot_); }
    void send(const Header& header, const void* data) {
        validate(header, capacity);
        require(data || !header.bytes, "Missing SHM payload");
        wait(empty_.value, frame_timeout);
        slot_->header = header;
        if (header.bytes) std::memcpy(slot_->payload, data, header.bytes);
        require(SetEvent(full_.value) != 0, "Cannot publish " + name_);
    }
    Header receive(void* dest, size_t room, DWORD timeout = frame_timeout) {
        wait(full_.value, timeout);
        const Header header = slot_->header;
        validate(header, room);
        require(dest || !header.bytes, "Missing SHM destination");
        if (header.bytes) std::memcpy(dest, slot_->payload, header.bytes);
        require(SetEvent(empty_.value) != 0, "Cannot release " + name_);
        return header;
    }
};
#else
class Channel {
    struct Slot {
        pthread_mutex_t mu;
        pthread_cond_t can_send;
        pthread_cond_t can_recv;
        uint32_t has_data;
        Header header;
        alignas(64) uint8_t payload[capacity];
    };
    std::string name_;
    bool fresh_ = false;
    int fd_ = -1;
    Slot* slot_ = nullptr;

    static timespec deadline(DWORD timeout_ms) {
        timespec ts{};
        clock_gettime(CLOCK_MONOTONIC, &ts);
        ts.tv_sec += static_cast<time_t>(timeout_ms / 1000u);
        ts.tv_nsec += static_cast<long>((timeout_ms % 1000u) * 1000000u);
        if (ts.tv_nsec >= 1000000000L) {
            ts.tv_sec += 1;
            ts.tv_nsec -= 1000000000L;
        }
        return ts;
    }

    void wait_cond(pthread_cond_t& cond, DWORD timeout) {
        if (timeout == INFINITE) {
            require(pthread_cond_wait(&cond, &slot_->mu) == 0, "SHM cond_wait failed: " + name_);
        } else {
            const timespec ts = deadline(timeout);
            const int rc = pthread_cond_timedwait(&cond, &slot_->mu, &ts);
            require(rc == 0, "SHM wait failed: " + name_ + " (errno " + std::to_string(rc) + ")");
        }
    }

public:
    Channel(const std::string& name, bool fresh) : name_(name), fresh_(fresh) {
        if (fresh) {
            fd_ = shm_open(name.c_str(), O_CREAT | O_EXCL | O_RDWR, 0600);
            require(fd_ >= 0, "Cannot create POSIX SHM " + name + " (errno " + std::to_string(errno) + ")");
            require(ftruncate(fd_, static_cast<off_t>(sizeof(Slot))) == 0, "Cannot size POSIX SHM " + name);
        } else {
            for (int attempt = 0; attempt < 200; ++attempt) {
                fd_ = shm_open(name.c_str(), O_RDWR, 0600);
                if (fd_ >= 0) break;
                usleep(50000);
            }
            require(fd_ >= 0, "Cannot open POSIX SHM " + name + " (errno " + std::to_string(errno) + ")");
        }
        void* p = mmap(nullptr, sizeof(Slot), PROT_READ | PROT_WRITE, MAP_SHARED, fd_, 0);
        require(p != MAP_FAILED, "Cannot map POSIX SHM " + name);
        slot_ = static_cast<Slot*>(p);
        if (fresh) {
            pthread_mutexattr_t ma;
            pthread_mutexattr_init(&ma);
            pthread_mutexattr_setpshared(&ma, PTHREAD_PROCESS_SHARED);
            require(pthread_mutex_init(&slot_->mu, &ma) == 0, "pthread_mutex_init failed");
            pthread_mutexattr_destroy(&ma);
            pthread_condattr_t ca;
            pthread_condattr_init(&ca);
            pthread_condattr_setpshared(&ca, PTHREAD_PROCESS_SHARED);
            pthread_condattr_setclock(&ca, CLOCK_MONOTONIC);
            require(pthread_cond_init(&slot_->can_send, &ca) == 0, "pthread_cond_init(can_send) failed");
            require(pthread_cond_init(&slot_->can_recv, &ca) == 0, "pthread_cond_init(can_recv) failed");
            pthread_condattr_destroy(&ca);
            slot_->has_data = 0;
        }
    }
    Channel(const Channel&) = delete;
    Channel& operator=(const Channel&) = delete;
    ~Channel() {
        if (slot_) munmap(slot_, sizeof(Slot));
        if (fd_ >= 0) close(fd_);
        if (fresh_) shm_unlink(name_.c_str());
    }
    void send(const Header& header, const void* data) {
        validate(header, capacity);
        require(data || !header.bytes, "Missing SHM payload");
        require(pthread_mutex_lock(&slot_->mu) == 0, "SHM lock failed");
        while (slot_->has_data != 0) wait_cond(slot_->can_send, frame_timeout);
        slot_->header = header;
        if (header.bytes) std::memcpy(slot_->payload, data, header.bytes);
        slot_->has_data = 1;
        pthread_cond_signal(&slot_->can_recv);
        pthread_mutex_unlock(&slot_->mu);
    }
    Header receive(void* dest, size_t room, DWORD timeout = frame_timeout) {
        require(pthread_mutex_lock(&slot_->mu) == 0, "SHM lock failed");
        while (slot_->has_data == 0) wait_cond(slot_->can_recv, timeout);
        const Header header = slot_->header;
        validate(header, room);
        require(dest || !header.bytes, "Missing SHM destination");
        if (header.bytes) std::memcpy(dest, slot_->payload, header.bytes);
        slot_->has_data = 0;
        pthread_cond_signal(&slot_->can_send);
        pthread_mutex_unlock(&slot_->mu);
        return header;
    }
};
#endif
inline void check_reply(const Header& request, const Header& reply) {
    const auto expected = request.kind == Kind::activation ? Kind::token :
                          request.kind == Kind::window ? Kind::verdict :
                          request.kind == Kind::prefill ? Kind::prefilled :
                          request.kind == Kind::begin ? Kind::begun :
                          request.kind == Kind::checkpoint ? Kind::checkpointed :
                          request.kind == Kind::shutdown ? Kind::stopped : Kind::finished;
    require(reply.kind == expected &&
            reply.position == request.position && reply.cut == request.cut && reply.input == request.input, "Wrong SHM reply kind, layer, position or input token");
}
}
