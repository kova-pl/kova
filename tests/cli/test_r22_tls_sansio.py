"""R22-03 unit tests for rt_tls_sansio handshake state unification and hostname budget."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]

C_HARNESS = r"""
#include "rt_tls_sansio.h"

#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Same self-signed EC P-256 test CA and leaf cert (SAN: sansio.test, localhost, 127.0.0.1)
 * used in tests/tls/m27_tls_sansio_test.kova. */
static const char TEST_CA_PEM[] =
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBfTCCASKgAwIBAgIUJyNkvVgW76sAOr0GKYRLYWHbH/AwCgYIKoZIzj0EAwIw\n"
    "GzEZMBcGA1UEAwwQS2VlbCBNMjcgVGVzdCBDQTAgFw0yNjEyMTgwMTM1MzZaGA8y\n"
    "MTI2MTEyNDAxMzUzNlowGzEZMBcGA1UEAwwQS2VlbCBNMjcgVGVzdCBDQTBZMBMG\n"
    "ByqGSM49AgEGCCqGSM49AwEHA0IABASkbNeJX0gaZDsWMZpQu3cRBbQWKRY7BpA6\n"
    "TEt3nP10s5Nmd/h54I6BJm5UM6hXLN/m0AtXbqJEMeNm730QpJGjQjBAMB0GA1Ud\n"
    "DgQWBBRtOwEylR6Gh8yiVAd5Srt0tzIpAzAPBgNVHRMBAf8EBTADAQH/MA4GA1Ud\n"
    "DwEB/wQEAwIBBjAKBggqhkjOPQQDAgNJADBGAiEAkjd80FvEPcAyfabJ/CXX2+Ka\n"
    "/qYGjnqPGX7tIoBCVpICIQCKVbos0/Z2cG5uJtpl3qHazDh49toV+l5FrEwBYpOH\n"
    "yg==\n"
    "-----END CERTIFICATE-----\n";

static const char TEST_SERVER_CERT_PEM[] =
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBkDCCATagAwIBAgIUDV58U5G+5ihFuF4fL9Y+MKutAO0wCgYIKoZIzj0EAwIw\n"
    "GzEZMBcGA1UEAwwQS2VlbCBNMjcgVGVzdCBDQTAgFw0yNjEyMTgwMTM1MzZaGA8y\n"
    "MTI2MTEyNDAxMzUzNlowFjEUMBIGA1UEAwwLc2Fuc2lvLnRlc3QwWTATBgcqhkjO\n"
    "PQIBBggqhkjOPQMBBwNCAAS7Awo4BOfmczxijxKKeDyVsViZJkTun87WZwH7sge6\n"
    "P7CBQJ386AXaHkaCaji0iOaqDM3Yp82Kf/anqiF0zLzio1swWTAJBgNVHRMEAjAA\n"
    "MA4GA1UdDwEB/wQEAwIHgDATBgNVHSUEDDAKBggrBgEFBQcDATAnBgNVHREEIDAe\n"
    "ggtzYW5zaW8udGVzdIIJbG9jYWxob3N0hwR/AAABMAoGCCqGSM49BAMCA0gAMEUC\n"
    "IBNDO5ZcB4jeY6TGeOUdo0kiRB3ttx3f/e7cDDiwqMUCAiEAjD9eilIcVR37nUC/\n"
    "uFRr4qpXemcYgxM1uTQs5bXtswE=\n"
    "-----END CERTIFICATE-----\n";

static const char TEST_SERVER_KEY_PEM[] =
    "-----BEGIN EC PRIVATE KEY-----\n"
    "MHcCAQEEIMnc+R2EmmkS2U2x8NxLlYmftlAKoNz1BC2iLl6ycqWuoAoGCCqGSM49\n"
    "AwEHoUQDQgAEuwMKOATn5nM8Yo8Sing8lbFYmSZE7p/O1mcB+7IHuj+wgUCd/OgF\n"
    "2h5Ggmo4tIjmqgzN2KfNin/2p6ohdMy84g==\n"
    "-----END EC PRIVATE KEY-----\n";

