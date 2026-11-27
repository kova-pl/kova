#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <expected>
#include <iostream>
#include <string_view>

namespace {

enum class ErrCode {
    expected,
};

[[clang::not_tail_called]] __attribute__((noinline))
std::expected<std::int64_t, ErrCode> leaf(std::int64_t index, bool fail) {
    if (fail) return std::unexpected(ErrCode::expected);
    return index * 3 + 7;
}

[[clang::not_tail_called]] __attribute__((noinline))
std::expected<std::int64_t, ErrCode> middle(std::int64_t index, bool fail) {
    const auto value = leaf(index, fail);
    if (!value) return std::unexpected(value.error());
    return *value;
}

[[clang::not_tail_called]] __attribute__((noinline))
std::expected<std::int64_t, ErrCode> root(std::int64_t index, bool fail) {
    const auto value = middle(index, fail);
    if (!value) return std::unexpected(value.error());
    return *value;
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
        const auto result = root(index, fail);
        if (result) {
            ++ok;
            checksum += *result;
        } else {
            ++errors;
            checksum += 1;
        }
    }
    const auto elapsed_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now() - start).count();
    std::cout << "calls=" << calls << " rate=" << rate << " ok=" << ok
              << " err=" << errors << " checksum=" << checksum
              << " elapsed_ns=" << elapsed_ns << '\n';
}
