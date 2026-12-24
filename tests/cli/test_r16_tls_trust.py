"""Regression tests for R16-04a/R16-04b TLS explicit CA trust boundaries and cache isolation."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _run(*args, **kwargs):
    result = subprocess.run(
        args,
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=240,
        **kwargs,
    )
    if result.returncode != 0:
        raise AssertionError("\n".join(result.stdout.splitlines()[-80:]))
    return result.stdout


def _find_c_compiler() -> str:
    for candidate in (os.environ.get("CC"), "cc", "clang", "gcc"):
        if candidate and shutil.which(candidate):
            return candidate
    raise RuntimeError("No C compiler found in PATH")


def _generate_ca_and_leaf(directory: Path, prefix: str):
    ca_key = directory / f"{prefix}_ca.key"
    ca_cert = directory / f"{prefix}_ca.pem"
    leaf_key = directory / f"{prefix}_leaf.key"
    leaf_csr = directory / f"{prefix}_leaf.csr"
    leaf_cert = directory / f"{prefix}_leaf.pem"
    ca_cnf = directory / f"{prefix}_ca.cnf"
    leaf_cnf = directory / f"{prefix}_leaf.cnf"

    ca_cnf.write_text(
        "[req]\n"
        "prompt=no\n"
        "distinguished_name=dn\n"
        "x509_extensions=v3_ca\n"
        "[dn]\n"
        f"CN=Kova Test {prefix} CA\n"
        "[v3_ca]\n"
        "basicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n",
        encoding="utf-8",
    )
    leaf_cnf.write_text(
        "[req]\n"
        "prompt=no\n"
        "distinguished_name=dn\n"
        "req_extensions=v3_req\n"
        "[dn]\n"
        "CN=localhost\n"
        "[v3_req]\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:localhost,IP:127.0.0.1\n",
        encoding="utf-8",
    )

    _run(
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-config", str(ca_cnf), "-keyout", str(ca_key), "-out", str(ca_cert),
    )
    _run(
        "openssl", "req", "-newkey", "rsa:2048", "-nodes",
        "-config", str(leaf_cnf), "-keyout", str(leaf_key), "-out", str(leaf_csr),
    )
    _run(
        "openssl", "x509", "-req", "-in", str(leaf_csr),
        "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
        "-days", "2", "-extfile", str(leaf_cnf), "-extensions", "v3_req",
        "-out", str(leaf_cert),
    )

    subject_hash = _run("openssl", "x509", "-noout", "-subject_hash", "-in", str(ca_cert)).strip()
    ca_dir = directory / f"{prefix}_ca_dir"
    ca_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ca_cert, ca_dir / f"{subject_hash}.0")

    return {
        "ca_cert": ca_cert,
        "ca_dir": ca_dir,
        "leaf_cert": leaf_cert,
        "leaf_key": leaf_key,
    }


HARNESS_C = r"""
#define _POSIX_C_SOURCE 200809L
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "rt_tls_dyn.c"

/* Minimal runtime stubs for standalone unit testing of rt_tls_dyn.c. */
char* keel_bytes_data(int64_t handle) { (void)handle; return NULL; }
int64_t keel_bytes_len(int64_t handle) { (void)handle; return 0; }
int64_t keel_bytes_capacity(int64_t handle) { (void)handle; return 0; }
void keel_bytes_commit(int64_t handle, int64_t n) { (void)handle; (void)n; }
keel_cancel_state_t* keel_cancel_current(void) { return NULL; }
bool keel_cancel_is_canceled(const keel_cancel_state_t* state) { (void)state; return false; }
uint64_t keel_monotonic_now_ns(void) {
    static uint64_t tick = UINT64_C(1000000000);
    tick += UINT64_C(1000);
    return tick;
}
keel_reactor_t* keel_default_reactor(void) { return NULL; }
keel_io_err_t keel_reactor_wait_fd(keel_reactor_t* r, intptr_t fd, unsigned events,
                                   keel_cancel_state_t* cancel, uint64_t deadline) {
    (void)r; (void)fd; (void)events; (void)cancel; (void)deadline;
    return KEEL_IO_EOF;
}
void keel_tcp_close(int64_t fd) { (void)fd; }

