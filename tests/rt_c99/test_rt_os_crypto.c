#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_host_os.h"
#include "kova/runtime/rt_os_crypto.h"

#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#else
#include <errno.h>
#include <time.h>
#include <unistd.h>
#endif

static bool require(bool predicate, const char* message) {
    if (!predicate) fprintf(stderr, "runtime OS/crypto: %s\n", message);
    return predicate;
}

static bool all_bytes(const uint8_t* data, size_t len, uint8_t byte) {
    for (size_t i = 0; i < len; ++i) {
        if (data[i] != byte) return false;
    }
    return true;
}

static uint64_t deadline(void) {
    return keel_monotonic_now_ns() + 3000000000ULL;
}

struct signal_wait {
    int64_t handle;
    int64_t result;
};

static void wait_for_signal(void* arg) {
    struct signal_wait* pending = arg;
    pending->result = keel_signal_wait(pending->handle, deadline(), NULL);
}

static void close_watcher(void* arg) {
    struct signal_wait* pending = arg;
    keel_signal_close(pending->handle);
}

static bool test_signals(void) {
#if !defined(_WIN32)
    struct sigaction previous = {0};
    struct sigaction restored = {0};
    if (!require(sigaction(SIGTERM, NULL, &previous) == 0, "read previous SIGTERM handler")) return false;
#endif
    int64_t watcher = keel_signal_watch_shutdown();
    if (!require(watcher > 0, "install shutdown watcher")) return false;
    bool passed = false;
    if (!require(keel_signal_watch_shutdown() == KEEL_OS_BUSY, "reject second watcher")) goto cleanup;
#if !defined(_WIN32)
    if (!require(kill(getpid(), SIGTERM) == 0, "deliver actual SIGTERM")) goto cleanup;
#else
    if (!require(keel_signal_notify_test(SIGTERM) == 0, "enqueue synthetic SIGTERM")) goto cleanup;
#endif
    if (!require(keel_signal_wait(watcher, deadline(), NULL) == SIGTERM, "receive SIGTERM") ||
        !require(keel_signal_wait(watcher, keel_monotonic_now_ns() + 5000000, NULL) == 0,
                 "signal wait deadline")) goto cleanup;
    keel_cancel_source_t source;
    keel_cancel_source_init(&source);
    keel_cancel_source_cancel(&source);
    if (!require(keel_signal_wait(watcher, deadline(), keel_cancel_source_token(&source)) == KEEL_OS_CANCELED,
                 "cancel signal wait")) goto cleanup;

    int64_t old = watcher;
    keel_signal_close(old);
#if !defined(_WIN32)
    if (!require(sigaction(SIGTERM, NULL, &restored) == 0 && restored.sa_handler == previous.sa_handler,
                 "restore SIGTERM handler")) return false;
#endif
    if (!require(keel_signal_notify_test(SIGINT) == KEEL_OS_CLOSED, "clear signal writer on close")) return false;
    watcher = keel_signal_watch_shutdown();
    if (!require(watcher > 0, "install shutdown watcher")) return false;
    keel_signal_close(old);
    if (!require(keel_signal_trigger_for_test(old, SIGINT) == KEEL_OS_CLOSED, "reject stale generation") ||
        !require(keel_signal_notify_test(SIGINT) == 0, "enqueue SIGINT on new watcher") ||
        !require(keel_signal_wait(watcher, deadline(), NULL) == SIGINT, "receive SIGINT")) goto cleanup;

    struct signal_wait pending = {watcher, 0};
    keel_local_sched_t* scheduler = keel_local_sched_create(2);
    if (!require(scheduler != NULL, "create single-carrier scheduler")) goto cleanup;
    bool started = keel_local_sched_spawn(scheduler, wait_for_signal, &pending) == KEEL_SPAWN_OK &&
                   keel_local_sched_spawn(scheduler, close_watcher, &pending) == KEEL_SPAWN_OK;
    bool finished = keel_local_sched_wait_idle(scheduler, deadline());
    keel_local_sched_destroy(scheduler);
    passed = require(started && finished && pending.result == KEEL_OS_CLOSED,
                     "close wakes parked virtual thread");

cleanup:
    keel_signal_close(watcher);
    return passed;
}