static void pump(keel_tls_sansio_session_t* from, keel_tls_sansio_session_t* to) {
    uint8_t buf[16384];
    for (;;) {
        int64_t n = keel_tls_sansio_drain_ciphertext(from, buf, sizeof(buf));
        assert(n >= 0);
        if (n == 0) break;
        int64_t fed = keel_tls_sansio_feed_ciphertext(to, buf, (size_t)n);
        assert(fed == n);
    }
}

static int32_t drive_handshake(keel_tls_sansio_session_t* client,
                               keel_tls_sansio_session_t* server) {
    for (int round = 0; round < 32; ++round) {
        if (keel_tls_sansio_is_handshake_complete(client) == 0) {
            int32_t rc = keel_tls_sansio_step_handshake(client);
            if (rc < 0) return rc;
        }
        pump(client, server);
        if (keel_tls_sansio_is_handshake_complete(server) == 0) {
            int32_t rc = keel_tls_sansio_step_handshake(server);
            if (rc < 0) return rc;
        }
        pump(server, client);
        if (keel_tls_sansio_is_handshake_complete(client) == 1 &&
            keel_tls_sansio_is_handshake_complete(server) == 1) {
            return KEEL_TLS_SANSIO_COMPLETE;
        }
    }
    return KEEL_TLS_SANSIO_ERR_HANDSHAKE;
}

