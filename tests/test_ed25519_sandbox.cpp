#include "keel/runtime/rt_ed25519.h"
#include "keel/runtime/rt_view_sandbox.h"

#include <algorithm>
#include <array>
#include <cstdio>
#include <iterator>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

constexpr uint8_t hex_digit(char digit) {
    if (digit >= '0' && digit <= '9') return static_cast<uint8_t>(digit - '0');
    if (digit >= 'a' && digit <= 'f') return static_cast<uint8_t>(digit - 'a' + 10);
    throw std::runtime_error("invalid hex digit");
}

template <size_t N>
constexpr auto hex(const char (&text)[N]) {
    static_assert(N % 2 == 1, "hex text must contain whole bytes");
    std::array<uint8_t, (N - 1) / 2> bytes{};
    for (size_t i = 0; i < bytes.size(); ++i) {
        bytes[i] = static_cast<uint8_t>((hex_digit(text[2 * i]) << 4) | hex_digit(text[2 * i + 1]));
    }
    return bytes;
}

using Key = std::array<uint8_t, 32>;
using Signature = std::array<uint8_t, 64>;

template <size_t ExpectedLen, size_t N>
void rfc_vector(const std::string& name, const Key& seed, const Key& expected_key,
                const std::array<uint8_t, N>& message, const Signature& expected_sig) {
    static_assert(N == ExpectedLen, "RFC 8032 message length");
    const uint8_t* data = N == 0 ? nullptr : message.data();
    Key key;
    Signature signature;
    keel_ed25519_public_key_from_seed(key.data(), seed.data());
    require(key == expected_key, name + " public key differs");
    keel_ed25519_sign(signature.data(), seed.data(), data, N);
    require(signature == expected_sig, name + " signature differs");
    require(keel_ed25519_verify(expected_sig.data(), expected_key.data(), data, N),
            name + " verification failed");

    const size_t split = N / 2;
    require(keel_ed25519_verify_parts(expected_sig.data(), expected_key.data(), data, split,
                                      N == 0 ? nullptr : data + split, N - split),
            name + " split-message verification failed");
}