enum { STREAM_SIZE = 256 * 1024 };
static const char literal_arg[] = "two words ; echo injected \"quote\" \\";

static void write_stream(FILE* file, uint8_t byte) {
    uint8_t chunk[4096];
    memset(chunk, byte, sizeof(chunk));
    for (size_t i = 0; i < STREAM_SIZE / sizeof(chunk); ++i) {
        if (fwrite(chunk, 1, sizeof(chunk), file) != sizeof(chunk)) return;
    }
}

static void write_stderr(void* arg) {
    (void)arg;
    write_stream(stderr, 0xff);
}

static int child_command(int argc, char** argv) {
#if defined(_WIN32)
    _setmode(_fileno(stdout), _O_BINARY);
    _setmode(_fileno(stderr), _O_BINARY);
#endif
    const char* mode = argv[1];
    if (strcmp(mode, "--both-streams") == 0) {
        keel_os_thread_t err;
        if (!require(keel_os_thread_start(&err, write_stderr, NULL), "start stderr writer")) return 1;
        write_stream(stdout, 0);
        keel_os_thread_join(err);
        return 17;
    }
    if (strcmp(mode, "--show-arg") == 0) {
        if (argc != 4 || argv[3][0]) return 19;
        fputs(argv[2], stdout);
        return 0;
    }
    if (strcmp(mode, "--show-env") == 0) {
        if (argc != 3) return 20;
        const char* val = getenv(argv[2]);
        if (val != NULL) fputs(val, stdout);
        return 0;
    }
    if (strcmp(mode, "--sleep") == 0) {
#if defined(_WIN32)
        Sleep(15000);
#else
        struct timespec remaining = {15, 0};
        while (nanosleep(&remaining, &remaining) == -1 && errno == EINTR) {}
#endif
        return 0;
    }
#if defined(_WIN32)
    if (strcmp(mode, "--console-signal") == 0) {
        // A fresh console confines the broadcast to this test child.
        if (!FreeConsole() || !AllocConsole()) return 30;
        int64_t watcher = keel_signal_watch_shutdown();
        if (watcher <= 0) {
            FreeConsole();
            return 31;
        }
        bool delivered = GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, 0) &&
                         keel_signal_wait(watcher, deadline(), NULL) == SIGTERM;
        keel_signal_close(watcher);
        FreeConsole();
        return delivered ? 0 : 32;
    }
#endif
    if (strcmp(mode, "--signal") == 0) {
        raise(SIGTERM);
        return 18;
    }
    return 99;
}

