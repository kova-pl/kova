#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "rt_tls_schannel.h"

#if defined(_WIN32)
#include "kova/runtime/rt_tls_dyn.h"
#include "rt_tls_config.h"
#endif

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void fail(int line, const char* expression) {
    fprintf(stderr, "test_rt_tls_schannel.c:%d: %s\n", line, expression);
    exit(EXIT_FAILURE);
}

#define CHECK(condition) \
    do { if (!(condition)) fail(__LINE__, #condition); } while (0)

static void test_state_machine(void) {
    keel_tls_schannel_state_t state = KEEL_TLS_SCHANNEL_STATE_NEW;
    CHECK(keel_tls_schannel_transition(state, KEEL_TLS_SCHANNEL_EVENT_START) ==
          KEEL_TLS_SCHANNEL_STATE_HANDSHAKING);
    state = KEEL_TLS_SCHANNEL_STATE_HANDSHAKING;
    CHECK(keel_tls_schannel_transition(state, KEEL_TLS_SCHANNEL_EVENT_CLOSE) ==
          KEEL_TLS_SCHANNEL_STATE_HANDSHAKING);
    CHECK(keel_tls_schannel_transition(state, KEEL_TLS_SCHANNEL_EVENT_HANDSHAKE_COMPLETE) ==
          KEEL_TLS_SCHANNEL_STATE_OPEN);
    state = KEEL_TLS_SCHANNEL_STATE_OPEN;
    CHECK(keel_tls_schannel_transition(state, KEEL_TLS_SCHANNEL_EVENT_CLOSE) ==
          KEEL_TLS_SCHANNEL_STATE_CLOSING);
    state = KEEL_TLS_SCHANNEL_STATE_CLOSING;
    CHECK(keel_tls_schannel_transition(state, KEEL_TLS_SCHANNEL_EVENT_CLOSED) ==
          KEEL_TLS_SCHANNEL_STATE_CLOSED);
    state = KEEL_TLS_SCHANNEL_STATE_CLOSED;
    CHECK(keel_tls_schannel_transition(state, KEEL_TLS_SCHANNEL_EVENT_FAILED) ==
          KEEL_TLS_SCHANNEL_STATE_CLOSED);
    CHECK(keel_tls_schannel_transition(state, KEEL_TLS_SCHANNEL_EVENT_START) ==
          KEEL_TLS_SCHANNEL_STATE_CLOSED);
    CHECK(keel_tls_schannel_transition(KEEL_TLS_SCHANNEL_STATE_NEW,
                                       KEEL_TLS_SCHANNEL_EVENT_CLOSE) ==
          KEEL_TLS_SCHANNEL_STATE_NEW);
    CHECK(keel_tls_schannel_transition(KEEL_TLS_SCHANNEL_STATE_NEW,
                                       KEEL_TLS_SCHANNEL_EVENT_CLOSED) ==
          KEEL_TLS_SCHANNEL_STATE_NEW);
    CHECK(keel_tls_schannel_transition(KEEL_TLS_SCHANNEL_STATE_OPEN,
                                       KEEL_TLS_SCHANNEL_EVENT_HANDSHAKE_COMPLETE) ==
          KEEL_TLS_SCHANNEL_STATE_OPEN);

    for (unsigned raw = KEEL_TLS_SCHANNEL_STATE_NEW;
         raw <= KEEL_TLS_SCHANNEL_STATE_CLOSING; ++raw) {
        const keel_tls_schannel_state_t active = (keel_tls_schannel_state_t)raw;
        CHECK(keel_tls_schannel_transition(active, KEEL_TLS_SCHANNEL_EVENT_FAILED) ==
              KEEL_TLS_SCHANNEL_STATE_FAILED);
    }
    CHECK(keel_tls_schannel_transition(KEEL_TLS_SCHANNEL_STATE_FAILED,
                                       KEEL_TLS_SCHANNEL_EVENT_START) ==
          KEEL_TLS_SCHANNEL_STATE_FAILED);
}

static void test_alpn_wire(void) {
    const uint8_t wire[] = {2, 'h', '2', 8, 'h', 't', 't', 'p', '/', '1', '.', '1'};
    const uint8_t selected_h2[] = {'h', '2'};
    const uint8_t selected_h3[] = {'h', '3'};

    CHECK(keel_tls_schannel_alpn_validate(wire, sizeof(wire)) == 0);
    CHECK(keel_tls_schannel_alpn_validate(NULL, 0) == 0);
    CHECK(keel_tls_schannel_alpn_validate(NULL, 1) != 0);
    const uint8_t truncated[] = {2, 'h'};
    CHECK(keel_tls_schannel_alpn_validate(truncated, sizeof(truncated)) != 0);
    const uint8_t zero_length[] = {0};
    CHECK(keel_tls_schannel_alpn_validate(zero_length, sizeof(zero_length)) != 0);

    uint8_t encoded[64];
    size_t encoded_len = 0;
    CHECK(keel_tls_schannel_alpn_encode(
              wire, sizeof(wire), encoded, sizeof(encoded), &encoded_len) == 0);
    CHECK(encoded_len == 10 + sizeof(wire));
    const size_t good_len = encoded_len;
    uint32_t lists_size = 0;
    uint32_t extension = 0;
    uint16_t list_size = 0;
    memcpy(&lists_size, encoded, sizeof(lists_size));
    memcpy(&extension, encoded + 4, sizeof(extension));
    memcpy(&list_size, encoded + 8, sizeof(list_size));
    CHECK(lists_size == 6 + sizeof(wire));
    CHECK(extension == 2);
    CHECK(list_size == sizeof(wire));
    CHECK(memcmp(encoded + 10, wire, sizeof(wire)) == 0);

    uint8_t decoded[32];
    size_t decoded_len = 0;
    CHECK(keel_tls_schannel_alpn_decode(
              encoded, encoded_len, decoded, sizeof(decoded), &decoded_len) == 0);
    CHECK(decoded_len == sizeof(wire));
    CHECK(memcmp(decoded, wire, sizeof(wire)) == 0);

    uint8_t bad[64];
    memcpy(bad, encoded, encoded_len);
    bad[4] ^= 1;
    CHECK(keel_tls_schannel_alpn_decode(
              bad, encoded_len, decoded, sizeof(decoded), &decoded_len) != 0);
    decoded_len = 0;
    CHECK(keel_tls_schannel_alpn_decode(
              encoded, encoded_len, NULL, 0, &decoded_len) == 0);
    CHECK(decoded_len == sizeof(wire));
    size_t rejected_len = 99;
    CHECK(keel_tls_schannel_alpn_encode(
              wire, sizeof(wire), encoded, 5, &rejected_len) != 0);
    CHECK(rejected_len == 0);
    uint8_t empty[1] = {0};
    encoded_len = 99;
    CHECK(keel_tls_schannel_alpn_encode(
              NULL, 0, empty, sizeof(empty), &encoded_len) == 0);
    CHECK(encoded_len == 0);
    decoded_len = 99;
    CHECK(keel_tls_schannel_alpn_decode(
              NULL, 0, decoded, sizeof(decoded), &decoded_len) == 0);
    CHECK(decoded_len == 0);
    CHECK(keel_tls_schannel_alpn_decode(
              encoded, good_len, NULL, 1, &decoded_len) != 0);
    CHECK(keel_tls_schannel_alpn_encode(
              NULL, 1, encoded, sizeof(encoded), &encoded_len) != 0);

    CHECK(keel_tls_schannel_alpn_selected_valid(
              wire, sizeof(wire), selected_h2, sizeof(selected_h2)) == 1);
    CHECK(keel_tls_schannel_alpn_selected_valid(
              wire, sizeof(wire), selected_h3, sizeof(selected_h3)) == 0);
    CHECK(keel_tls_schannel_alpn_selected_valid(
              wire, sizeof(wire), NULL, 0) != 0);
    CHECK(keel_tls_schannel_alpn_selected_valid(
              NULL, 0, selected_h2, sizeof(selected_h2)) != 0);
}

static void test_extra_compaction(void) {
    uint8_t buffer[10] = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9};
    CHECK(keel_tls_schannel_compact_extra(buffer, sizeof(buffer), 4) == 4);
    const uint8_t expected[] = {6, 7, 8, 9};
    CHECK(memcmp(buffer, expected, sizeof(expected)) == 0);

    uint8_t untouched[3] = {1, 2, 3};
    CHECK(keel_tls_schannel_compact_extra(untouched, sizeof(untouched), 0) == 0);
    CHECK(untouched[0] == 1 && untouched[2] == 3);
    CHECK(keel_tls_schannel_compact_extra(untouched, sizeof(untouched), 99) == 3);
    CHECK(untouched[0] == 1 && untouched[2] == 3);
    CHECK(keel_tls_schannel_compact_extra(NULL, 3, 1) == 0);
    uint8_t one[1] = {7};
    CHECK(keel_tls_schannel_compact_extra(one, 0, 1) == 0);
    CHECK(keel_tls_schannel_compact_extra(one, 1, 1) == 1);
    CHECK(one[0] == 7);
}

static void test_version_mapping(void) {
    CHECK(keel_tls_schannel_version_from_mask(0x0800) == KEEL_TLS_SANSIO_VER_1_2);
    CHECK(keel_tls_schannel_version_from_mask(0x0400 | 0x0800) ==
          KEEL_TLS_SANSIO_VER_1_2);
    CHECK(keel_tls_schannel_version_from_mask(0x2000) == KEEL_TLS_SANSIO_VER_1_3);
    CHECK(keel_tls_schannel_version_from_mask(0x0303) == KEEL_TLS_SANSIO_VER_1_2);
    CHECK(keel_tls_schannel_version_from_mask(0x0304) == KEEL_TLS_SANSIO_VER_1_3);
    CHECK(keel_tls_schannel_version_from_mask(0) == KEEL_TLS_SANSIO_VER_UNKNOWN);
}

static void test_stub_honesty(void) {
#if defined(_WIN32)
    CHECK(keel_tls_schannel_backend_available() != 0);
    CHECK(strcmp(keel_tls_schannel_backend_name(), "schannel") == 0);
    int32_t error = 0;
    const uint8_t good_alpn[] = {2, 'h', '2'};
    CHECK(keel_tls_schannel_client_ctx_create_pem(
              NULL, 0, NULL, 0, NULL, 0, 0x0305,
              good_alpn, sizeof(good_alpn), 1, &error) == NULL);
    CHECK(error == KEEL_TLS_SANSIO_ERR_CONFIG);
    const uint8_t bad_alpn[] = {2, 'h'};
    error = 0;
    CHECK(keel_tls_schannel_client_ctx_create_pem(
              NULL, 0, NULL, 0, NULL, 0, KEEL_TLS_SANSIO_VER_1_2,
              bad_alpn, sizeof(bad_alpn), 1, &error) == NULL);
    CHECK(error == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    error = 0;
    CHECK(keel_tls_schannel_server_ctx_create_pem(
              good_alpn, sizeof(good_alpn),
              good_alpn, sizeof(good_alpn),
              NULL, 0, KEEL_TLS_SANSIO_VER_1_2,
              NULL, 0, 0, &error) == NULL);
    CHECK(error == KEEL_TLS_SANSIO_ERR_CONFIG);
    if (keel_tls_schannel_backend_available()) {
        CHECK(strcmp(keel_tls_schannel_backend_name(), "schannel") == 0);
        error = 0;
        keel_tls_schannel_ctx_t* ctx = keel_tls_schannel_client_ctx_create_pem(
            NULL, 0, NULL, 0, NULL, 0, KEEL_TLS_SANSIO_VER_1_2,
            good_alpn, sizeof(good_alpn), 1, &error);
        CHECK(ctx != NULL);
        CHECK(error == KEEL_TLS_SANSIO_OK);
        CHECK(keel_tls_schannel_session_create(
                  ctx, NULL, 0, &error) == NULL);
        CHECK(error == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
        error = 0;
        keel_tls_schannel_session_t* session =
            keel_tls_schannel_session_create(ctx, "example.com", 11, &error);
        CHECK(session != NULL);
        CHECK(error == KEEL_TLS_SANSIO_OK);
        CHECK(keel_tls_schannel_is_handshake_complete(session) == 0);
        CHECK(keel_tls_schannel_protocol_version(session) ==
              KEEL_TLS_SANSIO_VER_UNKNOWN);
        CHECK(keel_tls_schannel_selected_alpn(session, NULL, 0) == 0);
        CHECK(keel_tls_schannel_shutdown(session) ==
              KEEL_TLS_SANSIO_ERR_STATE);
        CHECK(keel_tls_schannel_step_handshake(session) ==
              KEEL_TLS_SANSIO_WANT_WRITE);
        CHECK(keel_tls_schannel_drain_ciphertext(session, NULL, 0) > 0);
        CHECK(keel_tls_schannel_step_handshake(session) ==
              KEEL_TLS_SANSIO_WANT_WRITE);
        uint8_t ciphertext[4096];
        int64_t total = 0;
        for (;;) {
            const int64_t count = keel_tls_schannel_drain_ciphertext(
                session, ciphertext, sizeof(ciphertext));
            CHECK(count >= 0);
            if (count == 0) break;
            total += count;
        }
        CHECK(total > 0);
        CHECK(keel_tls_schannel_step_handshake(session) ==
              KEEL_TLS_SANSIO_WANT_READ);
        keel_tls_schannel_session_destroy(session);
        keel_tls_schannel_ctx_destroy(ctx);
    }
#else
    CHECK(keel_tls_schannel_backend_available() == 0);
    CHECK(strcmp(keel_tls_schannel_backend_name(), "none") == 0);
    int32_t error = 0;
    CHECK(keel_tls_schannel_client_ctx_create_pem(
              NULL, 0, NULL, 0, NULL, 0, KEEL_TLS_SANSIO_VER_1_2,
              NULL, 0, 1, &error) == NULL);
    CHECK(error == KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    error = 0;
    CHECK(keel_tls_schannel_session_create(NULL, "example.com", 11, &error) == NULL);
    CHECK(error == KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    int32_t out_status = 0;
    CHECK(keel_tls_schannel_feed_ciphertext(NULL, NULL, 0) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_drain_ciphertext(NULL, NULL, 0) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_step_handshake(NULL) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_read_plaintext(NULL, NULL, 0, &out_status) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(out_status == KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    out_status = 0;
    CHECK(keel_tls_schannel_write_plaintext(NULL, NULL, 0, &out_status) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(out_status == KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_shutdown(NULL) == KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_is_handshake_complete(NULL) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_protocol_version(NULL) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_selected_alpn(NULL, NULL, 0) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
    CHECK(keel_tls_schannel_peer_cn(NULL, NULL, 0) ==
          KEEL_TLS_SANSIO_ERR_UNAVAILABLE);
#endif
}

#if defined(_WIN32)
static void test_unsupported_server_config(void) {
    CHECK(_putenv_s("KEEL_TLS_PROVIDER", "schannel") == 0);
    CHECK(keel_tls_backend_status() == KEEL_TLS_OK);
    CHECK(keel_tls_server_config_create(
              "unsupported-cert.pem", "unsupported-key.pem", NULL,
              KEEL_TLS_VERSION_1_2, 0) == KEEL_TLS_BAD_CONFIG);
}
#endif

int main(void) {
    test_state_machine();
    test_alpn_wire();
    test_extra_compaction();
    test_version_mapping();
    test_stub_honesty();
#if defined(_WIN32)
    test_unsupported_server_config();
#endif
    puts("test_rt_tls_schannel PASSED");
    return EXIT_SUCCESS;
}
