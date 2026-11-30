/* Native supplement for environments that prohibit TCP bind. Exercise the
 * production context and accepted-socket path, without mocking TLS or I/O. */
#define KEEL_OBS_TEST_WINDOWS_TRANSPORT
#include "../../../src/runtime/rt_obs_stub.c"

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
    int status = obs_windows_serve_peer(stub, stub->windows_transport, atoi(argv[4]));
    keel_obs_windows_stop(stub);
    keel_obs_windows_stop(stub);
    keel_obs_destroy(stub);
    return status == 0 ? 0 : 1;
}