static bool test_process(const char* exe) {
    keel_process_output_t capture = {0};
    keel_process_output_t capped = {0};
    keel_process_output_t argument = {0};
    keel_process_output_t timeout = {0};
    keel_process_output_t signal_output = {0};
    keel_process_output_t failed = {0};
    bool passed = false;

    const char* both[] = {exe, "--both-streams", NULL};
    const keel_process_bytes_t* out = &capture.stdout_bytes;
    const keel_process_bytes_t* err = &capture.stderr_bytes;
    if (!require(keel_process_run(both, STREAM_SIZE * 2, 3000000000ULL, NULL, &capture) == 0,
                 "launch dual-stream child") ||
        !require(capture.exit_code == 17 && !capture.timed_out, "nonzero child exit") ||
        !require(out->len == STREAM_SIZE && err->len == STREAM_SIZE, "drain both pipes beyond OS capacity") ||
        !require(all_bytes(out->data, out->len, 0), "stdout binary bytes") ||
        !require(all_bytes(err->data, err->len, 0xff), "stderr binary bytes")) goto cleanup;

    if (!require(keel_process_run(both, 129, 3000000000ULL, NULL, &capped) == 0 &&
                 capped.exit_code == 17 && capped.stdout_bytes.len + capped.stderr_bytes.len == 129,
                 "discard excess output without deadlock")) goto cleanup;

    const char* echo[] = {exe, "--show-arg", literal_arg, "", NULL};
    if (!require(keel_process_run(echo, 1024, 3000000000ULL, NULL, &argument) == 0 &&
                 argument.exit_code == 0 && argument.stderr_bytes.len == 0,
                 "preserve empty and metacharacter arguments") ||
        !require(argument.stdout_bytes.len == sizeof(literal_arg) - 1 &&
                 memcmp(argument.stdout_bytes.data, literal_arg, sizeof(literal_arg) - 1) == 0,
                 "no shell interpretation")) goto cleanup;

    const char* sleeper[] = {exe, "--sleep", NULL};
    uint64_t start = keel_monotonic_now_ns();
    if (!require(keel_process_run(sleeper, 0, 50000000, NULL, &timeout) == 0 &&
                 timeout.timed_out && keel_monotonic_now_ns() - start < 3000000000ULL,
                 "terminate and reap sleeping child at deadline")) goto cleanup;
#if !defined(_WIN32)
    if (!require(timeout.signal_num == SIGKILL, "timeout sends SIGKILL")) goto cleanup;
    const char* signaled[] = {exe, "--signal", NULL};
    if (!require(keel_process_run(signaled, 0, 3000000000ULL, NULL, &signal_output) == 0 &&
                 signal_output.signal_num == SIGTERM && signal_output.exit_code == -1 &&
                 !signal_output.timed_out, "report a child terminated by signal")) goto cleanup;
#else
    const char* console_signal[] = {exe, "--console-signal", NULL};
    if (!require(keel_process_run(console_signal, 0, 10000000000ULL, NULL, &signal_output) == 0 &&
                 signal_output.exit_code == 0 && !signal_output.timed_out,
                 "deliver real Windows console control event to the isolated child")) goto cleanup;
#endif

    const char* missing[] = {"keel-test-no-such-program-9c4b", NULL};
    int32_t status = keel_process_run(missing, 0, 1000000000, NULL, &failed);
    bool rejected = status == KEEL_OS_ERROR;
#if !defined(_WIN32)
    // POSIX also permits the child to report post-spawn exec failure as 127.
    rejected = rejected || (status == 0 && failed.exit_code == 127 && !failed.timed_out);
#endif
    passed = require(rejected, "missing program fails to execute");

cleanup:
    keel_process_output_destroy(&failed);
    keel_process_output_destroy(&signal_output);
    keel_process_output_destroy(&timeout);
    keel_process_output_destroy(&argument);
    keel_process_output_destroy(&capped);
    keel_process_output_destroy(&capture);
    return passed;
}

static int hex_nibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

static bool decode_hex(const char* text, uint8_t* bytes, size_t size) {
    size_t len = strlen(text);
    if (!require(len % 2 == 0, "even test vector hex length") ||
        !require(len / 2 == size, "test vector byte length")) return false;
    for (size_t i = 0; i < size; ++i) {
        int high = hex_nibble(text[2 * i]);
        int low = hex_nibble(text[2 * i + 1]);
        if (!require(high >= 0 && low >= 0, "bad test vector hex")) return false;
        bytes[i] = (uint8_t)((high << 4) | low);
    }
    return true;
}

static int set_csprng_fail_env(const char* value) {
#if defined(_WIN32)
    return _putenv_s("KEEL_CSPRNG_FAIL_TEST", value ? value : "");
#else
    return value ? setenv("KEEL_CSPRNG_FAIL_TEST", value, 1)
                 : unsetenv("KEEL_CSPRNG_FAIL_TEST");
#endif
}