static void assert_pre_handshake_contract(keel_tls_sansio_session_t* s) {
    uint8_t rbuf[16];
    const uint8_t wbuf[4] = {'p', 'i', 'n', 'g'};
    int32_t st = 0;

    assert(keel_tls_sansio_is_handshake_complete(s) == 0);

    /* Invalid-arg checks still take precedence. */
    assert(keel_tls_sansio_read_plaintext(s, NULL, 4, &st) == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    assert(st == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    assert(keel_tls_sansio_write_plaintext(s, NULL, 4, &st) == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    assert(st == KEEL_TLS_SANSIO_ERR_INVALID_ARG);

    /* Zero-length read/write keep existing OK contract. */
    st = -99;
    assert(keel_tls_sansio_read_plaintext(s, NULL, 0, &st) == 0);
    assert(st == KEEL_TLS_SANSIO_OK);
    st = -99;
    assert(keel_tls_sansio_read_plaintext(s, rbuf, 0, &st) == 0);
    assert(st == KEEL_TLS_SANSIO_OK);
    st = -99;
    assert(keel_tls_sansio_write_plaintext(s, NULL, 0, &st) == 0);
    assert(st == KEEL_TLS_SANSIO_OK);
    st = -99;
    assert(keel_tls_sansio_write_plaintext(s, wbuf, 0, &st) == 0);
    assert(st == KEEL_TLS_SANSIO_OK);

    /* Non-empty read/write and shutdown before handshake completion return ERR_STATE
     * without poisoning the session. */
    st = 0;
    assert(keel_tls_sansio_read_plaintext(s, rbuf, sizeof(rbuf), &st) == KEEL_TLS_SANSIO_ERR_STATE);
    assert(st == KEEL_TLS_SANSIO_ERR_STATE);
    st = 0;
    assert(keel_tls_sansio_write_plaintext(s, wbuf, sizeof(wbuf), &st) == KEEL_TLS_SANSIO_ERR_STATE);
    assert(st == KEEL_TLS_SANSIO_ERR_STATE);
    assert(keel_tls_sansio_shutdown(s) == KEEL_TLS_SANSIO_ERR_STATE);

    assert(keel_tls_sansio_is_handshake_complete(s) == 0);
}

static void test_handshake_state_and_recovery(keel_tls_sansio_ctx_t* client_ctx,
                                              keel_tls_sansio_ctx_t* server_ctx,
                                              const char* host) {
    int32_t err = 0;
    keel_tls_sansio_session_t* client =
        keel_tls_sansio_session_create(client_ctx, host, strlen(host), &err);
    assert(client != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_t* server =
        keel_tls_sansio_session_create(server_ctx, NULL, 0, &err);
    assert(server != NULL && err == KEEL_TLS_SANSIO_OK);

    /* 1. Fresh sessions before any step_handshake(). */
    assert_pre_handshake_contract(client);
    assert_pre_handshake_contract(server);

    /* 2. Mid-handshake (after ClientHello is generated and fed to server). */
    int32_t c_rc = keel_tls_sansio_step_handshake(client);
    assert(c_rc == KEEL_TLS_SANSIO_WANT_READ || c_rc == KEEL_TLS_SANSIO_WANT_WRITE);
    assert_pre_handshake_contract(client);
    pump(client, server);

    int32_t s_rc = keel_tls_sansio_step_handshake(server);
    assert(s_rc == KEEL_TLS_SANSIO_WANT_READ || s_rc == KEEL_TLS_SANSIO_WANT_WRITE);
    assert_pre_handshake_contract(server);
    pump(server, client);

    /* 3. Previous ERR_STATE calls must not poison subsequent valid handshake completion. */
    assert(drive_handshake(client, server) == KEEL_TLS_SANSIO_COMPLETE);
    assert(keel_tls_sansio_is_handshake_complete(client) == 1);
    assert(keel_tls_sansio_is_handshake_complete(server) == 1);
    assert(keel_tls_sansio_step_handshake(client) == KEEL_TLS_SANSIO_COMPLETE);
    assert(keel_tls_sansio_step_handshake(server) == KEEL_TLS_SANSIO_COMPLETE);

    /* 4. Application data exchange after handshake completion. */
    const uint8_t msg[] = "hello-r22-sansio";
    int32_t st = 0;
    int64_t wn = keel_tls_sansio_write_plaintext(client, msg, sizeof(msg) - 1, &st);
    assert(wn == (int64_t)(sizeof(msg) - 1) && st == KEEL_TLS_SANSIO_OK);
    pump(client, server);

    uint8_t got[64];
    size_t got_len = 0;
    for (int i = 0; i < 16 && got_len < sizeof(msg) - 1; ++i) {
        int64_t rn = keel_tls_sansio_read_plaintext(server, got + got_len,
                                                    sizeof(got) - got_len, &st);
        assert(rn >= 0);
        if (rn > 0) {
            assert(st == KEEL_TLS_SANSIO_OK);
            got_len += (size_t)rn;
        }
        pump(client, server);
    }
    assert(got_len == sizeof(msg) - 1);
    assert(memcmp(got, msg, sizeof(msg) - 1) == 0);

    /* 5. Clean shutdown after completion. */
    int32_t sd = keel_tls_sansio_shutdown(client);
    assert(sd == KEEL_TLS_SANSIO_COMPLETE || sd == KEEL_TLS_SANSIO_WANT_READ ||
           sd == KEEL_TLS_SANSIO_WANT_WRITE);

    keel_tls_sansio_session_destroy(client);
    keel_tls_sansio_session_destroy(server);
}

static void test_failed_handshake_state(keel_tls_sansio_ctx_t* client_ctx,
                                        keel_tls_sansio_ctx_t* server_ctx,
                                        const char* bad_host) {
    int32_t err = 0;
    keel_tls_sansio_session_t* client =
        keel_tls_sansio_session_create(client_ctx, bad_host, strlen(bad_host), &err);
    assert(client != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_t* server =
        keel_tls_sansio_session_create(server_ctx, NULL, 0, &err);
    assert(server != NULL && err == KEEL_TLS_SANSIO_OK);

    int32_t rc = drive_handshake(client, server);
    assert(rc == KEEL_TLS_SANSIO_ERR_VERIFY || rc == KEEL_TLS_SANSIO_ERR_HANDSHAKE);
    assert(keel_tls_sansio_is_handshake_complete(client) == 0);

    /* Once failed, even zero-length read/write and step_handshake return ERR_STATE. */
    uint8_t buf[8];
    int32_t st = 0;
    assert(keel_tls_sansio_step_handshake(client) == KEEL_TLS_SANSIO_ERR_STATE);
    assert(keel_tls_sansio_read_plaintext(client, NULL, 0, &st) == KEEL_TLS_SANSIO_ERR_STATE);
    assert(st == KEEL_TLS_SANSIO_ERR_STATE);
    assert(keel_tls_sansio_read_plaintext(client, buf, sizeof(buf), &st) == KEEL_TLS_SANSIO_ERR_STATE);
    assert(st == KEEL_TLS_SANSIO_ERR_STATE);
    assert(keel_tls_sansio_write_plaintext(client, NULL, 0, &st) == KEEL_TLS_SANSIO_ERR_STATE);
    assert(st == KEEL_TLS_SANSIO_ERR_STATE);
    assert(keel_tls_sansio_write_plaintext(client, (const uint8_t*)"x", 1, &st) == KEEL_TLS_SANSIO_ERR_STATE);
    assert(st == KEEL_TLS_SANSIO_ERR_STATE);
    assert(keel_tls_sansio_shutdown(client) == KEEL_TLS_SANSIO_ERR_STATE);

    keel_tls_sansio_session_destroy(client);
    keel_tls_sansio_session_destroy(server);
}

static void test_hostname_budget_and_validation(keel_tls_sansio_ctx_t* client_verify_ctx,
                                                keel_tls_sansio_ctx_t* client_noverify_ctx,
                                                keel_tls_sansio_ctx_t* server_ctx) {
    int32_t err = 0;

    /* Valid 255-byte DNS name (exact boundary: 4 x 63-char labels + 3 dots = 255). */
    char host_255[256];
    memset(host_255, 'a', 255);
    host_255[63] = '.';
    host_255[127] = '.';
    host_255[191] = '.';
    host_255[255] = '\0';
    assert(strlen(host_255) == 255);

    keel_tls_sansio_session_t* s255_v =
        keel_tls_sansio_session_create(client_verify_ctx, host_255, 255, &err);
    assert(s255_v != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_destroy(s255_v);

    keel_tls_sansio_session_t* s255_nv =
        keel_tls_sansio_session_create(client_noverify_ctx, host_255, 255, &err);
    assert(s255_nv != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_destroy(s255_nv);

    /* 256-byte hostname exceeds 255-byte budget -> rejected with ERR_INVALID_ARG. */
    char host_256[257];
    memset(host_256, 'b', 256);
    host_256[256] = '\0';
    err = 0;
    assert(keel_tls_sansio_session_create(client_verify_ctx, host_256, 256, &err) == NULL);
    assert(err == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    err = 0;
    assert(keel_tls_sansio_session_create(client_noverify_ctx, host_256, 256, &err) == NULL);
    assert(err == KEEL_TLS_SANSIO_ERR_INVALID_ARG);

    /* SIZE_MAX with tiny 1-byte buffer: must be rejected before memchr/alloc/copy. */
    const char tiny[1] = {'x'};
    err = 0;
    assert(keel_tls_sansio_session_create(client_verify_ctx, tiny, SIZE_MAX, &err) == NULL);
    assert(err == KEEL_TLS_SANSIO_ERR_INVALID_ARG);

    /* Embedded NUL within budget -> rejected with ERR_CONFIG. */
    const char nul_host[] = {'s', 'a', 'n', '\0', 's', 'i', 'o'};
    err = 0;
    assert(keel_tls_sansio_session_create(client_verify_ctx, nul_host, sizeof(nul_host), &err) == NULL);
    assert(err == KEEL_TLS_SANSIO_ERR_CONFIG);
    err = 0;
    assert(keel_tls_sansio_session_create(client_noverify_ctx, nul_host, sizeof(nul_host), &err) == NULL);
    assert(err == KEEL_TLS_SANSIO_ERR_CONFIG);

    /* Missing hostname with verify_peer=1 vs verify_peer=0. */
    err = 0;
    assert(keel_tls_sansio_session_create(client_verify_ctx, NULL, 0, &err) == NULL);
    assert(err == KEEL_TLS_SANSIO_ERR_INVALID_ARG);
    keel_tls_sansio_session_t* s_empty_nv =
        keel_tls_sansio_session_create(client_noverify_ctx, NULL, 0, &err);
    assert(s_empty_nv != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_destroy(s_empty_nv);

    /* IPv6 literal is accepted as IP identity (not sent as DNS SNI). */
    keel_tls_sansio_session_t* s_v6 =
        keel_tls_sansio_session_create(client_verify_ctx, "::1", 3, &err);
    assert(s_v6 != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_destroy(s_v6);

    /* Server session ignores client-only SNI parameter (even >255 bytes or with NUL),
     * while still rejecting NULL pointer with non-zero length. */
    err = 0;
    assert(keel_tls_sansio_session_create(server_ctx, NULL, 4, &err) == NULL);
    assert(err == KEEL_TLS_SANSIO_ERR_INVALID_ARG);

    keel_tls_sansio_session_t* srv_long =
        keel_tls_sansio_session_create(server_ctx, host_256, 256, &err);
    assert(srv_long != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_destroy(srv_long);

    keel_tls_sansio_session_t* srv_nul =
        keel_tls_sansio_session_create(server_ctx, nul_host, sizeof(nul_host), &err);
    assert(srv_nul != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_destroy(srv_nul);
}


static const char TEST_UNTRUSTED_CERT_PEM[] =
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBljCCAT2gAwIBAgIUNaiLZzm7C7Z43Rx43vowjScpk5owCgYIKoZIzj0EAwIw\n"
    "IDEeMBwGA1UEAwwVdW50cnVzdGVkLWNsaWVudC50ZXN0MCAXDTI2MTIyNTAzNTYy\n"
    "NFoYDzIxMjYxMjAxMDM1NjI0WjAgMR4wHAYDVQQDDBV1bnRydXN0ZWQtY2xpZW50\n"
    "LnRlc3QwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAAR5s3hOuNlTFw0tD31+muKt\n"
    "pR/bhVg8Jb+EG3qXrprXcXhjK3jUBWYjsZBNEumQC1Y5LLWCIaQ8/1eD1fmXPpou\n"
    "o1MwUTAdBgNVHQ4EFgQUlH3uq0qTfGWtbn+N2LrhxUruMr8wHwYDVR0jBBgwFoAU\n"
    "lH3uq0qTfGWtbn+N2LrhxUruMr8wDwYDVR0TAQH/BAUwAwEB/zAKBggqhkjOPQQD\n"
    "AgNHADBEAiAoj/MnHYSjMKrmBBH0MrRfrS7AB4QLlL8oDEiwKAZZigIgNnLOtA9E\n"
    "EmuDwuUmvCh1YD29WIprWLAs2+FubPkYtt8=\n"
    "-----END CERTIFICATE-----\n";

static const char TEST_UNTRUSTED_KEY_PEM[] =
    "-----BEGIN PRIVATE KEY-----\n"
    "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgYeQUE7NBerM3GRoe\n"
    "6t/+oAuxJvN/xmJ4+hV7yikQHSehRANCAAR5s3hOuNlTFw0tD31+muKtpR/bhVg8\n"
    "Jb+EG3qXrprXcXhjK3jUBWYjsZBNEumQC1Y5LLWCIaQ8/1eD1fmXPpou\n"
    "-----END PRIVATE KEY-----\n";

static int32_t drive_server_until_terminal(keel_tls_sansio_session_t* client,
                                           keel_tls_sansio_session_t* server) {
    int32_t s_rc = KEEL_TLS_SANSIO_WANT_READ;
    int32_t c_rc = KEEL_TLS_SANSIO_WANT_READ;
    for (int round = 0; round < 64; round++) {
        if (c_rc != KEEL_TLS_SANSIO_COMPLETE && c_rc >= 0) {
            c_rc = keel_tls_sansio_step_handshake(client);
        }
        pump(client, server);
        if (s_rc != KEEL_TLS_SANSIO_COMPLETE && s_rc >= 0) {
            s_rc = keel_tls_sansio_step_handshake(server);
        }
        pump(server, client);
        if (s_rc < 0) return s_rc;
        if (c_rc == KEEL_TLS_SANSIO_COMPLETE && s_rc == KEEL_TLS_SANSIO_COMPLETE) {
            return KEEL_TLS_SANSIO_COMPLETE;
        }
    }
    return s_rc;
}

static void test_mtls_verify_error_classification(void) {
    int32_t err = 0;
    keel_tls_sansio_ctx_t* mtls_server_ctx = keel_tls_sansio_server_ctx_create_pem(
        (const uint8_t*)TEST_SERVER_CERT_PEM, sizeof(TEST_SERVER_CERT_PEM) - 1,
        (const uint8_t*)TEST_SERVER_KEY_PEM, sizeof(TEST_SERVER_KEY_PEM) - 1,
        (const uint8_t*)TEST_CA_PEM, sizeof(TEST_CA_PEM) - 1,
        KEEL_TLS_SANSIO_VER_1_2,
        NULL, 0,
        1,
        &err);
    assert(mtls_server_ctx != NULL && err == KEEL_TLS_SANSIO_OK);

    /* Case 1: Client presents no certificate -> server must report ERR_VERIFY (-4). */
    keel_tls_sansio_ctx_t* client_nocert_ctx = keel_tls_sansio_client_ctx_create_pem(
        (const uint8_t*)TEST_CA_PEM, sizeof(TEST_CA_PEM) - 1,
        NULL, 0, NULL, 0,
        KEEL_TLS_SANSIO_VER_1_2,
        NULL, 0,
        1,
        &err);
    assert(client_nocert_ctx != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_t* c1 =
        keel_tls_sansio_session_create(client_nocert_ctx, "sansio.test", 11, &err);
    keel_tls_sansio_session_t* s1 =
        keel_tls_sansio_session_create(mtls_server_ctx, NULL, 0, &err);
    assert(c1 != NULL && s1 != NULL);
    int32_t rc_missing = drive_server_until_terminal(c1, s1);
    assert(rc_missing == KEEL_TLS_SANSIO_ERR_VERIFY);
    keel_tls_sansio_session_destroy(c1);
    keel_tls_sansio_session_destroy(s1);
    keel_tls_sansio_ctx_destroy(client_nocert_ctx);

    /* Case 2: Client presents untrusted self-signed cert -> server must report ERR_VERIFY (-4). */
    keel_tls_sansio_ctx_t* client_badcert_ctx = keel_tls_sansio_client_ctx_create_pem(
        (const uint8_t*)TEST_CA_PEM, sizeof(TEST_CA_PEM) - 1,
        (const uint8_t*)TEST_UNTRUSTED_CERT_PEM, sizeof(TEST_UNTRUSTED_CERT_PEM) - 1,
        (const uint8_t*)TEST_UNTRUSTED_KEY_PEM, sizeof(TEST_UNTRUSTED_KEY_PEM) - 1,
        KEEL_TLS_SANSIO_VER_1_2,
        NULL, 0,
        1,
        &err);
    assert(client_badcert_ctx != NULL && err == KEEL_TLS_SANSIO_OK);
    keel_tls_sansio_session_t* c2 =
        keel_tls_sansio_session_create(client_badcert_ctx, "sansio.test", 11, &err);
    keel_tls_sansio_session_t* s2 =
        keel_tls_sansio_session_create(mtls_server_ctx, NULL, 0, &err);
    assert(c2 != NULL && s2 != NULL);
    int32_t rc_untrusted = drive_server_until_terminal(c2, s2);
    assert(rc_untrusted == KEEL_TLS_SANSIO_ERR_VERIFY);
    keel_tls_sansio_session_destroy(c2);
    keel_tls_sansio_session_destroy(s2);
    keel_tls_sansio_ctx_destroy(client_badcert_ctx);

    /* Case 3: Corrupted/invalid TLS record bytes -> server must still report ERR_HANDSHAKE (-5). */
    keel_tls_sansio_session_t* s3 =
        keel_tls_sansio_session_create(mtls_server_ctx, NULL, 0, &err);
    assert(s3 != NULL);
    const uint8_t garbage[] = {0x16, 0x03, 0x01, 0x00, 0x05, 0xff, 0xff, 0xff, 0xff, 0xff};
    assert(keel_tls_sansio_feed_ciphertext(s3, garbage, sizeof(garbage)) == (int64_t)sizeof(garbage));
    int32_t rc_corrupt = keel_tls_sansio_step_handshake(s3);
    assert(rc_corrupt == KEEL_TLS_SANSIO_ERR_HANDSHAKE);
    keel_tls_sansio_session_destroy(s3);

    keel_tls_sansio_ctx_destroy(mtls_server_ctx);
}

int main(void) {
    assert(keel_tls_sansio_is_handshake_complete(NULL) == KEEL_TLS_SANSIO_ERR_INVALID_ARG);

    if (!keel_tls_sansio_backend_available()) {
        fprintf(stderr, "SKIP: TLS Sans-IO backend unavailable\n");
        return 0;
    }

    int32_t err = 0;
    keel_tls_sansio_ctx_t* server_ctx = keel_tls_sansio_server_ctx_create_pem(
        (const uint8_t*)TEST_SERVER_CERT_PEM, sizeof(TEST_SERVER_CERT_PEM) - 1,
        (const uint8_t*)TEST_SERVER_KEY_PEM, sizeof(TEST_SERVER_KEY_PEM) - 1,
        NULL, 0,
        KEEL_TLS_SANSIO_VER_1_3,
        NULL, 0,
        0,
        &err);
    assert(server_ctx != NULL && err == KEEL_TLS_SANSIO_OK);

    keel_tls_sansio_ctx_t* client_verify_ctx = keel_tls_sansio_client_ctx_create_pem(
        (const uint8_t*)TEST_CA_PEM, sizeof(TEST_CA_PEM) - 1,
        NULL, 0, NULL, 0,
        KEEL_TLS_SANSIO_VER_1_3,
        NULL, 0,
        1,
        &err);
    assert(client_verify_ctx != NULL && err == KEEL_TLS_SANSIO_OK);

    keel_tls_sansio_ctx_t* client_noverify_ctx = keel_tls_sansio_client_ctx_create_pem(
        NULL, 0, NULL, 0, NULL, 0,
        KEEL_TLS_SANSIO_VER_1_3,
        NULL, 0,
        0,
        &err);
    assert(client_noverify_ctx != NULL && err == KEEL_TLS_SANSIO_OK);

    /* Domain name and IPv4 identity verification + unified handshake state checks. */
    test_handshake_state_and_recovery(client_verify_ctx, server_ctx, "sansio.test");
    test_handshake_state_and_recovery(client_verify_ctx, server_ctx, "127.0.0.1");

    /* Wrong domain and non-matching IPv6 literal must fail verification and keep
     * is_handshake_complete() == 0 while locking the session into ERR_STATE. */
    test_failed_handshake_state(client_verify_ctx, server_ctx, "wrong.example.test");
    test_failed_handshake_state(client_verify_ctx, server_ctx, "::1");

    /* Hostname length budget (255 bytes), NUL rejection, IPv6, and server ignore rules. */
    test_hostname_budget_and_validation(client_verify_ctx, client_noverify_ctx, server_ctx);

    /* mTLS missing/untrusted client cert -> ERR_VERIFY (-4); corrupt bytes -> ERR_HANDSHAKE (-5). */
    test_mtls_verify_error_classification();

    keel_tls_sansio_ctx_destroy(client_noverify_ctx);
    keel_tls_sansio_ctx_destroy(client_verify_ctx);
    keel_tls_sansio_ctx_destroy(server_ctx);
    printf("PASS: r22_tls_sansio (%s)\n", keel_tls_sansio_backend_name());
    return 0;
}
"""


def find_cc():
    for candidate in (os.environ.get("CC"), "cc", "clang", "gcc"):
        if candidate and shutil.which(candidate):
            return candidate
    raise RuntimeError("No C compiler found")


class TestR22TlsSansIo(unittest.TestCase):
    def test_handshake_state_and_hostname_contract(self):
        cc = find_cc()
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "test_r22_tls_sansio.c"
            exe = Path(tmp) / ("test_r22_tls_sansio.exe" if os.name == "nt" else "test_r22_tls_sansio")
            src.write_text(C_HARNESS, encoding="utf-8")

            cmd = [
                cc,
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Werror",
                f"-I{ROOT / 'runtime' / 'native'}",
                f"-I{ROOT / 'runtime' / 'abi' / 'include'}",
                str(src),
                str(ROOT / "runtime" / "native" / "rt_tls_sansio.c"),
                str(ROOT / "runtime" / "native" / "rt_tls_os_roots.c"),
                "-o",
                str(exe),
            ]
            if sys.platform.startswith("linux"):
                cmd.extend(["-ldl", "-lpthread"])
            elif sys.platform == "darwin":
                cmd.extend(["-framework", "Security", "-framework", "CoreFoundation"])

            comp = subprocess.run(cmd, cwd=ROOT, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
            self.assertEqual(comp.returncode, 0, f"Compile failed:\n{comp.stdout}")

            run = subprocess.run([str(exe)], cwd=ROOT, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
            self.assertEqual(run.returncode, 0, f"Harness failed:\n{run.stdout}")
            self.assertIn("PASS: r22_tls_sansio", run.stdout)


if __name__ == "__main__":
    unittest.main()