#if !defined(_WIN32)
#include <pthread.h>
bool keel_os_mutex_init(keel_os_mutex_t* m) { return pthread_mutex_init(keel_os_mutex_native(m), NULL) == 0; }
void keel_os_mutex_destroy(keel_os_mutex_t* m) { (void)pthread_mutex_destroy(keel_os_mutex_native(m)); }
void keel_os_mutex_lock(keel_os_mutex_t* m) { (void)pthread_mutex_lock(keel_os_mutex_native(m)); }
void keel_os_mutex_unlock(keel_os_mutex_t* m) { (void)pthread_mutex_unlock(keel_os_mutex_native(m)); }
#endif

static int mock_privileged = 0;
static const char* mock_default_file = NULL;
static const char* mock_default_dir = NULL;
static int apple_system_pem_calls = 0;
static int (*real_load_verify_locations)(SSL_CTX*, const char*, const char*) = NULL;

static int fake_issetugid(void) {
    return mock_privileged;
}

static const char* fake_default_cert_file(void) {
    return mock_default_file;
}

static const char* fake_default_cert_dir(void) {
    return mock_default_dir;
}

static int hook_load_verify_locations(SSL_CTX* ctx, const char* file, const char* dir) {
    if (file && strcmp(file, "/etc/ssl/cert.pem") == 0) {
        apple_system_pem_calls++;
    }
    return real_load_verify_locations(ctx, file, dir);
}

static X509_STORE_CTX* (*fn_X509_STORE_CTX_new)(void) = NULL;
static void (*fn_X509_STORE_CTX_free)(X509_STORE_CTX*) = NULL;
static int (*fn_X509_STORE_CTX_init)(X509_STORE_CTX*, X509_STORE*, X509*, void*) = NULL;
static int (*fn_X509_verify_cert)(X509_STORE_CTX*) = NULL;

static void load_verify_helpers(void) {
    const char* dirs[] = {
#if defined(__APPLE__)
        "/opt/homebrew/opt/openssl@3/lib", "/usr/local/opt/openssl@3/lib",
        "/opt/local/libexec/openssl3/lib", "/usr/lib", "/usr/local/lib"
#else
#if defined(__x86_64__)
        "/usr/lib/x86_64-linux-gnu", "/lib/x86_64-linux-gnu",
#elif defined(__aarch64__)
        "/usr/lib/aarch64-linux-gnu", "/lib/aarch64-linux-gnu",
#endif
        "/usr/lib64", "/lib64", "/usr/lib", "/lib", "/usr/local/lib", "/usr/local/lib64"
#endif
    };
#if defined(__APPLE__)
    const char* names[] = { "libcrypto.3.dylib", "libcrypto.dylib" };
#else
    const char* names[] = { "libcrypto.so.3" };
#endif
    for (size_t n = 0; n < sizeof(names) / sizeof(names[0]); ++n) {
        for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); ++i) {
            tls_module_t mod = tls_open_in(dirs[i], names[n]);
            if (!mod) continue;
            tls_symbol_t s1 = tls_symbol(mod, "X509_STORE_CTX_new");
            tls_symbol_t s2 = tls_symbol(mod, "X509_STORE_CTX_free");
            tls_symbol_t s3 = tls_symbol(mod, "X509_STORE_CTX_init");
            tls_symbol_t s4 = tls_symbol(mod, "X509_verify_cert");
            if (s1 && s2 && s3 && s4) {
                memcpy(&fn_X509_STORE_CTX_new, &s1, sizeof(s1));
                memcpy(&fn_X509_STORE_CTX_free, &s2, sizeof(s2));
                memcpy(&fn_X509_STORE_CTX_init, &s3, sizeof(s3));
                memcpy(&fn_X509_verify_cert, &s4, sizeof(s4));
                return;
            }
            tls_unload(mod);
        }
    }
    fprintf(stderr, "Failed to resolve X509_STORE_CTX verification helpers\n");
    abort();
}

