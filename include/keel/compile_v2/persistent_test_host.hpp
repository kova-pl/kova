#pragma once

#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#include <atomic>
#include <csetjmp>
#include <csignal>
#include <cstdint>
#include <cstring>
#include <span>
#include <stdexcept>
#include <string>
#include <vector>

namespace keel::compile_v2 {

using TestTargetFn = int64_t (*)(int64_t input, uint8_t* arena_ptr, uint32_t* trap_flag);

class TestSandboxArena {
public:
    explicit TestSandboxArena(size_t capacity_bytes = 65536)
        : buf_(capacity_bytes, 0), offset_(0) {}

    void reset() noexcept {
        // Zero only touched prefix for deterministic isolation in O(used)
        if (offset_ > 0) {
            std::memset(buf_.data(), 0, offset_);
            offset_ = 0;
        }
    }

    uint8_t* alloc_scratch(size_t n) noexcept {
        const size_t aligned = (n + 7U) & ~size_t{7U};
        if (offset_ + aligned > buf_.size()) return nullptr;
        uint8_t* p = buf_.data() + offset_;
        offset_ += aligned;
        return p;
    }

    [[nodiscard]] uint8_t* base() noexcept { return buf_.data(); }
    [[nodiscard]] size_t capacity() const noexcept { return buf_.size(); }

private:
    std::vector<uint8_t> buf_;
    size_t offset_;
};

class WxCodeSlotTable {
public:
    static constexpr size_t kPageSize = 4096;

    explicit WxCodeSlotTable(size_t num_slots) : slots_(num_slots, nullptr) {
        for (size_t i = 0; i < num_slots; ++i) {
            void* mem = ::mmap(nullptr, kPageSize, PROT_READ | PROT_WRITE,
                               MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            if (mem == MAP_FAILED) {
                throw std::runtime_error("WxCodeSlotTable mmap failed");
            }
            if (::mprotect(mem, kPageSize, PROT_READ | PROT_EXEC) != 0) {
                ::munmap(mem, kPageSize);
                throw std::runtime_error("WxCodeSlotTable initial mprotect RX failed");
            }
            pages_.push_back(mem);
        }
    }

    ~WxCodeSlotTable() {
        for (void* p : pages_) {
            if (p) ::munmap(p, kPageSize);
        }
    }

    WxCodeSlotTable(const WxCodeSlotTable&) = delete;
    WxCodeSlotTable& operator=(const WxCodeSlotTable&) = delete;

    bool hot_patch_slot(size_t slot_idx, std::span<const uint8_t> raw_code) noexcept {
        if (slot_idx >= pages_.size() || raw_code.empty() || raw_code.size() > kPageSize) {
            return false;
        }
        void* page = pages_[slot_idx];
        // Strict W^X step 1: RX -> RW (never WX simultaneously)
        if (::mprotect(page, kPageSize, PROT_READ | PROT_WRITE) != 0) {
            return false;
        }
        std::memcpy(page, raw_code.data(), raw_code.size());
        char* b = static_cast<char*>(page);
        __builtin___clear_cache(b, b + raw_code.size());
        // Strict W^X step 2: RW -> RX
        if (::mprotect(page, kPageSize, PROT_READ | PROT_EXEC) != 0) {
            return false;
        }
        slots_[slot_idx] = reinterpret_cast<TestTargetFn>(page);
        return true;
    }

    [[nodiscard]] TestTargetFn get_fn(size_t slot_idx) const noexcept {
        return slot_idx < slots_.size() ? slots_[slot_idx] : nullptr;
    }

private:
    std::vector<void*> pages_;
    std::vector<TestTargetFn> slots_;
};

namespace detail {
inline thread_local sigjmp_buf g_test_jmp_buf;
inline thread_local volatile sig_atomic_t g_in_sandbox = 0;

inline void sandbox_signal_handler(int sig) {
    if (g_in_sandbox) {
        g_in_sandbox = 0;
        siglongjmp(g_test_jmp_buf, sig != 0 ? sig : 1);
    }
}
}  // namespace detail

struct TestRunSummary {
    uint32_t passed = 0;
    uint32_t failed = 0;
    uint32_t trapped = 0;
    uint32_t skipped_unaffected = 0;
    uint64_t digest = 0;
};

class FaultIsolatedTestHost {
public:
    FaultIsolatedTestHost(size_t num_packages, size_t tests_per_package)
        : num_packages_(num_packages),
          tests_per_pkg_(tests_per_package),
          code_table_(num_packages),
          arena_(65536),
          rev_deps_(num_packages) {
        install_signal_handlers();
        for (size_t p = 0; p < num_packages_; ++p) {
            rev_deps_[p].push_back(p);
        }
    }