static bool test_random(void) {
    uint8_t random1[64] = {0};
    uint8_t random2[64] = {0};
    if (!require(keel_crypto_random_bytes(random1, sizeof(random1)) == 0 &&
                 keel_crypto_random_bytes(random2, sizeof(random2)) == 0 &&
                 memcmp(random1, random2, sizeof(random1)) != 0 && !all_bytes(random1, sizeof(random1), 0),
                 "OS random bytes") ||
        !require(keel_crypto_random_bytes(NULL, 0) == 0 &&
                 keel_crypto_random_bytes(random1, 0) == 0 &&
                 keel_crypto_random_bytes(NULL, 1) == KEEL_CRYPTO_INVALID,
                 "random argument bounds")) return false;

    if (!require(set_csprng_fail_env("0") == 0, "disable injected RNG failure")) return false;
    memset(random1, 0, sizeof(random1));
    int32_t disabled_status = keel_crypto_random_bytes(random1, sizeof(random1));
    if (!require(disabled_status == 0 && !all_bytes(random1, sizeof(random1), 0),
                 "KEEL_CSPRNG_FAIL_TEST=0 does not fail CSPRNG")) {
        set_csprng_fail_env(NULL);
        return false;
    }

    if (!require(set_csprng_fail_env("1") == 0, "enable injected RNG failure")) return false;
    int32_t invalid_status = keel_crypto_random_bytes(NULL, 1);
    memset(random1, 0xff, sizeof(random1));
    int32_t status = keel_crypto_random_bytes(random1, sizeof(random1));
    int32_t zero_status = keel_crypto_random_bytes(NULL, 0);
    int reset = set_csprng_fail_env(NULL);
    if (!require(reset == 0 && invalid_status == KEEL_CRYPTO_INVALID,
                 "invalid arguments stay KEEL_CRYPTO_INVALID under env")) return false;
#if defined(KEEL_CSPRNG_FAULT_INJECTION) && KEEL_CSPRNG_FAULT_INJECTION
    return require(status == KEEL_CRYPTO_SYSTEM && all_bytes(random1, sizeof(random1), 0) &&
                   zero_status == KEEL_CRYPTO_SYSTEM,
                   "CSPRNG error propagates and clears output");
#else
    return require(status == 0 && !all_bytes(random1, sizeof(random1), 0) &&
                   !all_bytes(random1, sizeof(random1), 0xff) && zero_status == 0,
                   "production build ignores KEEL_CSPRNG_FAIL_TEST");
#endif
}

static bool check_hkdf(const uint8_t* salt, size_t salt_len, const uint8_t* ikm, size_t ikm_len,
                       const uint8_t* info, size_t info_len, const char* prk_hex, const char* okm_hex) {
    uint8_t prk[KEEL_SHA256_SIZE];
    uint8_t expected_prk[KEEL_SHA256_SIZE];
    uint8_t expected_okm[82]; // The longest OKM is from RFC 5869 Appendix A.2.
    uint8_t output[sizeof(expected_okm)] = {0};
    size_t output_len = strlen(okm_hex) / 2;
    if (!require(output_len <= sizeof(output), "HKDF test vector output capacity") ||
        !decode_hex(prk_hex, expected_prk, sizeof(expected_prk)) ||
        !decode_hex(okm_hex, expected_okm, output_len)) return false;

    if (!require(keel_crypto_hkdf_sha256_extract(salt, salt_len, ikm, ikm_len, prk) == 0 &&
                 memcmp(prk, expected_prk, sizeof(prk)) == 0, "RFC 5869 extract") ||
        !require(keel_crypto_hkdf_sha256_expand(prk, sizeof(prk), info, info_len, output, output_len) == 0 &&
                 memcmp(output, expected_okm, output_len) == 0, "RFC 5869 expand")) return false;
    memset(output, 0, output_len);
    return require(keel_crypto_hkdf_sha256(salt, salt_len, ikm, ikm_len, info, info_len, output, output_len) == 0 &&
                   memcmp(output, expected_okm, output_len) == 0, "RFC 5869 extract and expand") &&
           require(keel_crypto_hkdf_sha256_expand(prk, sizeof(prk), NULL, 0, NULL, 0) == 0 &&
                   keel_crypto_hkdf_sha256_expand(prk, sizeof(prk), NULL, 0,
                                                  output, KEEL_HKDF_SHA256_MAX + 1) == KEEL_CRYPTO_INVALID &&
                   keel_crypto_hkdf_sha256_expand(prk, sizeof(prk) - 1, NULL, 0,
                                                  output, output_len) == KEEL_CRYPTO_INVALID,
                   "HKDF output and PRK bounds");
}

