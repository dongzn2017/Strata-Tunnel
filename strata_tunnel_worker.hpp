#pragma once
#include "shm_channel.hpp"
#include <cuda_runtime_api.h>
#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <functional>
#include <iostream>
#include <sstream>
#include <vector>

namespace strata_tunnel {
inline uint32_t number(const std::string& text) {
    uint32_t result = 0;
    const auto end = text.data() + text.size();
    const auto parsed = std::from_chars(text.data(), end, result);
    require(parsed.ec == std::errc{} && parsed.ptr == end, "Expected a nonnegative integer: " + text);
    return result;
}
inline std::string setting(const char* key) {
    const char* value = std::getenv(key);
    require(value && *value, std::string("Missing ") + key);
    return value;
}
inline std::vector<int> draft_taps(int layers) {
    std::vector<int> taps;
    std::istringstream input(setting("STRATA_TUNNEL_DRAFT_TAPS"));
    for (std::string item; std::getline(input, item, ',');) {
        const auto layer = number(item);
        require(layer < static_cast<uint32_t>(layers - 1) && (taps.empty() || layer > static_cast<uint32_t>(taps.back())),
                "DFlash2 taps must be strictly increasing, within the target layers");
        taps.push_back(static_cast<int>(layer));
    }
    require(!taps.empty(), "Empty DFlash2 tap list");
    return taps;
}

struct LayerSpan { int begin, end; };
struct VisionKey {
    uint32_t start, nx, ny;
    std::array<char, vision_digest_bytes> digest;
    bool operator==(const VisionKey&) const = default;
};
static_assert(sizeof(VisionKey) == 12 + vision_digest_bytes);

inline std::vector<VisionKey> resident_vision_keys(const std::string& grid, size_t prompt_size = 0) {
    if (grid.empty()) return {};
    uint32_t header[3]{};
    require(grid.size() >= sizeof header, "Missing resident vision grid header");
    std::memcpy(header, grid.data(), sizeof header);
    require(header[0] == 0x324c5056 && header[2] > 0 && header[2] <= 64 &&
            grid.size() == sizeof header + sizeof(VisionKey) * header[2] &&
            (!prompt_size || header[1] == prompt_size), "Invalid resident vision grid metadata");
    std::vector<VisionKey> keys(header[2]);
    std::memcpy(keys.data(), grid.data() + sizeof header, keys.size() * sizeof(VisionKey));
    return keys;
}

struct PrefillBatch {
    uint32_t capacity = 0, residual_floats = 0;
    std::function<void(const int64_t*, uint32_t, uint32_t, float*)> run;
    size_t floats(uint32_t rows) const { return size_t(rows) * (1 + residual_floats); }
    size_t bytes(uint32_t rows) const { return floats(rows) * sizeof(float); }
};
struct AdaptHooks {
    std::function<void()> on_peer_wait;
    std::function<void()> settle;
    std::function<void()> reset_stats;
    std::function<void()> report_stats;
    void peer_wait() const { if (on_peer_wait) on_peer_wait(); }
    void flush() const { if (settle) settle(); }
    void reset() const { if (reset_stats) reset_stats(); }
    void report() const { if (report_stats) report_stats(); }
};
inline LayerSpan owned_layers(const char* role, int layers) {
    const uint32_t cut = number(setting("STRATA_TUNNEL_CUT"));
    const bool head = std::strcmp(role, "head") == 0;
    require((head || std::strcmp(role, "tail") == 0) && cut >= 2 && cut < static_cast<uint32_t>(layers), "Invalid SHM layer range");
    return head ? LayerSpan{0, static_cast<int>(cut)} : LayerSpan{static_cast<int>(cut), layers};
}

class VisionPrompt {
    static constexpr int32_t image_pad = 248056;
    std::vector<int32_t> image_rows_;
    std::vector<float> embeddings_;
    std::vector<const float*> prefill_rows_;
    size_t width_ = 0;

public:
    void load(const char* grid_path, const char* embeddings_path, size_t width, std::vector<int32_t>& rope) {
        std::ifstream grids(grid_path, std::ios::binary);
        load(grids, embeddings_path, width, rope);
    }

    void load(std::istream& grids, const char* embeddings_path, size_t width, std::vector<int32_t>& rope) {
        embeddings_.clear();
        prefill_rows_.clear();
        uint32_t header[3]{};
        require(grids.read(reinterpret_cast<char*>(header), sizeof header) &&
                (header[0] == 0x314c5056 || header[0] == 0x324c5056) &&
                header[1] > 0 && header[1] < rope.size() / 3 && header[2] > 0 && header[2] <= 64,
                "Invalid tunnel vision grid header");
        width_ = width;
        image_rows_.assign(header[1], -1);
        std::ifstream embeddings;
        if (embeddings_path) {
            embeddings.open(embeddings_path, std::ios::binary);
            require(embeddings.good(), "Cannot open the tunnel vision embeddings");
        }
        size_t cell = 0, row = 0;
        int32_t position = 0;
        for (uint32_t i = 0; i < header[2]; ++i) {
            uint32_t grid[3]{};
            require(static_cast<bool>(grids.read(reinterpret_cast<char*>(grid), sizeof grid)), "Truncated tunnel vision grid");
            if (header[0] == 0x324c5056) {
                char digest[vision_digest_bytes];
                require(static_cast<bool>(grids.read(digest, sizeof digest)), "Truncated resident vision fingerprint");
            }
            const uint64_t rows = static_cast<uint64_t>(grid[1]) * grid[2];
            require(grid[0] >= cell && rows > 0 && rows <= 16384 && grid[0] + rows < header[1],
                    "Invalid tunnel vision grid range");
            for (; cell < grid[0]; ++cell, ++position)
                rope[cell * 3] = rope[cell * 3 + 1] = rope[cell * 3 + 2] = position;
            if (embeddings_path) {
                uint32_t image[5]{};
                require(embeddings.read(reinterpret_cast<char*>(image), sizeof image) && image[0] == 0x31455653 &&
                        image[1] == rows && image[2] == grid[1] && image[3] == grid[2] && image[4] == width,
                        "Vision embeddings do not match the tunnel grid");
                embeddings_.resize((row + rows) * width);
                require(static_cast<bool>(embeddings.read(reinterpret_cast<char*>(embeddings_.data() + row * width),
                                                          rows * width * sizeof(float))), "Truncated tunnel vision embeddings");
            }
            for (size_t j = 0; j < rows; ++j, ++cell, ++row) {
                image_rows_[cell] = static_cast<int32_t>(row);
                rope[cell * 3] = position;
                rope[cell * 3 + 1] = position + static_cast<int32_t>(j / grid[1]);
                rope[cell * 3 + 2] = position + static_cast<int32_t>(j % grid[1]);
            }
            position += static_cast<int32_t>(std::max(grid[1], grid[2]));
        }
        require(grids.peek() == EOF && (!embeddings_path || embeddings.peek() == EOF), "Unexpected data after tunnel vision records");
        for (; cell < rope.size() / 3; ++cell, ++position)
            rope[cell * 3] = rope[cell * 3 + 1] = rope[cell * 3 + 2] = position;
        if (embeddings_path) {
            prefill_rows_.resize(image_rows_.size());
            for (size_t i = 0; i < image_rows_.size(); ++i) {
                const auto image = image_rows_[i];
                prefill_rows_[i] = image < 0 ? nullptr : embeddings_.data() + static_cast<size_t>(image) * width_;
            }
        }
    }

