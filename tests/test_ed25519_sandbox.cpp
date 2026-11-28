#include "keel/runtime/rt_ed25519.h"
#include "ed25519_test_vectors.hpp"
#include "keel/runtime/rt_view_sandbox.h"

#include <algorithm>
#include <cstdio>
#include <iterator>
#include <string_view>
#include <vector>

namespace {

using namespace ed25519_test;

constexpr size_t signature_offset = 13;
constexpr size_t payload_len_offset = 77;
constexpr size_t manifest_len_offset = 81;
constexpr size_t manifest_offset = 85;
constexpr auto payload = hex("6b766965770001ff");
constexpr std::string_view manifest = R"({"title":"View"})";

void put_le32(uint8_t* bytes, uint32_t value) {
    for (size_t i = 0; i < 4; ++i) {
        bytes[i] = static_cast<uint8_t>(value >> (8 * i));
    }
}

std::vector<uint8_t> make_package(const KeelViewTrustedRoot& root, std::string_view metadata) {
    std::vector<uint8_t> package(manifest_offset, 0);
    std::copy_n("KVPK", 4, package.begin());
    package[4] = 1;
    std::copy_n(root.key_id, 8, package.begin() + 5);
    put_le32(package.data() + payload_len_offset, static_cast<uint32_t>(payload.size()));
    put_le32(package.data() + manifest_len_offset, static_cast<uint32_t>(metadata.size()));
    package.insert(package.end(), metadata.begin(), metadata.end());
    package.insert(package.end(), payload.begin(), payload.end());

    std::vector<uint8_t> signed_bytes(package.begin(), package.begin() + signature_offset);
    signed_bytes.insert(signed_bytes.end(), package.begin() + payload_len_offset, package.end());
    keel_ed25519_sign(package.data() + signature_offset, seed_one.data(),
                       signed_bytes.data(), signed_bytes.size());
    return package;
}

void test_view_package() {
    KeelViewTrustedRoot roots[2]{};
    std::copy_n("root-999", 8, roots[0].key_id);
    std::copy_n("root-001", 8, roots[1].key_id);
    std::copy(key_one.begin(), key_one.end(), roots[1].public_key);
    const auto package = make_package(roots[1], manifest);
    // Independent known answer for this envelope, generated with OpenSSL.
    constexpr auto expected_sig = hex(
        "71dada821273fe4140b53ca9142f9d34c28aca8aac91aac18161951872e90eaf"
        "2e98d9ae2a3be7b3f3364019c4c035e2c0877c452b085396a8ca3b7e3d11030d");
    require(std::equal(expected_sig.begin(), expected_sig.end(), package.begin() + signature_offset),
            "package signature differs from the known answer");

    KeelViewPackage view{};
    require(keel_kviewpkg_verify(package.data(), package.size(), roots, 2, &view) == KEEL_VPKG_OK,
            "verify signed package with multiple roots");
    require(view.manifest == package.data() + manifest_offset && view.manifest_len == manifest.size() &&
            std::equal(manifest.begin(), manifest.end(), view.manifest), "verified manifest span");
    require(view.payload == view.manifest + view.manifest_len && view.payload_len == payload.size() &&
            std::equal(payload.begin(), payload.end(), view.payload), "verified payload span");

    auto check_error = [&](const auto& bytes, size_t len, size_t root_count,
                           KeelViewPackageStatus status, const char* name) {
        view = {package.data(), 1, package.data(), 1};
        require(keel_kviewpkg_verify(bytes.data(), len, roots, root_count, &view) == status, name);
        require(view.manifest == nullptr && view.manifest_len == 0 &&
                view.payload == nullptr && view.payload_len == 0, "clear spans on failure");
    };
    check_error(package, package.size(), 1, KEEL_VPKG_ERR_UNTRUSTED_KEY, "unknown key ID");
    check_error(package, package.size(), 0, KEEL_VPKG_ERR_UNTRUSTED_KEY, "empty trust store");
    const auto saved_root = roots[0];
    roots[0] = roots[1];
    check_error(package, package.size(), 2, KEEL_VPKG_ERR_UNTRUSTED_KEY, "ambiguous key ID");
    roots[0] = saved_root;
    roots[1].public_key[31] ^= 0x80;
    check_error(package, package.size(), 2, KEEL_VPKG_ERR_BAD_SIG, "wrong root public key");
    roots[1].public_key[31] ^= 0x80;

    for (size_t len = 0; len < package.size(); ++len) {
        const std::vector<uint8_t> truncated(package.begin(), package.begin() + len);
        check_error(truncated, len, 2, KEEL_VPKG_ERR_FORMAT, "truncated envelope");
    }
    auto modified = package;
    modified.push_back(0);
    check_error(modified, modified.size(), 2, KEEL_VPKG_ERR_FORMAT, "trailing bytes");
    modified = package;
    modified[0] ^= 1;
    check_error(modified, modified.size(), 2, KEEL_VPKG_ERR_FORMAT, "bad magic");
    modified = package;
    modified[4] = 2;
    check_error(modified, modified.size(), 2, KEEL_VPKG_ERR_FORMAT, "unknown version");
    modified = package;
    put_le32(modified.data() + payload_len_offset, UINT32_MAX);
    put_le32(modified.data() + manifest_len_offset, UINT32_MAX);
    check_error(modified, modified.size(), 2, KEEL_VPKG_ERR_FORMAT, "oversized lengths");

    modified = package;
    modified.back() ^= 1;
    check_error(modified, modified.size(), 2, KEEL_VPKG_ERR_BAD_SIG, "tampered payload");
    modified = package;
    modified[manifest_offset + 2] ^= 1;
    check_error(modified, modified.size(), 2, KEEL_VPKG_ERR_BAD_SIG, "tampered manifest");
    modified = package;
    --modified[payload_len_offset];
    ++modified[manifest_len_offset];
    check_error(modified, modified.size(), 2, KEEL_VPKG_ERR_BAD_SIG, "tampered body boundary");

    const auto utf8 = make_package(roots[1], "\xc2\xa2\xe2\x82\xac\xf0\x9f\x8c\x8d");
    require(keel_kviewpkg_verify(utf8.data(), utf8.size(), roots, 2, &view) == KEEL_VPKG_OK,
            "valid multi-byte UTF-8 manifest");
    for (const char* invalid : {"\x80", "\xc0\xaf", "\xe2\x82", "\xed\xa0\x80", "\xf4\x90\x80\x80"}) {
        const auto invalid_utf8 = make_package(roots[1], invalid);
        check_error(invalid_utf8, invalid_utf8.size(), 2, KEEL_VPKG_ERR_FORMAT, "signed invalid UTF-8");
    }
}

void test_view_budget() {
    KeelViewBudget budget;
    keel_view_budget_init(&budget, nullptr, 0);
    require(budget.max_view_nodes == 200000 && budget.max_view_depth == 1024 &&
            budget.max_event_steps == 100000, "default quotas");
    require(keel_view_budget_free_node(&budget) == KEEL_VBUDGET_NODE_LIMIT &&
            budget.live_view_nodes == 0, "cannot free below zero");
    for (uint32_t i = 0; i < 200000; ++i) {
        if (keel_view_budget_alloc_node(&budget) != KEEL_VBUDGET_OK)
            throw std::runtime_error("node allocation within quota failed");
    }
    require(keel_view_budget_alloc_node(&budget) == KEEL_VBUDGET_NODE_LIMIT &&
            budget.live_view_nodes == 200000, "200,001st node denied");
    require(keel_view_budget_free_node(&budget) == KEEL_VBUDGET_OK &&
            keel_view_budget_alloc_node(&budget) == KEEL_VBUDGET_OK, "free restores node headroom");

    require(keel_view_budget_leave_depth(&budget) == KEEL_VBUDGET_DEPTH_LIMIT &&
            budget.current_depth == 0, "cannot unwind below zero");
    for (uint32_t i = 0; i < 1024; ++i) {
        if (keel_view_budget_enter_depth(&budget) != KEEL_VBUDGET_OK)
            throw std::runtime_error("depth entry within quota failed");
    }
    require(keel_view_budget_enter_depth(&budget) == KEEL_VBUDGET_DEPTH_LIMIT &&
            budget.current_depth == 1024, "1,025th level denied");
    require(keel_view_budget_leave_depth(&budget) == KEEL_VBUDGET_OK &&
            keel_view_budget_enter_depth(&budget) == KEEL_VBUDGET_OK, "leave restores depth headroom");

    uint32_t completed_steps = 0;
    while (completed_steps <= budget.max_event_steps &&
           keel_view_budget_charge_steps(&budget, 1) == KEEL_VBUDGET_OK) ++completed_steps;
    require(completed_steps == 100000 && budget.event_steps_used == 100000, "event loop metered");
    require(keel_view_budget_charge_steps(&budget, 1) == KEEL_VBUDGET_STEP_LIMIT, "event quota exhausted");
    keel_view_budget_begin_event(&budget);
    require(budget.event_steps_used == 0 && budget.live_view_nodes == 200000 &&
            budget.current_depth == 1024, "event reset preserves modal node and depth counters");
    require(keel_view_budget_charge_steps(&budget, UINT64_MAX) == KEEL_VBUDGET_STEP_LIMIT &&
            budget.event_steps_used == 0, "reject overflowing step charge");
    require(keel_view_budget_charge_steps(&budget, budget.max_event_steps) == KEEL_VBUDGET_OK &&
            keel_view_budget_charge_steps(&budget, 1) == KEEL_VBUDGET_STEP_LIMIT, "batch charging");
}

void test_egress() {
    const char* hosts[] = {"api.example.com", "*.trusted.example", "192.0.2.1", "[2001:db8::1]",
                           "127.1", "0x7f000001", "[2001:::1]", "[::ffff:192.0.2.1]"};
    KeelViewBudget budget;
    keel_view_budget_init(&budget, hosts, std::size(hosts));
    for (const char* allowed : {
             "https://api.example.com/v1", "HTTP://API.EXAMPLE.COM:80/v1?q=@evil.com",
             "https://a.trusted.example", "https://deep.a.TRUSTED.example?query",
             "http://192.0.2.1:8080", "https://[2001:DB8::1]:443", "https://[::ffff:192.0.2.1]"}) {
        require(keel_view_sandbox_check_egress(&budget, allowed) == KEEL_VBUDGET_OK,
                std::string("egress denied for ") + allowed);
    }
    for (const char* denied : {
             "", "h", "//api.example.com", "https:///api.example.com", "https://evil.com",
             "https://api.example.com@evil.com", "https://evil.com@api.example.com",
             "https://api.example.com:443@evil.com", "https://api.example.com%40evil.com",
             "https://api.example.com\\@evil.com", "https://api.example.com/\r\nHost:evil.com",
             "https://api.example.com.", "https://api.example.com:65536", "https://api.example.com:",
             "https://api.example.com.evil.com", "http://127.0.0.1", "http://127.1", "http://0x7f000001",
             "https://[2001:::1]", "https://[2001:db8::1]@evil.com",
             "javascript:alert(1)", "file:///api.example.com", "data:text/html,api.example.com",
             "https://trusted.example", "https://othertrusted.example", "https://a.trusted.example.evil.com",
             "https://a..trusted.example", "https://-a.trusted.example"}) {
        require(keel_view_sandbox_check_egress(&budget, denied) == KEEL_VBUDGET_EGRESS_DENIED,
                std::string("egress allowed for ") + denied);
    }
    keel_view_budget_init(&budget, nullptr, 0);
    require(keel_view_sandbox_check_egress(&budget, "https://api.example.com/v1") == KEEL_VBUDGET_EGRESS_DENIED,
            "empty allowlist denies egress");
}

} // namespace

int main() {
    try {
        test_view_package();
        test_view_budget();
        test_egress();
        std::puts("Signed view package and sandbox tests PASS");
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "FAIL: %s\n", error.what());
        return 1;
    }
}