static bool test_hkdf(void) {
    // RFC 5869 Appendix A.1, A.2, and A.3 (all SHA-256 test cases).
    uint8_t ikm[22];
    uint8_t short_salt[13], short_info[10];
    memset(ikm, 0x0b, sizeof(ikm));
    if (!decode_hex("000102030405060708090a0b0c", short_salt, sizeof(short_salt)) ||
        !decode_hex("f0f1f2f3f4f5f6f7f8f9", short_info, sizeof(short_info)) ||
        !check_hkdf(short_salt, sizeof(short_salt), ikm, sizeof(ikm), short_info, sizeof(short_info),
                    "077709362c2e32df0ddc3f0dc47bba6390b6c73bb50f9c3122ec844ad7c2b3e5",
                    "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865")) {
        return false;
    }

    uint8_t long_ikm[80], salt[80], info[80];
    for (size_t i = 0; i < sizeof(long_ikm); ++i) {
        long_ikm[i] = (uint8_t)i;
        salt[i] = (uint8_t)(0x60 + i);
        info[i] = (uint8_t)(0xb0 + i);
    }
    return check_hkdf(salt, sizeof(salt), long_ikm, sizeof(long_ikm), info, sizeof(info),
                      "06a6b88c5853361a06104c9ceb35b45cef760014904671014a193f40c15fc244",
                      "b11e398dc80327a1c8e7f78c596a49344f012eda2d4efad8a050cc4c19afa97c"
                      "59045a99cac7827271cb41c65e590e09da3275600c2f09b8367793a9aca3db71"
                      "cc30c58179ec3e87c14c01d5c1f3434f1d87") &&
           check_hkdf(NULL, 0, ikm, sizeof(ikm), NULL, 0,
                      "19ef24a32c717b167f33a91d6f648bdf96596776afdb6377ac434c1c293ccb04",
                      "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d9d201395faa4b61a96c8");
}

static bool test_hkdf_max_output(void) {
    const uint8_t prk[KEEL_SHA256_SIZE] = {0};
    // With the previous digest and counter, this info gives 56 input bytes
    // and exercises SHA-256's extra padding block on rounds 2 through 255.
    static const uint8_t info[] = "HKDF compatibility test";
    uint8_t output[KEEL_HKDF_SHA256_MAX], final_block[KEEL_SHA256_SIZE];
    return decode_hex("a2f497cf9297c4d44601dc9caf5f89d1b6dbda615fede0dbeb17c59f5cb3b4f7",
                      final_block, sizeof(final_block)) &&
           require(keel_crypto_hkdf_sha256_expand(prk, sizeof(prk), info, sizeof(info) - 1,
                                                 output, sizeof(output)) == 0 &&
                   memcmp(output + sizeof(output) - sizeof(final_block), final_block, sizeof(final_block)) == 0,
                   "HKDF maximum output reaches counter 255");
}

static bool test_hs256(void) {
    static const char secret[] = "keel-fixture-secret-0123456789-abcdef";
    static const char token[] = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
                                "eyJzdWIiOiJrZWVsIiwiZXhwIjoyMDAsIm5iZiI6MTAwfQ."
                                "lggKG9f8k9Xt4YIwacWeTpcdvJ6enrxc-wifkkAoIb4";
    const int64_t token_len = sizeof(token) - 1;
    const int64_t signature_len = 43;
    const int64_t input_len = token_len - signature_len - 1;
    int64_t out = keel_bytes_create_owned(signature_len);
    if (!require(out != 0, "allocate HS256 signature buffer")) return false;
    bool signed_ok = keel_crypto_jwt_signature(token, input_len, secret, sizeof(secret) - 1, out) == 0 &&
                     keel_bytes_len(out) == signature_len &&
                     memcmp(keel_bytes_data(out), token + input_len + 1, signature_len) == 0;
    keel_bytes_destroy(out);

    char altered[sizeof(token)];
    memcpy(altered, token, sizeof(token));
    altered[token_len - 1] = 'A';
    return require(signed_ok, "HS256 compatibility signature matches the known token") &&
           require(keel_crypto_jwt_verify_signature(token, token_len, input_len, secret, sizeof(secret) - 1) == 0,
                   "HS256 compatibility verifies the known token") &&
           require(keel_crypto_jwt_verify_signature(altered, token_len, input_len, secret, sizeof(secret) - 1)
                       == KEEL_CRYPTO_AUTH, "HS256 compatibility rejects a tampered signature");
}