    const float* const* prefill_rows() const { return prefill_rows_.empty() ? nullptr : prefill_rows_.data(); }

    const float* embedding(uint32_t position, int32_t token) const {
        const int32_t row = position < image_rows_.size() ? image_rows_[position] : -1;
        require((row >= 0) == (token == image_pad), "Image token does not match the tunnel vision grid");
        return row >= 0 && !embeddings_.empty() ? embeddings_.data() + static_cast<size_t>(row) * width_ : nullptr;
    }
};

class Worker {
    static bool is_head(const std::string& role) {
        require(role == "head" || role == "tail", "Invalid SHM worker role");
        return role == "head";
    }
    const bool head_;
    const uint32_t cut_, layers_, bytes_, context_, vocab_;
    const uint32_t width_;
    Channel tx_, rx_;
    std::vector<uint8_t> seen_;
    bool outside_ = false;
    float *host_ = nullptr, *device_ = nullptr;
    uint32_t steps_ = 0;
    uint32_t prefill_rows_ = 0, prefill_frames_ = 0;
    uint64_t prefill_bytes_ = 0;
    uint64_t prefill_compute_us_ = 0;
    uint64_t peer_wait_us_ = 0;
    uint32_t resident_reused_ = 0, resident_verified_ = 0;
    uint64_t resident_window_bytes_ = 0;
    std::vector<int32_t> live_;
    std::vector<uint32_t> checkpoints_;
    std::vector<VisionKey> live_images_;

    uint32_t matching_images(const std::vector<VisionKey>& images, uint32_t limit) const {
        const auto miss = std::mismatch(live_images_.begin(), live_images_.end(), images.begin(), images.end());
        if (miss.first != live_images_.end()) limit = std::min(limit, miss.first->start);
        if (miss.second != images.end()) limit = std::min(limit, miss.second->start);
        return limit;
    }

    uint32_t reusable(const std::vector<int32_t>& prompt, const std::vector<VisionKey>& images) const {
        const auto end = std::mismatch(live_.begin(), live_.end(), prompt.begin(), prompt.end() - 1).first;
        const auto matched = matching_images(images, static_cast<uint32_t>(end - live_.begin()));
        if (matched == live_.size()) return matched;
        for (auto p = checkpoints_.rbegin(); p != checkpoints_.rend(); ++p)
            if (*p <= matched) return *p;
        return 0;
    }

    template<class Save> void save_checkpoint(Save& save) {
        require(steps_ > 0 && steps_ == live_.size(), "Invalid checkpoint boundary");
        save(live_);
        if (checkpoints_.empty() || checkpoints_.back() != steps_) checkpoints_.push_back(steps_);
        if (checkpoints_.size() > 2) checkpoints_.erase(checkpoints_.begin());
    }

    template<class Prepare> void begin_resident(Prepare& prepare, const std::string& grid,
                                                 const char* embeddings, uint32_t resume,
                                                 std::vector<VisionKey> images) {
        const bool restore = resume != 0 && resume != live_.size();
        require(matching_images(images, resume) == resume && (resume == 0 || resume == live_.size() ||
                    std::find(checkpoints_.begin(), checkpoints_.end(), resume) != checkpoints_.end()),
                "The two workers disagree about the cached prefix");
        prepare(grid, embeddings, resume, restore);
        live_images_ = std::move(images);
        live_.resize(resume);
        while (!checkpoints_.empty() && checkpoints_.back() > resume) checkpoints_.pop_back();
        steps_ = resident_reused_ = resume;
    }

    void record_prefill(uint32_t rows, uint32_t bytes) {
        steps_ += rows;
        prefill_rows_ += rows;
        prefill_bytes_ += bytes;
        ++prefill_frames_;
    }

