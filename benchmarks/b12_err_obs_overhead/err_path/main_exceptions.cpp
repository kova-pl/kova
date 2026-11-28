#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <iostream>

namespace {

enum class ErrCode {
    expected,
};

[[clang::not_tail_called]] __attribute__((noinline))
std::int64_t leaf(std::int64_t index, bool fail) {
    if (fail) throw ErrCode::expected;
    return index * 3 + 7;
}

[[clang::not_tail_called]] __attribute__((noinline))
std::int64_t middle(std::int64_t index, bool fail) {
    return leaf(index, fail);
}

[[clang::not_tail_called]] __attribute__((noinline))
std::int64_t root(std::int64_t index, bool fail) {
    return middle(index, fail);
}

std::int64_t number(const char* name) {
    const char* text = std::getenv(name);
    if (!text || !*text) {
        std::cerr << "invalid or missing " << name << '\n';
        std::exit(2);
    }
    char* end = nullptr;
    const auto value = std::strtoll(text, &end, 10);
    if (!end || *end) {
        std::cerr << "invalid or missing " << name << '\n';
        std::exit(2);
    }
    return value;
}

} // namespace

int main() {
    const auto calls = number("BENCH_ERR_CALLS");
    const auto rate = number("BENCH_ERR_RATE");
    if (calls < 0 || rate < 0 || rate > 100) return 2;

    std::int64_t ok = 0;
    std::int64_t errors = 0;
    std::int64_t checksum = 0;
    const auto start = std::chrono::steady_clock::now();
    for (std::int64_t index = 0; index < calls; ++index) {
        const bool fail = index % 100 < rate;
        try {
            const auto value = root(index, fail);
            ++ok;
            checksum += value;
        } catch (const ErrCode& error) {
            if (error == ErrCode::expected) {
                ++errors;
                checksum += 1;
            } else {
                return 3;
            }
        }
    }
    const auto elapsed_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now() - start).count();
    std::cout << "calls=" << calls << " rate=" << rate << " ok=" << ok
              << " err=" << errors << " checksum=" << checksum
              << " elapsed_ns=" << elapsed_ns << '\n';
}