    void add_dependent_package(size_t upstream_pkg, size_t downstream_pkg) {
        if (upstream_pkg < num_packages_ && downstream_pkg < num_packages_) {
            rev_deps_[upstream_pkg].push_back(downstream_pkg);
        }
    }

    bool patch_package_code(size_t pkg_idx, std::span<const uint8_t> code_bytes) noexcept {
        return code_table_.hot_patch_slot(pkg_idx, code_bytes);
    }

    TestRunSummary run_all_tests() {
        std::vector<bool> mask(num_packages_, true);
        return execute_masked(mask);
    }

    TestRunSummary run_impacted_by_package(size_t edited_pkg) {
        std::vector<bool> mask(num_packages_, false);
        if (edited_pkg < num_packages_) {
            for (size_t dep : rev_deps_[edited_pkg]) {
                mask[dep] = true;
            }
        }
        return execute_masked(mask);
    }

private:
    static void install_signal_handlers() {
        struct sigaction sa {};
        sa.sa_handler = &detail::sandbox_signal_handler;
        sigemptyset(&sa.sa_mask);
        sa.sa_flags = SA_NODEFER;
        ::sigaction(SIGUSR1, &sa, nullptr);
        ::sigaction(SIGFPE, &sa, nullptr);
    }

    TestRunSummary execute_masked(const std::vector<bool>& pkg_mask) {
        TestRunSummary sum{};
        uint64_t h = 0xCBF29CE484222325ULL;

        for (size_t p = 0; p < num_packages_; ++p) {
            if (!pkg_mask[p]) {
                sum.skipped_unaffected += static_cast<uint32_t>(tests_per_pkg_);
                continue;
            }
            TestTargetFn fn = code_table_.get_fn(p);
            if (!fn) {
                sum.failed += static_cast<uint32_t>(tests_per_pkg_);
                continue;
            }
            for (size_t t = 0; t < tests_per_pkg_; ++t) {
                arena_.reset();
                uint8_t* scratch = arena_.alloc_scratch(256);
                uint32_t trap_flag = 0;

                detail::g_in_sandbox = 1;
                const int sig = sigsetjmp(detail::g_test_jmp_buf, 1);
                if (sig != 0) {
                    detail::g_in_sandbox = 0;
                    ++sum.trapped;
                    continue;
                }

                const int64_t inp = static_cast<int64_t>((p + 1) * 10 + (t + 1));
                const int64_t out = fn(inp, scratch, &trap_flag);
                detail::g_in_sandbox = 0;

                if (trap_flag == 0xDEADU) {
                    // Trigger real signal unwind path to verify sigsetjmp recovery in host
                    detail::g_in_sandbox = 1;
                    if (sigsetjmp(detail::g_test_jmp_buf, 1) != 0) {
                        detail::g_in_sandbox = 0;
                        ++sum.trapped;
                        continue;
                    }
                    ::raise(SIGUSR1);
                } else if (trap_flag != 0) {
                    ++sum.failed;
                } else {
                    ++sum.passed;
                    h ^= static_cast<uint64_t>(out);
                    h *= 0x100000001B3ULL;
                }
            }
        }
        sum.digest = h;
        return sum;
    }

    size_t num_packages_;
    size_t tests_per_pkg_;
    WxCodeSlotTable code_table_;
    TestSandboxArena arena_;
    std::vector<std::vector<size_t>> rev_deps_;
};

}  // namespace keel::compile_v2