    void verify_layers() const {
        require(!outside_ && std::count(seen_.begin(), seen_.end(), uint8_t{1}) == end() - begin(), "Expert callbacks did not cover exactly this worker's layers");
    }
    struct StopPolicy {
        uint32_t budget = 0;
        int32_t close_think = -1;
        std::vector<int32_t> eos;
    };
    std::vector<int32_t> read_ids(const std::string& ids) const {
        std::vector<int32_t> tokens;
        for (size_t start = 0;;) {
            const size_t comma = ids.find(',', start);
            const auto token = number(ids.substr(start, comma - start));
            require(token < vocab_ && tokens.size() < context_, "Invalid token or list length");
            tokens.push_back(static_cast<int32_t>(token));
            if (comma == std::string::npos) return tokens;
            start = comma + 1;
        }
    }
    std::vector<int32_t> read_prompt(uint32_t& generate, StopPolicy* stop = nullptr, const std::string* command = nullptr) const {
        std::string line, verb, count, sampling, ids;
        if (command) line = *command;
        else require(static_cast<bool>(std::getline(std::cin, line)), "Missing SHM generation request");
        std::istringstream input(line);
        require((input >> verb >> count >> sampling >> ids) && verb == "GEN" && sampling == "temperature=0",
                "Expected GEN <length> temperature=0 [hold=N:ID] [eos=ID,...] <id,id,...>");
        generate = number(count);
        if (stop && ids.compare(0, 5, "hold=") == 0) {
            const auto colon = ids.find(':', 5);
            require(colon != std::string::npos, "Expected hold=N:ID");
            stop->budget = number(ids.substr(5, colon - 5));
            const auto token = number(ids.substr(colon + 1));
            require(stop->budget > 0 && stop->budget < generate && token < vocab_, "Invalid thinking budget or closing token");
            stop->close_think = static_cast<int32_t>(token);
            require(static_cast<bool>(input >> ids), "Missing prompt after hold");
        }
        if (stop && ids.compare(0, 4, "eos=") == 0) {
            stop->eos = read_ids(ids.substr(4));
            require(static_cast<bool>(input >> ids), "Missing prompt after eos");
        }
        std::string extra;
        require(!(input >> extra), "Unexpected fields after the prompt");
        auto prompt = read_ids(ids);
        require(generate > 0 && generate <= context_ - prompt.size() + 1, "Request exceeds the worker context");
        return prompt;
    }
    void finish_head() {
        verify_layers();
        const auto finish = frame(Kind::finish, cut_, steps_, -1, 0);
        tx_.send(finish, nullptr);
        check_reply(finish, rx_.receive(nullptr, 0));
    }
    void finish_tail() {
        require(steps_ > 0, "Empty worker session");
        verify_layers();
        tx_.send(frame(Kind::finished, cut_, steps_, -1, 0), nullptr);
    }
    bool valid_id(int32_t id) const { return id >= 0 && static_cast<uint32_t>(id) < vocab_; }
    template<class Step> void lead(Step& step, const AdaptHooks& adapt = {}, const std::string* command = nullptr) {
        uint32_t generate = 0;
        StopPolicy stop;
        const auto prompt = read_prompt(generate, &stop, command);
        int32_t picked = -1;
        uint32_t generated = 0, thought = 0;
        bool thinking = stop.budget != 0, forced = false, eos = false;
        const auto positions = prompt.size() + generate - 1;
        for (; steps_ < positions; ++steps_) {
            const int32_t token = steps_ < prompt.size() ? prompt[steps_] : picked;
            step(token, steps_);
            const auto request = frame(Kind::activation, cut_, steps_, token, bytes_);
            tx_.send(request, host_);
            if (steps_ + 1 >= prompt.size()) adapt.peer_wait();
            check_reply(request, rx_.receive(&picked, sizeof(picked)));
            adapt.flush();
            require(picked >= 0 && static_cast<uint32_t>(picked) < vocab_, "Tail returned an invalid token ID");
            if (steps_ + 1 < prompt.size()) continue;
            if (thinking && thought == stop.budget && picked != stop.close_think) {
                picked = stop.close_think;
                forced = true;
            }
            eos = std::find(stop.eos.begin(), stop.eos.end(), picked) != stop.eos.end();
            if (thinking) {
                thinking = picked != stop.close_think && !eos;
                if (thinking) ++thought;
            }
            ++generated;
            std::printf("T %d\n", picked);
            std::fflush(stdout);
            if (eos) { ++steps_; break; }
        }
        adapt.flush();
        if (stop.budget || !stop.eos.empty())
            std::printf("SHM_GENERATION %u %u %u %s\n", generated, thought, unsigned(forced), eos ? "eos" : "length");
        finish_head();
    }
    template<class Step> void follow(Step& step, const AdaptHooks& adapt = {}, const PrefillBatch* prefill = nullptr) {
        std::vector<float> payload;
        if (prefill) payload.resize(std::max<size_t>(prefill->floats(prefill->capacity), bytes_ / sizeof(float)));
        float* incoming = prefill ? payload.data() : host_;
        const size_t room = prefill ? payload.size() * sizeof(float) : bytes_;
        for (;;) {
            const auto request = rx_.receive(incoming, room, steps_ == 0 ? startup_timeout : frame_timeout);
            adapt.flush();
            require(request.cut == cut_ && request.position == steps_, "Received a different layer boundary or a noncontiguous position");
            if (request.kind == Kind::finish) {
                finish_tail();
                break;
            }
            if (request.kind == Kind::prefill) {
                const auto rows = static_cast<uint32_t>(request.input);
                require(prefill && rows <= prefill->capacity && rows < context_ - steps_ &&
                        request.bytes == prefill->bytes(rows), "Invalid batched prompt transfer");
                int64_t tokens[max_prefill];
                for (uint32_t i = 0; i < rows; ++i) {
                    int32_t token;
                    std::memcpy(&token, payload.data() + i, sizeof(token));
                    require(valid_id(token), "Invalid token in batched prompt transfer");
                    tokens[i] = token;
                }
                prefill->run(tokens, rows, steps_, payload.data() + rows);
                tx_.send(frame(Kind::prefilled, cut_, steps_, rows, 0), nullptr);
                record_prefill(rows, request.bytes);
                continue;
            }
            require(request.kind == Kind::activation && request.bytes == bytes_ && steps_ < context_ && static_cast<uint32_t>(request.input) < vocab_, "Wrong activation size, token or context");
            if (prefill) std::memcpy(host_, incoming, bytes_);
            const int32_t picked = step(request.input, steps_);
            require(picked >= 0 && static_cast<uint32_t>(picked) < vocab_, "Invalid argmax in the tail stage");
            tx_.send(frame(Kind::token, cut_, steps_, request.input, sizeof(picked)), &picked);
            adapt.peer_wait();
            ++steps_;
        }
    }
    static uint32_t payload_bytes(size_t prefix, uint32_t rows, size_t row_bytes) {
        const size_t size = prefix + rows * row_bytes;
        require(size <= capacity, "Speculative window exceeds bridge capacity");
        return static_cast<uint32_t>(size);
    }
    void check_verdict(const Window& window, uint32_t rows, const Verdict& verdict) const {
        const uint32_t draft_room = window.remaining > verdict.keep ? window.remaining - verdict.keep - 1 : 0;
        require(verdict.keep > 0 && verdict.keep <= rows && verdict.proposals < width_ &&
                verdict.proposals <= draft_room,
                "Invalid DFlash2 verdict size");
        for (uint32_t i = 0; i < verdict.keep; ++i)
            require(valid_id(verdict.picks[i]) && (i + 1 == verdict.keep || verdict.picks[i] == window.tokens[i + 1]),
                    "Invalid target token in DFlash2 verdict");
        if (verdict.keep < rows) require(verdict.picks[verdict.keep - 1] != window.tokens[verdict.keep], "DFlash2 verdict discarded a matching token");
        for (uint32_t i = 0; i < verdict.proposals; ++i) require(valid_id(verdict.drafts[i]), "Invalid DFlash2 proposal");
    }
    struct SpecStats {
        uint32_t windows = 0, proposed = 0, accepted = 0;
        uint64_t bytes = 0, feedback = 0;
        void add(uint32_t rows, uint32_t keep, uint32_t sent, uint32_t returned) {
            ++windows;
            proposed += rows - 1;
            accepted += keep - 1;
            bytes += sent;
            feedback += returned;
        }
    };
    template<class Source, class Verify, class Commit, class Draft, class Feedback>
    void speculative(const Source& source, size_t feedback_bytes, Verify verify, Commit commit, Draft draft, Feedback feedback,
                     std::vector<uint64_t>& read_bytes, SpecStats& stats, const AdaptHooks& adapt = {}) {
        std::vector<uint8_t> payload(payload_bytes(sizeof(Window), width_, bytes_));
        std::vector<uint8_t> reply(payload_bytes(sizeof(Verdict), width_, feedback_bytes));
        uint32_t remaining = 0;
        const auto prompt = head_ ? read_prompt(remaining) : std::vector<int32_t>{};
        Verdict previous{};
        for (;;) {
            Header request{};
            Window window{};
            if (head_) {
                if (steps_ >= prompt.size() && remaining == 0) { adapt.flush(); finish_head(); break; }
                uint32_t rows = 1;
                if (steps_ < prompt.size()) {
                    window.tokens[0] = prompt[steps_];
                    if (steps_ + 1 == prompt.size()) window.remaining = remaining;
                    else window.next_prompt = prompt[steps_ + 1];
                } else {
                    window.remaining = remaining;
                    rows = std::min({1 + previous.proposals, remaining, width_});
                    window.tokens[0] = previous.picks[previous.keep - 1];
                    std::copy_n(previous.drafts, rows - 1, window.tokens + 1);
                }
                request = frame(Kind::window, cut_, steps_, static_cast<int32_t>(rows), payload_bytes(sizeof(Window), rows, bytes_));
            } else {
                request = rx_.receive(payload.data(), payload.size(), steps_ == 0 ? startup_timeout : frame_timeout);
                adapt.flush();
                require(request.cut == cut_ && request.position == steps_, "Noncontiguous DFlash2 position or wrong layer boundary");
                if (request.kind == Kind::finish) { finish_tail(); break; }
                require(request.kind == Kind::window, "Expected a DFlash2 window");
                std::memcpy(&window, payload.data(), sizeof(window));
            }
            const auto rows = static_cast<uint32_t>(request.input);
            require(rows <= width_ && rows <= context_ - steps_ && request.bytes == payload_bytes(sizeof(Window), rows, bytes_) &&
                    (window.remaining == 0 ? rows == 1 && valid_id(window.next_prompt) :
                     rows <= window.remaining && window.remaining <= context_ - steps_),
                    "Invalid speculative window bounds");
            for (uint32_t i = 0; i < rows; ++i) require(valid_id(window.tokens[i]), "Invalid token in a DFlash2 window");
            auto* activation = payload.data() + sizeof(Window);
            auto* returned_state = reply.data() + sizeof(Verdict);
            if (!head_) std::memcpy(host_, activation, rows * bytes_);
            Verdict verdict{};
            const auto before = source.file_read_bytes();
            verify(window.tokens, rows, steps_, verdict.picks);
            uint32_t returned_bytes = 0;
            if (head_) {
                std::memcpy(payload.data(), &window, sizeof(window));
                std::memcpy(activation, host_, rows * bytes_);
                tx_.send(request, payload.data());
                if (window.remaining != 0) adapt.peer_wait();
                const auto response = rx_.receive(reply.data(), reply.size());
                check_reply(request, response);
                std::memcpy(&verdict, reply.data(), sizeof(verdict));
                check_verdict(window, rows, verdict);
                returned_bytes = payload_bytes(sizeof(Verdict), verdict.keep, feedback_bytes);
                require(verdict.proposals == 0 && response.bytes == returned_bytes, "Wrong verifier feedback payload");
                commit(verdict.keep);
                draft(window, rows, steps_, returned_state, verdict);
                adapt.flush();
                check_verdict(window, rows, verdict);
                if (window.remaining != 0) {
                    for (uint32_t i = 0; i < verdict.keep; ++i) std::printf("T %d\n", verdict.picks[i]);
                    std::fflush(stdout);
                    remaining -= verdict.keep;
                }
                previous = verdict;
            } else {
                verdict.keep = 1;
                while (verdict.keep < rows && verdict.picks[verdict.keep - 1] == window.tokens[verdict.keep]) ++verdict.keep;
                commit(verdict.keep);
                check_verdict(window, rows, verdict);
                feedback(returned_state, verdict.keep);
                std::memcpy(reply.data(), &verdict, sizeof(verdict));
                returned_bytes = payload_bytes(sizeof(Verdict), verdict.keep, feedback_bytes);
                tx_.send(frame(Kind::verdict, cut_, steps_, request.input, returned_bytes), reply.data());
                if (window.remaining != 0) adapt.peer_wait();
            }
            read_bytes.push_back(source.file_read_bytes() - before);
            read_bytes.insert(read_bytes.end(), verdict.keep - 1, 0);
            stats.add(rows, verdict.keep, request.bytes, returned_bytes);
            steps_ += verdict.keep;
        }
    }
public:
    Worker(const char* role, uint32_t layers, size_t bytes, uint32_t context, uint32_t vocab, uint32_t width = 1)
        : head_(is_head(role)), cut_(number(setting("STRATA_TUNNEL_CUT"))), layers_(layers), bytes_(static_cast<uint32_t>(bytes)), context_(context), vocab_(vocab),
          width_(width),
          tx_(prefix(setting("STRATA_TUNNEL_RUN")) + (head_ ? "-1_TX" : "-2_TX"), false),
          rx_(prefix(setting("STRATA_TUNNEL_RUN")) + (head_ ? "-1_RX" : "-2_RX"), false), seen_(layers, 0) {
        require(cut_ >= 2 && cut_ < layers && width > 0 && width <= max_window && bytes > 0 && width * bytes <= capacity,
                "Unsupported layer boundary or activation size");
        const auto alloc = cudaHostAlloc(reinterpret_cast<void**>(&host_), width * bytes, cudaHostAllocMapped | cudaHostAllocPortable);
        require(alloc == cudaSuccess, std::string("CUDA pinned SHM staging: ") + cudaGetErrorString(alloc));
        const auto map = cudaHostGetDevicePointer(reinterpret_cast<void**>(&device_), host_, 0);
        if (map != cudaSuccess) { cudaFreeHost(host_); throw std::runtime_error(cudaGetErrorString(map)); }
    }
    ~Worker() { if (host_) cudaFreeHost(host_); }
    uint32_t begin() const { return head_ ? 0 : cut_; }
    uint32_t end() const { return head_ ? cut_ : layers_; }
    float* incoming() const { return head_ ? nullptr : device_; }
    float* outgoing() const { return head_ ? device_ : nullptr; }
    void observe(int64_t layer) {
        if (layer < begin() || layer >= end()) outside_ = true;
        else seen_[static_cast<size_t>(layer)] = 1;
    }
    template<class Cache, class Source> void announce(const Cache& cache, const Source& source, int64_t experts) {
        const char* role = head_ ? "head" : "tail";
        uint32_t gpu[2]{}, ram[2]{};
        for (uint32_t layer = 0; layer < layers_; ++layer) {
            const bool foreign = layer < begin() || layer >= end();
            for (int64_t expert = 0; expert < experts; ++expert) {
                gpu[foreign] += cache.slot_of(layer, expert) >= 0;
                ram[foreign] += source.has_resident(layer, expert);
            }
        }
        std::printf("SHM_CACHE %u %u %u %u %llu\n", gpu[0], gpu[1], ram[0], ram[1], static_cast<unsigned long long>(source.resident_bytes()));
        size_t free_bytes = 0, total_bytes = 0;
        if (cudaMemGetInfo(&free_bytes, &total_bytes) == cudaSuccess)
            std::printf("SHM_VRAM %zu %zu\n", free_bytes, total_bytes);
        std::printf("SHM_READY %s %lu %u %u %u\n", role, GetCurrentProcessId(), begin(), end(), bytes_); std::fflush(stdout);
    }
    void report(const std::vector<uint64_t>& read_bytes) const {
        const char* role = head_ ? "head" : "tail";
        if (prefill_frames_ > 0) {
            std::printf("SHM_PREFILL_DONE %u %u %llu\n", prefill_frames_, prefill_rows_, static_cast<unsigned long long>(prefill_bytes_));
            std::printf("SHM_PREFILL_COMPUTE_US %llu\n", static_cast<unsigned long long>(prefill_compute_us_));
        }
        std::printf("SHM_FILE_BYTES");
        for (const uint64_t bytes : read_bytes) std::printf(" %llu", static_cast<unsigned long long>(bytes));
        std::printf("\n");
        std::printf("SHM_DONE %s %lu %u %u %u %u %llu\n", role, GetCurrentProcessId(), begin(), end(),
                    static_cast<unsigned>(std::count(seen_.begin(), seen_.end(), uint8_t{1})), steps_,
                    static_cast<unsigned long long>(steps_ - resident_reused_ - prefill_rows_ - resident_verified_) * bytes_ + prefill_bytes_ + resident_window_bytes_);
        std::fflush(stdout);
    }
    template<class Cache, class Source, class Session> int run_session(const Cache& cache, const Source& source, int64_t experts, Session session) {
        announce(cache, source, experts);
        std::vector<uint64_t> read_bytes;
        read_bytes.reserve(context_);
        session(read_bytes);
        report(read_bytes);
        return 0;
    }
    struct ResidentDraft {
        size_t feedback_bytes;
        std::function<void(const int32_t*, int, uint32_t, int32_t*)> verify;
        std::function<void(int)> commit;
        std::function<void(const Window&, int, uint32_t, const void*, Verdict&)> draft;
        std::function<void(void*, int)> feedback;
        uint32_t prefill_tap_cap = 0;
        size_t head_tap_bytes = 0;
        std::function<uint32_t(void*)> take_prefill_taps;
        std::function<void(const int32_t*, uint32_t, uint32_t, const void*, const void*)> ingest_prefill_taps;
    };