static bool config_verifies_cert(int64_t handle, const char* leaf_pem_path) {
    assert(handle > 0);
    tls_config_t* cfg = (tls_config_t*)(intptr_t)handle;
    X509_STORE* store = TLS_CALL(SSL_CTX_get_cert_store)(cfg->ctx);
    assert(store != NULL);

    BIO* bio = TLS_CALL(BIO_new_file)(leaf_pem_path, "r");
    assert(bio != NULL);
    X509* leaf = TLS_CALL(PEM_read_bio_X509_AUX)(bio, NULL, tls_no_password, NULL);
    TLS_CALL(BIO_free)(bio);
    assert(leaf != NULL);

    X509_STORE_CTX* sctx = fn_X509_STORE_CTX_new();
    assert(sctx != NULL);
    assert(fn_X509_STORE_CTX_init(sctx, store, leaf, NULL) == 1);
    int ok = fn_X509_verify_cert(sctx);
    fn_X509_STORE_CTX_free(sctx);
    TLS_CALL(X509_free)(leaf);
    return ok == 1;
}

static void set_env_opt(const char* name, const char* value) {
    if (value == NULL) {
        unsetenv(name);
    } else {
        assert(setenv(name, value, 1) == 0);
    }
}

static bool str_eq(const char* a, const char* b) {
    if (a == b) return true;
    if (!a || !b) return false;
    return strcmp(a, b) == 0;
}