constexpr auto seed_one = hex(
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60");
constexpr auto key_one = hex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a");

// RFC 8032 §7.1, https://www.rfc-editor.org/rfc/rfc8032.html#section-7.1
void test_rfc_vectors() {
    rfc_vector<0>("TEST 1",
        seed_one,
        key_one,
        hex(""),
        hex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"));
    rfc_vector<1>("TEST 2",
        hex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"),
        hex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"),
        hex("72"),
        hex(
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"));
    rfc_vector<2>("TEST 3",
        hex("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7"),
        hex("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025"),
        hex("af82"),
        hex(
            "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
            "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"));
    rfc_vector<1023>("TEST 1024",
        hex("f5e5767cf153319517630f226876b86c8160cc583bc013744c6bf255f5cc0ee5"),
        hex("278117fc144c72340f67d0f2316e8386ceffbf2b2428c9c51fef7c597f1d426e"),
        hex(
            "08b8b2b733424243760fe426a4b54908632110a66c2f6591eabd3345e3e4eb98"
            "fa6e264bf09efe12ee50f8f54e9f77b1e355f6c50544e23fb1433ddf73be84d8"
            "79de7c0046dc4996d9e773f4bc9efe5738829adb26c81b37c93a1b270b20329d"
            "658675fc6ea534e0810a4432826bf58c941efb65d57a338bbd2e26640f89ffbc"
            "1a858efcb8550ee3a5e1998bd177e93a7363c344fe6b199ee5d02e82d522c4fe"
            "ba15452f80288a821a579116ec6dad2b3b310da903401aa62100ab5d1a36553e"
            "06203b33890cc9b832f79ef80560ccb9a39ce767967ed628c6ad573cb116dbef"
            "efd75499da96bd68a8a97b928a8bbc103b6621fcde2beca1231d206be6cd9ec7"
            "aff6f6c94fcd7204ed3455c68c83f4a41da4af2b74ef5c53f1d8ac70bdcb7ed1"
            "85ce81bd84359d44254d95629e9855a94a7c1958d1f8ada5d0532ed8a5aa3fb2"
            "d17ba70eb6248e594e1a2297acbbb39d502f1a8c6eb6f1ce22b3de1a1f40cc24"
            "554119a831a9aad6079cad88425de6bde1a9187ebb6092cf67bf2b13fd65f270"
            "88d78b7e883c8759d2c4f5c65adb7553878ad575f9fad878e80a0c9ba63bcbcc"
            "2732e69485bbc9c90bfbd62481d9089beccf80cfe2df16a2cf65bd92dd597b07"
            "07e0917af48bbb75fed413d238f5555a7a569d80c3414a8d0859dc65a46128ba"
            "b27af87a71314f318c782b23ebfe808b82b0ce26401d2e22f04d83d1255dc51a"
            "ddd3b75a2b1ae0784504df543af8969be3ea7082ff7fc9888c144da2af58429e"
            "c96031dbcad3dad9af0dcbaaaf268cb8fcffead94f3c7ca495e056a9b47acdb7"
            "51fb73e666c6c655ade8297297d07ad1ba5e43f1bca32301651339e22904cc8c"
            "42f58c30c04aafdb038dda0847dd988dcda6f3bfd15c4b4c4525004aa06eeff8"
            "ca61783aacec57fb3d1f92b0fe2fd1a85f6724517b65e614ad6808d6f6ee34df"
            "f7310fdc82aebfd904b01e1dc54b2927094b2db68d6f903b68401adebf5a7e08"
            "d78ff4ef5d63653a65040cf9bfd4aca7984a74d37145986780fc0b16ac451649"
            "de6188a7dbdf191f64b5fc5e2ab47b57f7f7276cd419c17a3ca8e1b939ae49e4"
            "88acba6b965610b5480109c8b17b80e1b7b750dfc7598d5d5011fd2dcc5600a3"
            "2ef5b52a1ecc820e308aa342721aac0943bf6686b64b2579376504ccc493d97e"
            "6aed3fb0f9cd71a43dd497f01f17c0e2cb3797aa2a2f256656168e6c496afc5f"
            "b93246f6b1116398a346f1a641f3b041e989f7914f90cc2c7fff357876e506b5"
            "0d334ba77c225bc307ba537152f3f1610e4eafe595f6d9d90d11faa933a15ef1"
            "369546868a7f3a45a96768d40fd9d03412c091c6315cf4fde7cb68606937380d"
            "b2eaaa707b4c4185c32eddcdd306705e4dc1ffc872eeee475a64dfac86aba41c"
            "0618983f8741c5ef68d3a101e8a3b8cac60c905c15fc910840b94c00a0b9d0"),
        hex(
            "0aab4c900501b3e24d7cdf4663326a3a87df5e4843b2cbdb67cbf6e460fec350"
            "aa5371b1508f9f4528ecea23c436d94b5e8fcd4f681e30a6ac00a9704a188a03"));
    rfc_vector<64>("TEST SHA(abc)",
        hex("833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42"),
        hex("ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf"),
        hex(
            "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a"
            "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f"),
        hex(
            "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b589"
            "09351fc9ac90b3ecfdfbc7c66431e0303dca179c138ac17ad9bef1177331a704"));
}

void test_crypto_rejections() {
    const auto seed = hex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb");
    Key key;
    Signature signature;
    uint8_t message = 0x72;
    keel_ed25519_public_key_from_seed(key.data(), seed.data());
    keel_ed25519_sign(signature.data(), seed.data(), &message, 1);

    message ^= 1;
    require(!keel_ed25519_verify(signature.data(), key.data(), &message, 1), "changed message");
    message ^= 1;
    auto changed = signature;
    changed[32] ^= 1;
    require(!keel_ed25519_verify(changed.data(), key.data(), &message, 1), "changed signature");
    auto wrong_key = key;
    wrong_key[31] ^= 0x80;
    require(!keel_ed25519_verify(signature.data(), wrong_key.data(), &message, 1), "changed public key");

    constexpr auto order = hex("edd3f55c1a631258d69cf7a2def9de1400000000000000000000000000000010");
    changed = signature;
    std::copy(order.begin(), order.end(), changed.begin() + 32);
    require(!keel_ed25519_verify(changed.data(), key.data(), &message, 1), "S equal to L");
    uint32_t carry = 0;
    for (size_t i = 0; i < order.size(); ++i) {
        carry += signature[32 + i] + order[i];
        changed[32 + i] = static_cast<uint8_t>(carry);
        carry >>= 8;
    }
    require(carry == 0, "malleated scalar fits in 32 bytes");
    require(!keel_ed25519_verify(changed.data(), key.data(), &message, 1), "equivalent S + L");

    constexpr auto noncanonical_y = hex("edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f");
    constexpr auto negative_zero = hex("0100000000000000000000000000000000000000000000000000000000000080");
    constexpr std::array<Key, 4> invalid_points{noncanonical_y, negative_zero, Key{2}, Key{0}};
    for (const auto& point : invalid_points) {
        changed = signature;
        std::copy(point.begin(), point.end(), changed.begin());
        require(!keel_ed25519_verify(changed.data(), key.data(), &message, 1), "invalid or small-order R");
        require(!keel_ed25519_verify(signature.data(), point.data(), &message, 1),
                "invalid or small-order public key");
    }

    // Both signatures below satisfy the uncofactored group equation.
    constexpr Key identity{1};
    constexpr auto forged_for_identity = hex(
        "5866666666666666666666666666666666666666666666666666666666666666"
        "0100000000000000000000000000000000000000000000000000000000000000");
    require(!keel_ed25519_verify(forged_for_identity.data(), identity.data(), nullptr, 0),
            "identity public key accepted a forged signature");
    constexpr auto forged_with_identity = hex(
        "0100000000000000000000000000000000000000000000000000000000000000"
        "b43831e6feeffa7abe28dfd858ef554718aa9c8b15e4f18c70444e6e306c5d09");
    const uint8_t k = 'k';
    require(!keel_ed25519_verify(forged_with_identity.data(), key_one.data(), &k, 1),
            "identity R accepted a forged signature");
}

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
        test_rfc_vectors();
        test_crypto_rejections();
        test_view_package();
        test_view_budget();
        test_egress();
        std::puts("Ed25519, signed view packages, and modal sandbox tests PASS");
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "FAIL: %s\n", error.what());
        return 1;
    }
}