    template<class Cache, class Source, class Prepare, class Save, class Step>
    int run_resident(const Cache& cache, const Source& source, int64_t experts, Prepare prepare, Save save,
                     Step step, const PrefillBatch& prefill, const ResidentDraft* drafter = nullptr,
                     const AdaptHooks& adapt = {}) {
        announce(cache, source, experts);
        std::vector<uint64_t> read_bytes;
        read_bytes.reserve(context_);
        const auto measured = [&](int32_t input, uint32_t position) {
            const auto before = source.file_read_bytes();
            const int32_t picked = step(input, position);
            read_bytes.push_back(source.file_read_bytes() - before);
            return picked;
        };
        require(prefill.capacity <= max_prefill && prefill.bytes(prefill.capacity) <= capacity,
                "Invalid tunnel prompt batch size");
        const auto prefill_chunk = [&](const int64_t* tokens, uint32_t rows, uint32_t pos, float* residual) {
            const auto before = source.file_read_bytes();
            const auto started = std::chrono::steady_clock::now();
            prefill.run(tokens, rows, pos, residual);
            prefill_compute_us_ += std::chrono::duration_cast<std::chrono::microseconds>(
                std::chrono::steady_clock::now() - started).count();
            read_bytes.resize(read_bytes.size() + rows, 0);
            read_bytes.back() = source.file_read_bytes() - before;
        };
        const auto window_capacity = drafter ? payload_bytes(sizeof(Window), width_, bytes_) : bytes_;
        std::vector<uint8_t> window_buf(window_capacity);
        std::vector<uint8_t> reply(drafter ? payload_bytes(sizeof(Verdict), width_, drafter->feedback_bytes) : 0);
        const uint32_t pf_tap_cap = drafter ? drafter->prefill_tap_cap : 0;
        std::vector<uint8_t> current_head_taps(head_ && pf_tap_cap && drafter->head_tap_bytes ? pf_tap_cap * drafter->head_tap_bytes : 0);
        std::vector<uint8_t> pending_head_taps(current_head_taps.size());
        std::vector<uint8_t> prefill_tap_reply(pf_tap_cap && drafter->feedback_bytes ? pf_tap_cap * drafter->feedback_bytes : 0);
        std::vector<float> handoff(head_ ? prefill.floats(prefill.capacity) : 0);
        std::vector<float> tail_buffer(head_ ? 0 : std::max(prefill.floats(prefill.capacity),
                                                          (window_buf.size() + sizeof(float) - 1) / sizeof(float)));
        for (;;) {
            adapt.flush();
            adapt.reset();
            steps_ = resident_reused_ = resident_verified_ = 0;
            prefill_frames_ = prefill_rows_ = 0;
            prefill_bytes_ = prefill_compute_us_ = peer_wait_us_ = resident_window_bytes_ = 0;
            outside_ = false;
            std::fill(seen_.begin(), seen_.end(), 0);
            read_bytes.clear();
            SpecStats stats;
            if (head_) {
                std::string command;
                if (!std::getline(std::cin, command) || command == "QUIT") {
                    adapt.flush();
                    const auto stop = frame(Kind::shutdown, cut_, 0, -1, 0);
                    tx_.send(stop, nullptr);
                    check_reply(stop, rx_.receive(nullptr, 0));
                    return 0;
                }
                const auto first = command.find('\t');
                const auto second = first == std::string::npos ? first : command.find('\t', first + 1);
                require(second != std::string::npos, "Expected a grid, embeddings and GEN command");
                const auto grid_file = command.substr(0, first);
                const auto embeddings = command.substr(first + 1, second - first - 1);
                const auto generation = command.substr(second + 1);
                require(grid_file.empty() == embeddings.empty(), "Vision needs both a grid and embeddings");
                std::string grid;
                if (!grid_file.empty()) {
                    std::ifstream file(grid_file, std::ios::binary);
                    char raw[max_vision_grid_bytes + 1]{};
                    file.read(raw, sizeof raw);
                    const auto size = file.gcount();
                    require(size > 0 && size <= max_vision_grid_bytes && file.eof(), "Invalid resident vision grid file");
                    grid.assign(raw, static_cast<size_t>(size));
                }
                StopPolicy policy;
                uint32_t limit = 0;
                const auto prompt = read_prompt(limit, &policy, &generation);
                auto images = resident_vision_keys(grid, prompt.size());
                const auto resume = reusable(prompt, images);
                begin_resident(prepare, grid, embeddings.empty() ? nullptr : embeddings.c_str(), resume, std::move(images));
                const auto begin = frame(Kind::begin, cut_, steps_, -1, static_cast<uint32_t>(grid.size()));
                tx_.send(begin, grid.data());
                check_reply(begin, rx_.receive(nullptr, 0));
                std::printf("SHM_REQUEST\nSHM_REUSED %u\n", resident_reused_);
                std::fflush(stdout);
                if (prefill.capacity) {
                    int64_t tokens[max_prefill];
                    Header pending{};
                    const uint32_t prompt_end = static_cast<uint32_t>(prompt.size() - 1);
                    const uint32_t tap_first = (pf_tap_cap && prompt_end > steps_)
                        ? std::max(steps_, prompt_end > pf_tap_cap ? prompt_end - pf_tap_cap : 0u)
                        : prompt_end;
                    uint32_t pending_tap_rows = 0;
                    const auto acknowledge = [&] {
                        const auto ack = pf_tap_cap && drafter->feedback_bytes
                            ? rx_.receive(prefill_tap_reply.data(), prefill_tap_reply.size())
                            : rx_.receive(nullptr, 0);
                        check_reply(pending, ack);
                        const auto rows = static_cast<uint32_t>(pending.input);
                        if (pf_tap_cap && drafter->ingest_prefill_taps) {
                            require(ack.bytes == pending_tap_rows * drafter->feedback_bytes,
                                    "Unexpected resident prefill DFlash2 tap payload");
                            const uint32_t chunk_end = steps_ + rows;
                            const uint32_t chunk_tap_pos = chunk_end - pending_tap_rows;
                            if (pending_tap_rows > 0 && chunk_end > tap_first) {
                                const uint32_t feed_pos = std::max(chunk_tap_pos, tap_first);
                                const uint32_t skip = feed_pos - chunk_tap_pos;
                                const uint32_t feed_rows = chunk_end - feed_pos;
                                const void* h_ptr = current_head_taps.empty() ? nullptr : pending_head_taps.data() + skip * drafter->head_tap_bytes;
                                const void* t_ptr = prefill_tap_reply.empty() ? nullptr : prefill_tap_reply.data() + skip * drafter->feedback_bytes;
                                drafter->ingest_prefill_taps(prompt.data() + feed_pos, feed_rows, feed_pos, h_ptr, t_ptr);
                            }
                        } else {
                            require(ack.bytes == 0, "Unexpected resident prefill ack payload");
                        }
                        live_.insert(live_.end(), prompt.begin() + steps_, prompt.begin() + steps_ + rows);
                        record_prefill(rows, pending.bytes);
                        pending = {};
                        pending_tap_rows = 0;
                        std::printf("SHM_PREFILL_PROGRESS %u\n", steps_);
                        std::fflush(stdout);
                    };
                    for (uint32_t pos = steps_; pos + 1 < prompt.size();) {
                        const auto rows = static_cast<uint32_t>(std::min<size_t>(prefill.capacity, prompt.size() - 1 - pos));
                        std::memcpy(handoff.data(), prompt.data() + pos, rows * sizeof(int32_t));
                        std::copy_n(prompt.data() + pos, rows, tokens);
                        prefill_chunk(tokens, rows, pos, handoff.data() + rows);
                        const uint32_t current_tap_rows = pf_tap_cap ? std::min(rows, pf_tap_cap) : 0;
                        if (current_tap_rows && drafter->take_prefill_taps) {
                            const uint32_t got = drafter->take_prefill_taps(current_head_taps.empty() ? nullptr : current_head_taps.data());
                            require(drafter->head_tap_bytes == 0 || got == current_tap_rows, "Head prefill DFlash2 tap row mismatch");
                        }
                        if (pending.bytes) acknowledge();
                        pending_head_taps.swap(current_head_taps);
                        pending_tap_rows = current_tap_rows;
                        pending = frame(Kind::prefill, cut_, pos, rows, static_cast<uint32_t>(prefill.bytes(rows)));
                        tx_.send(pending, handoff.data());
                        pos += rows;
                        if (prompt.size() - 1 - pos <= prefill.capacity) {
                            acknowledge();
                            save_checkpoint(save);
                            const auto mark = frame(Kind::checkpoint, cut_, steps_, -1, 0);
                            tx_.send(mark, nullptr);
                            check_reply(mark, rx_.receive(nullptr, 0));
                        }
                    }
                    if (pending.bytes) acknowledge();
                }
                uint32_t generated = 0, thought = 0;
                bool thinking = policy.budget != 0, forced = false, eos = false;
                const auto is_eos = [&](int32_t id) {
                    return std::find(policy.eos.begin(), policy.eos.end(), id) != policy.eos.end();
                };
                int32_t picked = -1;
                Verdict prior{};
                while (generated < limit && !eos) {
                    const int32_t input = steps_ < prompt.size() ? prompt[steps_] : picked;
                    if (drafter && steps_ + 1 >= prompt.size()) {
                        Window window{};
                        window.remaining = limit - generated;
                        window.tokens[0] = input;
                        const auto safe = thinking ? std::max(1u, policy.budget - thought) : window.remaining;
                        uint32_t rows = std::min({1 + prior.proposals, window.remaining, width_, safe});
                        for (uint32_t i = 1; i < rows; ++i) {
                            if (is_eos(prior.drafts[i - 1])) { rows = i; break; }
                            window.tokens[i] = prior.drafts[i - 1];
                        }
                        const auto req = frame(Kind::window, cut_, steps_, rows, payload_bytes(sizeof(Window), rows, bytes_));
                        const auto before = source.file_read_bytes();
                        Verdict verdict{};
                        drafter->verify(window.tokens, rows, steps_, verdict.picks);
                        std::memcpy(window_buf.data(), &window, sizeof window);
                        std::memcpy(window_buf.data() + sizeof window, host_, rows * bytes_);
                        tx_.send(req, window_buf.data());
                        const auto pw_t0 = std::chrono::steady_clock::now();
                        adapt.peer_wait();
                        const auto response = rx_.receive(reply.data(), reply.size());
                        peer_wait_us_ += std::chrono::duration_cast<std::chrono::microseconds>(
                            std::chrono::steady_clock::now() - pw_t0).count();
                        check_reply(req, response);
                        std::memcpy(&verdict, reply.data(), sizeof verdict);
                        check_verdict(window, rows, verdict);
                        require(verdict.proposals == 0 && response.bytes == payload_bytes(sizeof(Verdict), verdict.keep, drafter->feedback_bytes),
                                "Wrong resident DFlash2 feedback payload");
                        drafter->commit(verdict.keep);
                        for (uint32_t i = 0; i < verdict.keep; ++i) {
                            picked = verdict.picks[i];
                            if (thinking && thought == policy.budget && picked != policy.close_think) {
                                picked = policy.close_think;
                                verdict.picks[i] = picked;
                                forced = true;
                            }
                            eos = is_eos(picked);
                            if (thinking) {
                                thinking = picked != policy.close_think && !eos;
                                if (thinking) ++thought;
                            }
                            require(!eos || i + 1 == verdict.keep, "DFlash2 committed beyond EOS");
                            ++generated;
                            std::printf("T %d\n", picked);
                        }
                        std::fflush(stdout);
                        if (!eos && generated < limit) drafter->draft(window, rows, steps_, reply.data() + sizeof verdict, verdict);
                        adapt.flush();
                        require(verdict.proposals < width_, "Invalid resident draft count");
                        prior = verdict;
                        live_.insert(live_.end(), window.tokens, window.tokens + verdict.keep);
                        read_bytes.push_back(source.file_read_bytes() - before);
                        read_bytes.insert(read_bytes.end(), verdict.keep - 1, 0);
                        stats.add(rows, verdict.keep, req.bytes, response.bytes);
                        resident_verified_ += verdict.keep;
                        steps_ += verdict.keep;
                        continue;
                    }
                    measured(input, steps_);
                    const auto req = frame(Kind::activation, cut_, steps_, input, bytes_);
                    tx_.send(req, host_);
                    const bool decoding_step = steps_ + 1 >= prompt.size();
                    const auto pw_t0 = std::chrono::steady_clock::now();
                    if (decoding_step) adapt.peer_wait();
                    check_reply(req, rx_.receive(&picked, sizeof picked));
                    if (decoding_step)
                        peer_wait_us_ += std::chrono::duration_cast<std::chrono::microseconds>(
                            std::chrono::steady_clock::now() - pw_t0).count();
                    adapt.flush();
                    require(valid_id(picked), "Tail returned an invalid token ID");
                    live_.push_back(input);
                    if (++steps_ < prompt.size()) continue;
                    if (thinking && thought == policy.budget && picked != policy.close_think) {
                        picked = policy.close_think;
                        forced = true;
                    }
                    eos = is_eos(picked);
                    if (thinking) {
                        thinking = picked != policy.close_think && !eos;
                        if (thinking) ++thought;
                    }
                    ++generated;
                    std::printf("T %d\n", picked);
                    std::fflush(stdout);
                }
                adapt.flush();
                std::printf("SHM_GENERATION %u %u %u %s\n", generated, thought, unsigned(forced), eos ? "eos" : "length");
                finish_head();
            } else {
                char raw[max_vision_grid_bytes]{};
                const auto begin = rx_.receive(raw, sizeof raw, INFINITE);
                adapt.flush();
                require(begin.cut == cut_ && (begin.kind == Kind::begin || begin.kind == Kind::shutdown),
                        "Wrong resident request boundary");
                if (begin.kind == Kind::shutdown) {
                    tx_.send(frame(Kind::stopped, cut_, 0, -1, 0), nullptr);
                    return 0;
                }
                const std::string grid(raw, begin.bytes);
                begin_resident(prepare, grid, nullptr, begin.position, resident_vision_keys(grid));
                std::printf("SHM_REQUEST\nSHM_REUSED %u\n", resident_reused_);
                std::fflush(stdout);
                tx_.send(frame(Kind::begun, cut_, steps_, -1, 0), nullptr);
                const auto room = tail_buffer.size() * sizeof(float);
                auto* incoming = reinterpret_cast<uint8_t*>(tail_buffer.data());
                bool tail_wait_active = false;
                std::chrono::steady_clock::time_point tail_wait_t0{};
                for (;;) {
                    const auto req = rx_.receive(incoming, room, frame_timeout);
                    if (tail_wait_active && (req.kind == Kind::window || req.kind == Kind::activation))
                        peer_wait_us_ += std::chrono::duration_cast<std::chrono::microseconds>(
                            std::chrono::steady_clock::now() - tail_wait_t0).count();
                    tail_wait_active = false;
                    adapt.flush();
                    require(req.cut == cut_ && req.position == steps_, "Noncontiguous resident position or wrong layer boundary");
                    if (req.kind == Kind::finish) { finish_tail(); break; }
                    if (req.kind == Kind::checkpoint) {
                        save_checkpoint(save);
                        tx_.send(frame(Kind::checkpointed, cut_, steps_, -1, 0), nullptr);
                    } else if (req.kind == Kind::prefill) {
                        const auto rows = static_cast<uint32_t>(req.input);
                        require(rows <= prefill.capacity && rows < context_ - steps_ && req.bytes == prefill.bytes(rows),
                                "Invalid batched prompt transfer");
                        int64_t tokens[max_prefill];
                        for (uint32_t i = 0; i < rows; ++i) {
                            int32_t token;
                            std::memcpy(&token, incoming + i * sizeof token, sizeof token);
                            require(valid_id(token), "Invalid token in batched prompt transfer");
                            tokens[i] = token;
                            live_.push_back(token);
                        }
                        prefill_chunk(tokens, rows, steps_, tail_buffer.data() + rows);
                        uint32_t tap_bytes = 0;
                        if (pf_tap_cap && drafter->feedback_bytes && drafter->take_prefill_taps) {
                            const uint32_t expected_taps = std::min(rows, pf_tap_cap);
                            const uint32_t got = drafter->take_prefill_taps(prefill_tap_reply.data());
                            require(got == expected_taps, "Tail prefill DFlash2 tap row mismatch");
                            tap_bytes = static_cast<uint32_t>(got * drafter->feedback_bytes);
                        }
                        tx_.send(frame(Kind::prefilled, cut_, steps_, rows, tap_bytes), tap_bytes ? prefill_tap_reply.data() : nullptr);
                        record_prefill(rows, req.bytes);
                    } else if (req.kind == Kind::window) {
                        const auto rows = static_cast<uint32_t>(req.input);
                        require(drafter && rows <= width_ && rows <= context_ - steps_ &&
                                req.bytes == payload_bytes(sizeof(Window), rows, bytes_), "Invalid resident DFlash2 window");
                        Window window{};
                        std::memcpy(&window, incoming, sizeof window);
                        require(window.remaining >= rows && window.remaining <= context_ - steps_, "Invalid resident draft remainder");
                        for (uint32_t i = 0; i < rows; ++i) require(valid_id(window.tokens[i]), "Invalid resident candidate token");
                        std::memcpy(host_, incoming + sizeof window, rows * bytes_);
                        const auto before = source.file_read_bytes();
                        Verdict verdict{};
                        drafter->verify(window.tokens, rows, steps_, verdict.picks);
                        verdict.keep = 1;
                        while (verdict.keep < rows && verdict.picks[verdict.keep - 1] == window.tokens[verdict.keep]) ++verdict.keep;
                        drafter->commit(verdict.keep);
                        check_verdict(window, rows, verdict);
                        drafter->feedback(reply.data() + sizeof verdict, verdict.keep);
                        std::memcpy(reply.data(), &verdict, sizeof verdict);
                        const auto returned = payload_bytes(sizeof(Verdict), verdict.keep, drafter->feedback_bytes);
                        tx_.send(frame(Kind::verdict, cut_, steps_, req.input, returned), reply.data());
                        tail_wait_t0 = std::chrono::steady_clock::now();
                        tail_wait_active = true;
                        adapt.peer_wait();
                        live_.insert(live_.end(), window.tokens, window.tokens + verdict.keep);
                        read_bytes.push_back(source.file_read_bytes() - before);
                        read_bytes.insert(read_bytes.end(), verdict.keep - 1, 0);
                        stats.add(rows, verdict.keep, req.bytes, returned);
                        resident_verified_ += verdict.keep;
                        steps_ += verdict.keep;
                    } else {
                        require(req.kind == Kind::activation && req.bytes == bytes_ && steps_ < context_ && valid_id(req.input),
                                "Wrong resident activation size, token or context");
                        std::memcpy(host_, incoming, bytes_);
                        const int32_t picked = measured(req.input, steps_);
                        require(valid_id(picked), "Invalid argmax in the tail stage");
                        tx_.send(frame(Kind::token, cut_, steps_, req.input, sizeof picked), &picked);
                        tail_wait_t0 = std::chrono::steady_clock::now();
                        tail_wait_active = true;
                        adapt.peer_wait();
                        live_.push_back(req.input);
                        ++steps_;
                    }
                }
            }
            resident_window_bytes_ = stats.bytes;
            if (stats.windows) std::printf("SHM_SPEC %u %u %u %llu %llu\n", stats.windows, stats.proposed, stats.accepted,
                                          static_cast<unsigned long long>(stats.bytes), static_cast<unsigned long long>(stats.feedback));
            adapt.report();
            std::printf("SHM_PEER_WAIT %llu\n", static_cast<unsigned long long>(peer_wait_us_));
            report(read_bytes);
        }
    }
    template<class Cache, class Source, class Step> int run(const Cache& cache, const Source& source, int64_t experts, Step step,
                                                            const AdaptHooks& adapt = {}) {
        return run_session(cache, source, experts, [&](auto& read_bytes) {
            auto measured = [&](int32_t input, uint32_t position) {
                const uint64_t before = source.file_read_bytes();
                const int32_t picked = step(input, position);
                read_bytes.push_back(source.file_read_bytes() - before);
                return picked;
            };
            if (head_) lead(measured, adapt); else follow(measured, adapt);
            adapt.report();
        });
    }
    template<class Cache, class Source, class Verify, class Commit, class Draft, class Feedback>
    int run_spec(const Cache& cache, const Source& source, int64_t experts, size_t feedback_bytes, Verify verify,
                 Commit commit, Draft draft, Feedback feedback, const AdaptHooks& adapt = {}) {
        return run_session(cache, source, experts, [&](auto& read_bytes) {
            SpecStats stats;
            speculative(source, feedback_bytes, verify, commit, draft, feedback, read_bytes, stats, adapt);
            std::printf("SHM_SPEC %u %u %u %llu %llu\n", stats.windows, stats.proposed, stats.accepted,
                        static_cast<unsigned long long>(stats.bytes), static_cast<unsigned long long>(stats.feedback));
            adapt.report();
        });
    }
};
}