static bool test_aead(void) {
    // RFC 8439 section 2.8.2.
    static const char plain_hex[] =
        "4c616469657320616e642047656e746c656d656e206f662074686520636c617373206f66202739393a20"
        "4966204920636f756c64206f6666657220796f75206f6e6c79206f6e652074697020666f722074686520"
        "6675747572652c2073756e73637265656e20776f756c642062652069742e";
    static const char sealed_hex[] =
        "d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d63dbea45e8ca9671282"
        "fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b3692ddbd7f2d778b8c9803aee328091b58fab3"
        "24e4fad675945585808b4831d7bc3ff4def08e4b7a9de576d26586cec64b6116"
        "1ae10b594f09e26a7e902ecbd0600691";
    uint8_t key[KEEL_CHACHA20_KEY_SIZE], nonce[KEEL_CHACHA20_NONCE_SIZE], aad[12];
    uint8_t plain[(sizeof(plain_hex) - 1) / 2];
    uint8_t sealed[sizeof(plain) + KEEL_POLY1305_TAG_SIZE] = {0};
    uint8_t expected[sizeof(sealed)];
    uint8_t opened[sizeof(plain)] = {0};
    if (!decode_hex("808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f", key, sizeof(key)) ||
        !decode_hex("070000004041424344454647", nonce, sizeof(nonce)) ||
        !decode_hex("50515253c0c1c2c3c4c5c6c7", aad, sizeof(aad)) ||
        !decode_hex(plain_hex, plain, sizeof(plain)) ||
        !decode_hex(sealed_hex, expected, sizeof(expected))) return false;

    if (!require(keel_crypto_chacha20_poly1305_seal(key, nonce, aad, sizeof(aad), plain, sizeof(plain), sealed) == 0 &&
                 memcmp(sealed, expected, sizeof(sealed)) == 0, "RFC 8439 ciphertext and tag") ||
        !require(keel_crypto_chacha20_poly1305_open(key, nonce, aad, sizeof(aad), sealed, sizeof(sealed), opened) == 0 &&
                 memcmp(opened, plain, sizeof(opened)) == 0, "RFC 8439 decrypt")) return false;

    uint8_t* tampered[] = {&sealed[0], &sealed[sizeof(sealed) - 1], &aad[0], &key[0], &nonce[0]};
    for (size_t i = 0; i < sizeof(tampered) / sizeof(tampered[0]); ++i) {
        *tampered[i] ^= 1;
        memset(opened, 0xff, sizeof(opened));
        int32_t status = keel_crypto_chacha20_poly1305_open(key, nonce, aad, sizeof(aad),
                                                            sealed, sizeof(sealed), opened);
        *tampered[i] ^= 1;
        if (!require(status == KEEL_CRYPTO_AUTH && all_bytes(opened, sizeof(opened), 0),
                     "reject tampered AEAD and clear plaintext")) return false;
    }

    uint8_t empty_tag[KEEL_POLY1305_TAG_SIZE];
    return require(keel_crypto_chacha20_poly1305_seal(key, nonce, NULL, 0, NULL, 0, empty_tag) == 0 &&
                   keel_crypto_chacha20_poly1305_open(key, nonce, NULL, 0, empty_tag, sizeof(empty_tag), NULL) == 0,
                   "authenticate empty payload and AAD");
}

static bool test_host_os(void) {
    const char* path = keel_rt_host_executable();
    const char* resolved = keel_rt_host_realpath(path);
    if (!require(*path && *resolved && keel_rt_host_file_size(resolved) > 0,
                 "resolve the running executable")) return false;

    int64_t view[2] = {17, 29};
    if (!require(keel_rt_host_frozen_read(resolved, 0, 1, view) == -4 &&
                 view[0] == 17 && view[1] == 29, "failed frozen read preserves its view"))
        return false;

    const int64_t bytes = keel_rt_host_file_size(resolved);
    const int32_t mode = keel_rt_host_frozen_read(resolved, bytes, 1, view);
    if (!require(mode >= 0 && view[0] != 0 && view[1] == bytes, "read executable snapshot"))
        return false;
    keel_rt_host_frozen_release(view[0], view[1], mode);

    const char* const args[] = {resolved, "--host-return-status", NULL};
    return require(keel_rt_host_spawn_quiet(resolved, "", (uintptr_t)args, keel_rt_host_environ()) == 99,
                   "quiet spawn returns the child exit status");
}

