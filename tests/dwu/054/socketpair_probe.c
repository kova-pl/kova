/* Native supplement for environments that prohibit TCP bind. Exercise the
 * production context and accepted-socket path, without mocking TLS or I/O. */
#define KEEL_OBS_TEST_WINDOWS_TRANSPORT
#include "../../../runtime/native/rt_obs_stub.c"

/* Expiry must stop even ready I/O inside a single OpenSSL call. Keep inbound
 * data queued and the outbound socket writable to exclude poll timeouts. */
static bool bio_deadline(obs_ctx_t *context) {
    int sockets[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) != 0) return false;
    bool ok = false;
    obs_ssl_t *ssl = obs_tls.SSL_new(context);
    obs_bio_t *bio = ssl ? obs_tls.BIO_new(obs_tls.method) : NULL;
    struct obs_bio_state state = {sockets[0], obs_transport_now() + 1000};
    if (!bio) goto done;
    obs_tls.BIO_set_data(bio, &state);
    obs_tls.BIO_set_init(bio, 1);
    obs_tls.SSL_set_bio(ssl, bio, bio);
    if (!obs_socket_prepare(sockets[0]) || !obs_socket_prepare(sockets[1])) goto done;
    char byte = 0;
    if (send(sockets[1], "a", 1, 0) != 1 || obs_bio_read(bio, &byte, 1) != 1 || byte != 'a' ||
        obs_bio_write(bio, "b", 1) != 1 || recv(sockets[1], &byte, 1, 0) != 1 || byte != 'b') goto done;
    /* Leave a read retry pending: expiry must clear that flag as well. */
    if (obs_bio_read(bio, &byte, 1) != -1 || send(sockets[1], "c", 1, 0) != 1) goto done;
    state.end = obs_transport_now();
    if (obs_bio_read(bio, &byte, 1) != -1 || obs_bio_write(bio, "d", 1) != -1) goto done;
    /* Expired callbacks must neither consume input nor send output. */
    ok = recv(sockets[0], &byte, 1, 0) == 1 && byte == 'c' &&
         recv(sockets[1], &byte, 1, 0) == -1 && obs_retry();
done:
    if (ssl) obs_tls.SSL_free(ssl);
    close(sockets[0]);
    close(sockets[1]);
    return ok;
}

int main(int argc, char **argv) {
    if (argc != 5) return 2;
    keel_obs_config_t config = {0};
    memset(config.auth.token, 0x11, sizeof(config.auth.token));
    memset(config.auth.build_id, 0x22, sizeof(config.auth.build_id));
    config.worker_count = 1;
    config.ring_capacity = 8;
    config.attempts_per_worker = config.page_units_per_worker = 32;
    config.probe_units = 8;
    config.soft_pressure = 2;
    config.hard_pressure = 4;
    config.max_ttl_ns = UINT64_C(5000000000);
    config.budget_window_ns = 1;
    config.cooldown_ns = config.probe_window_ns = UINT64_C(100000000);
    keel_obs_stub_t *stub = keel_obs_init(&config);
    keel_obs_windows_tls_config_t tls = {argv[1], argv[2], argv[3], "keel-agent", 0, 250};
    if (obs_windows_configure(stub, &tls) != 0) {
        keel_obs_destroy(stub);
        return 2;
    }
    if (!bio_deadline(stub->windows_transport->context)) {
        keel_obs_destroy(stub);
        return 2;
    }
    int status = obs_windows_serve_peer(stub, stub->windows_transport, atoi(argv[4]));
    keel_obs_windows_stop(stub);
    keel_obs_windows_stop(stub);
    keel_obs_destroy(stub);
    return status == 0 ? 0 : 1;
}