int main(int argc, char** argv) {
    if (argc != 8) {
        fprintf(stderr, "usage: %s default_ca default_dir default_leaf explicit_ca explicit_dir explicit_leaf empty_dir\n", argv[0]);
        return 2;
    }
    const char* default_ca = argv[1];
    const char* default_dir = argv[2];
    const char* default_leaf = argv[3];
    const char* explicit_ca = argv[4];
    const char* explicit_dir = argv[5];
    const char* explicit_leaf = argv[6];
    const char* empty_dir = argv[7];

    assert(keel_tls_backend_status() == KEEL_TLS_OK);
    load_verify_helpers();

    /* Hook OpenSSL default path and privilege queries to keep tests deterministic. */
    real_load_verify_locations = tls.SSL_CTX_load_verify_locations;
    tls.SSL_CTX_load_verify_locations = hook_load_verify_locations;
    tls.OPENSSL_issetugid = fake_issetugid;
    tls.X509_get_default_cert_file = fake_default_cert_file;
    tls.X509_get_default_cert_dir = fake_default_cert_dir;
    mock_default_file = default_ca;
    mock_default_dir = default_dir;

    /* 1. Path selection matrix: unset, FILE-only, DIR-only, FILE+DIR, empty variants, privileged. */
    {
        tls_settings_t s;

        /* Both unset */
        mock_privileged = 0;
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", NULL);
        memset(&s, 0, sizeof(s));
        s.hostname = "localhost";
        s.minimum_version = KEEL_TLS_VERSION_1_2;
        tls_default_trust_paths(&s);
        assert(!s.explicit_default_trust);
        assert(str_eq(s.default_ca_file, default_ca));
        assert(str_eq(s.default_ca_dirs, default_dir));

        /* FILE-only: must NOT backfill default_ca_dirs */
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", NULL);
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(str_eq(s.default_ca_file, explicit_ca));
        assert(s.default_ca_dirs == NULL);

        /* DIR-only: must NOT backfill default_ca_file */
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", explicit_dir);
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(s.default_ca_file == NULL);
        assert(str_eq(s.default_ca_dirs, explicit_dir));

        /* FILE+DIR */
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", explicit_dir);
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(str_eq(s.default_ca_file, explicit_ca));
        assert(str_eq(s.default_ca_dirs, explicit_dir));

        /* Empty FILE only */
        set_env_opt("SSL_CERT_FILE", "");
        set_env_opt("SSL_CERT_DIR", NULL);
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(s.default_ca_file == NULL);
        assert(s.default_ca_dirs == NULL);

        /* Empty DIR only */
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", "");
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(s.default_ca_file == NULL);
        assert(s.default_ca_dirs == NULL);

        /* Both empty */
        set_env_opt("SSL_CERT_FILE", "");
        set_env_opt("SSL_CERT_DIR", "");
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(s.default_ca_file == NULL);
        assert(s.default_ca_dirs == NULL);

        /* Empty FILE + valid DIR */
        set_env_opt("SSL_CERT_FILE", "");
        set_env_opt("SSL_CERT_DIR", explicit_dir);
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(s.default_ca_file == NULL);
        assert(str_eq(s.default_ca_dirs, explicit_dir));

        /* Valid FILE + empty DIR */
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", "");
        tls_default_trust_paths(&s);
        assert(s.explicit_default_trust);
        assert(str_eq(s.default_ca_file, explicit_ca));
        assert(s.default_ca_dirs == NULL);

        /* Privileged mode ignores explicit env vars (non-empty and empty) */
        mock_privileged = 1;
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", explicit_dir);
        tls_default_trust_paths(&s);
        assert(!s.explicit_default_trust);
        assert(str_eq(s.default_ca_file, default_ca));
        assert(str_eq(s.default_ca_dirs, default_dir));

        set_env_opt("SSL_CERT_FILE", "");
        set_env_opt("SSL_CERT_DIR", "");
        tls_default_trust_paths(&s);
        assert(!s.explicit_default_trust);
        assert(str_eq(s.default_ca_file, default_ca));
        assert(str_eq(s.default_ca_dirs, default_dir));

        /* API ca_file bypasses env vars */
        mock_privileged = 0;
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", explicit_dir);
        s.ca_file = default_ca;
        tls_default_trust_paths(&s);
        assert(!s.explicit_default_trust);
        assert(s.default_ca_file == NULL);
        assert(s.default_ca_dirs == NULL);

        /* Server mode bypasses client trust env vars */
        s.ca_file = NULL;
        s.server = true;
        tls_default_trust_paths(&s);
        assert(!s.explicit_default_trust);
        assert(s.default_ca_file == NULL);
        assert(s.default_ca_dirs == NULL);
    }

    /* 2. tls_trust NULL and empty path safety without crashing. */
    {
        SSL_CTX* ctx = TLS_CALL(SSL_CTX_new)(TLS_CALL(TLS_client_method)());
        assert(ctx != NULL);
        tls_settings_t null_explicit = {
            .hostname = "localhost",
            .default_ca_file = NULL,
            .default_ca_dirs = NULL,
            .minimum_version = KEEL_TLS_VERSION_1_2,
            .explicit_default_trust = true,
        };
        assert(!tls_trust(ctx, &null_explicit));

        tls_settings_t empty_explicit = {
            .hostname = "localhost",
            .default_ca_file = "",
            .default_ca_dirs = "",
            .minimum_version = KEEL_TLS_VERSION_1_2,
            .explicit_default_trust = true,
        };
        assert(!tls_trust(ctx, &empty_explicit));
        TLS_CALL(SSL_CTX_free)(ctx);
    }

    /* 3. End-to-end config creation and certificate verification across trust modes. */
    {
        mock_privileged = 0;

        /* Both unset -> trusts default_ca (and NOT explicit_ca). */
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", NULL);
        apple_system_pem_calls = 0;
        int64_t cfg_default = keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                                            KEEL_TLS_VERSION_1_2, 0);
        assert(cfg_default > 0);
        assert(config_verifies_cert(cfg_default, default_leaf));
        assert(!config_verifies_cert(cfg_default, explicit_leaf));
#if defined(__APPLE__)
        assert(apple_system_pem_calls == 1);
#endif
        keel_tls_config_release(cfg_default);

        /* FILE-only -> trusts ONLY explicit_ca, MUST NOT trust default_ca (even though default_dir has it). */
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", NULL);
        apple_system_pem_calls = 0;
        int64_t cfg_file_only = keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                                              KEEL_TLS_VERSION_1_2, 0);
        assert(cfg_file_only > 0);
        assert(config_verifies_cert(cfg_file_only, explicit_leaf));
        assert(!config_verifies_cert(cfg_file_only, default_leaf));
        assert(apple_system_pem_calls == 0);
        keel_tls_config_release(cfg_file_only);

        /* DIR-only -> trusts ONLY explicit_dir, MUST NOT trust default_ca (even though default_ca file has it). */
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", explicit_dir);
        apple_system_pem_calls = 0;
        int64_t cfg_dir_only = keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                                             KEEL_TLS_VERSION_1_2, 0);
        assert(cfg_dir_only > 0);
        assert(config_verifies_cert(cfg_dir_only, explicit_leaf));
        assert(!config_verifies_cert(cfg_dir_only, default_leaf));
        assert(apple_system_pem_calls == 0);
        keel_tls_config_release(cfg_dir_only);

        /* FILE+DIR -> trusts both explicit_ca and default_dir. */
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", default_dir);
        apple_system_pem_calls = 0;
        int64_t cfg_both = keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                                         KEEL_TLS_VERSION_1_2, 0);
        assert(cfg_both > 0);
        assert(config_verifies_cert(cfg_both, explicit_leaf));
        assert(config_verifies_cert(cfg_both, default_leaf));
        assert(apple_system_pem_calls == 0);
        keel_tls_config_release(cfg_both);

        /* Empty FILE -> config creation MUST fail. */
        set_env_opt("SSL_CERT_FILE", "");
        set_env_opt("SSL_CERT_DIR", NULL);
        apple_system_pem_calls = 0;
        assert(keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                             KEEL_TLS_VERSION_1_2, 0) == KEEL_TLS_BAD_CONFIG);
        assert(apple_system_pem_calls == 0);

        /* Empty DIR -> config creation MUST fail. */
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", "");
        apple_system_pem_calls = 0;
        assert(keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                             KEEL_TLS_VERSION_1_2, 0) == KEEL_TLS_BAD_CONFIG);
        assert(apple_system_pem_calls == 0);

        /* Both empty -> config creation MUST fail. */
        set_env_opt("SSL_CERT_FILE", "");
        set_env_opt("SSL_CERT_DIR", "");
        apple_system_pem_calls = 0;
        assert(keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                             KEEL_TLS_VERSION_1_2, 0) == KEEL_TLS_BAD_CONFIG);
        assert(apple_system_pem_calls == 0);

        /* Nonexistent explicit FILE -> config creation MUST fail (no fallback). */
        set_env_opt("SSL_CERT_FILE", "/nonexistent/r16_missing_ca.pem");
        set_env_opt("SSL_CERT_DIR", NULL);
        apple_system_pem_calls = 0;
        assert(keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                             KEEL_TLS_VERSION_1_2, 0) == KEEL_TLS_BAD_CONFIG);
        assert(apple_system_pem_calls == 0);

        /* Empty directory explicit DIR -> config creation MUST fail (no fallback). */
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", empty_dir);
        apple_system_pem_calls = 0;
        assert(keel_tls_client_config_create("localhost", NULL, NULL, NULL,
                                             KEEL_TLS_VERSION_1_2, 0) == KEEL_TLS_BAD_CONFIG);
        assert(apple_system_pem_calls == 0);

        /* API ca_file takes highest priority even when SSL_CERT_FILE is set to another CA or empty. */
        set_env_opt("SSL_CERT_FILE", "");
        set_env_opt("SSL_CERT_DIR", "");
        int64_t cfg_api = keel_tls_client_config_create("localhost", explicit_ca, NULL, NULL,
                                                        KEEL_TLS_VERSION_1_2, 0);
        assert(cfg_api > 0);
        assert(config_verifies_cert(cfg_api, explicit_leaf));
        assert(!config_verifies_cert(cfg_api, default_leaf));
        keel_tls_config_release(cfg_api);
    }

    /* 4. Cache isolation between default trust mode and explicit trust mode. */
    {
        mock_privileged = 0;

        /* Case 4a: identical paths (explicit env matches OpenSSL defaults), different trust mode. */
        tls_settings_t def_s = {
            .hostname = "localhost",
            .minimum_version = KEEL_TLS_VERSION_1_2,
        };
        set_env_opt("SSL_CERT_FILE", NULL);
        set_env_opt("SSL_CERT_DIR", NULL);
        tls_default_trust_paths(&def_s);
        assert(!def_s.explicit_default_trust);
        assert(tls_settings_cacheable(&def_s));

        tls_settings_t exp_same_paths = {
            .hostname = "localhost",
            .minimum_version = KEEL_TLS_VERSION_1_2,
        };
        set_env_opt("SSL_CERT_FILE", default_ca);
        set_env_opt("SSL_CERT_DIR", default_dir);
        tls_default_trust_paths(&exp_same_paths);
        assert(exp_same_paths.explicit_default_trust);
        assert(tls_settings_cacheable(&exp_same_paths));

        /* Paths match, but explicit_default_trust differs -> MUST NOT match in cache! */
        assert(str_eq(def_s.default_ca_file, exp_same_paths.default_ca_file));
        assert(str_eq(def_s.default_ca_dirs, exp_same_paths.default_ca_dirs));
        assert(!tls_same_settings(&def_s, &exp_same_paths));

        int64_t h_def = tls_config_create(&def_s, NULL, 0);
        assert(h_def > 0);
        tls_config_t* c_def = (tls_config_t*)(intptr_t)h_def;
        assert(tls_cache_get(&def_s, c_def) == NULL);

        /* Lookup with explicit mode must miss default entry. */
        assert(tls_cache_get(&exp_same_paths, NULL) == NULL);

        int64_t h_exp = tls_config_create(&exp_same_paths, NULL, 0);
        assert(h_exp > 0);
        tls_config_t* c_exp = (tls_config_t*)(intptr_t)h_exp;
        assert(tls_cache_get(&exp_same_paths, c_exp) == NULL);

        /* Subsequent lookups hit their respective isolated entries. */
        tls_config_t* hit_def = tls_cache_get(&def_s, NULL);
        tls_config_t* hit_exp = tls_cache_get(&exp_same_paths, NULL);
        assert(hit_def == c_def);
        assert(hit_exp == c_exp);
        assert(hit_def != hit_exp);
        tls_config_release(hit_def);
        tls_config_release(hit_exp);
        tls_config_release(c_def);
        tls_config_release(c_exp);

        /* Case 4b: consecutive default vs FILE-only explicit CA configs do not share cache. */
        tls_settings_t exp_file_s = {
            .hostname = "localhost",
            .minimum_version = KEEL_TLS_VERSION_1_2,
        };
        set_env_opt("SSL_CERT_FILE", explicit_ca);
        set_env_opt("SSL_CERT_DIR", NULL);
        tls_default_trust_paths(&exp_file_s);
        assert(exp_file_s.explicit_default_trust);
        assert(!tls_same_settings(&def_s, &exp_file_s));
        assert(tls_cache_get(&exp_file_s, NULL) == NULL);

        int64_t h_exp_file = tls_config_create(&exp_file_s, NULL, 0);
        assert(h_exp_file > 0);
        tls_config_t* c_exp_file = (tls_config_t*)(intptr_t)h_exp_file;
        assert(tls_cache_get(&exp_file_s, c_exp_file) == NULL);

        tls_config_t* check_def = tls_cache_get(&def_s, NULL);
        tls_config_t* check_exp = tls_cache_get(&exp_file_s, NULL);
        assert(check_def != NULL && check_exp != NULL && check_def != check_exp);
        assert(config_verifies_cert((int64_t)(intptr_t)check_def, default_leaf));
        assert(!config_verifies_cert((int64_t)(intptr_t)check_def, explicit_leaf));
        assert(config_verifies_cert((int64_t)(intptr_t)check_exp, explicit_leaf));
        assert(!config_verifies_cert((int64_t)(intptr_t)check_exp, default_leaf));
        tls_config_release(check_def);
        tls_config_release(check_exp);
        tls_config_release(c_exp_file);
    }

    printf("R16 TLS trust boundary and cache isolation tests passed\n");
    return 0;
}
"""


class TlsExplicitTrustTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("openssl"), "requires openssl CLI")
    @unittest.skipIf(os.name == "nt", "POSIX standalone harness")
    def test_explicit_ca_trust_boundary_and_cache_isolation(self):
        cc = _find_c_compiler()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            default_pki = _generate_ca_and_leaf(tmp_path, "default")
            explicit_pki = _generate_ca_and_leaf(tmp_path, "explicit")
            empty_dir = tmp_path / "empty_dir"
            empty_dir.mkdir()

            source = tmp_path / "test_r16_tls_trust_harness.c"
            binary = tmp_path / "test_r16_tls_trust_harness"
            source.write_text(HARNESS_C, encoding="utf-8")

            compile_cmd = [
                cc,
                "-std=c11",
                "-Wall",
                "-Wextra",
                "-Iruntime/native",
                "-Iruntime/abi/include",
                str(source),
                "-o",
                str(binary),
                "-lpthread",
            ]
            if sys.platform.startswith("linux"):
                compile_cmd.append("-ldl")
            _run(*compile_cmd)

            output = _run(
                str(binary),
                str(default_pki["ca_cert"]),
                str(default_pki["ca_dir"]),
                str(default_pki["leaf_cert"]),
                str(explicit_pki["ca_cert"]),
                str(explicit_pki["ca_dir"]),
                str(explicit_pki["leaf_cert"]),
                str(empty_dir),
            )
            self.assertIn("R16 TLS trust boundary and cache isolation tests passed", output)


if __name__ == "__main__":
    unittest.main()