static bool test_process_capture_abi(const char* exe) {
    bool passed = false;
    int64_t cap = 0;
    int64_t options = 0;
    int64_t buf = keel_bytes_create(64);
    if (!require(buf != 0, "allocate capture copy buffer")) return false;

    /* Null handle and null buffer guards must return safe sentinels without crashing. */
    if (!require(keel_process_capture_length(0, 0) == KEEL_OS_INVALID, "null handle length") ||
        !require(keel_process_capture_copy(0, 0, buf) == KEEL_OS_INVALID, "null handle copy") ||
        !require(keel_process_capture_exit_code(0) == -1, "null handle exit_code") ||
        !require(keel_process_capture_signal(0) == 0, "null handle signal") ||
        !require(keel_process_capture_timed_out(0) == 0, "null handle timed_out")) goto cleanup;

    cap = keel_process_capture_create(3);
    options = keel_process_capture_create(3);
    if (!require(cap != 0 && options != 0, "allocate capture and options handles")) goto cleanup;

    const char* mode = "--show-env";
    const char* env_key = "KOVA_CAPTURE_TEST_VAR";
    const char* env_val = "expected_val";
    const char* env_override = "KOVA_CAPTURE_TEST_VAR=expected_val";
    const char* env_other = "KOVA_CAPTURE_OTHER_VAR=ok";
    if (!require(keel_process_capture_arg(cap, 0, exe, (int64_t)strlen(exe)) == 0 &&
                 keel_process_capture_arg(cap, 1, mode, (int64_t)strlen(mode)) == 0 &&
                 keel_process_capture_arg(cap, 2, env_key, (int64_t)strlen(env_key)) == 0,
                 "populate capture argv")) goto cleanup;

    /* Unset middle env slot (slot 1 left NULL, slot 2 populated) must fail with KEEL_OS_INVALID. */
    if (!require(keel_process_capture_arg(options, 0, "", 0) == 0 &&
                 keel_process_capture_arg(options, 2, env_override, (int64_t)strlen(env_override)) == 0,
                 "populate options with gap")) goto cleanup;
    if (!require(keel_process_capture_run_with(cap, options, 1024, 3000000000LL) == KEEL_OS_INVALID,
                 "reject unset env slot in options")) goto cleanup;

    /* Fill slot 1 and verify full env override capture plus null buffer guard on valid handle. */
    if (!require(keel_process_capture_arg(options, 1, env_other, (int64_t)strlen(env_other)) == 0,
                 "fill middle env slot")) goto cleanup;
    if (!require(keel_process_capture_run_with(cap, options, 1024, 3000000000LL) == 0,
                 "run capture with valid env overrides") ||
        !require(keel_process_capture_exit_code(cap) == 0, "capture child exit_code == 0") ||
        !require(keel_process_capture_signal(cap) == 0, "capture child signal == 0") ||
        !require(keel_process_capture_timed_out(cap) == 0, "capture child timed_out == 0") ||
        !require(keel_process_capture_length(cap, 0) == (int64_t)strlen(env_val), "capture stdout length") ||
        !require(keel_process_capture_copy(cap, 0, 0) == KEEL_OS_INVALID, "valid handle null buffer copy")) goto cleanup;

    int64_t copied = keel_process_capture_copy(cap, 0, buf);
    if (!require(copied == (int64_t)strlen(env_val), "copy stdout bytes") ||
        !require(keel_bytes_len(buf) == copied, "committed bytes length") ||
        !require(memcmp(keel_bytes_data(buf), env_val, (size_t)copied) == 0, "exact env override output")) goto cleanup;

    passed = true;
cleanup:
    keel_process_capture_destroy(options);
    keel_process_capture_destroy(cap);
    keel_bytes_destroy(buf);
    return passed;
}

int main(int argc, char** argv) {
    if (argc > 1) return child_command(argc, argv);
    bool passed = test_signals() && test_process(argv[0]) && test_process_capture_abi(argv[0]) &&
                  test_host_os() && test_random() && test_hkdf() &&
                  test_hkdf_max_output() && test_hs256() && test_aead();
    return passed ? 0 : 1;
}
