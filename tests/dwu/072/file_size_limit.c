#define _POSIX_C_SOURCE 200809L
#include <signal.h>
#include <sys/resource.h>

static struct rlimit saved_limit;
static struct sigaction saved_action;

int dwu_072_limit_file_size(void) {
    if (getrlimit(RLIMIT_FSIZE, &saved_limit) < 0) return -1;
    struct sigaction ignore = { .sa_handler = SIG_IGN };
    sigemptyset(&ignore.sa_mask);
    if (sigaction(SIGXFSZ, &ignore, &saved_action) < 0) return -1;

    // Permit the first entry and a prefix of the second entry.
    struct rlimit limit = saved_limit;
    limit.rlim_cur = 1024;
    if (setrlimit(RLIMIT_FSIZE, &limit) == 0) return 0;
    sigaction(SIGXFSZ, &saved_action, 0);
    return -1;
}

int dwu_072_restore_file_size(void) {
    int restored = setrlimit(RLIMIT_FSIZE, &saved_limit);
    int signal_restored = sigaction(SIGXFSZ, &saved_action, 0);
    return restored < 0 ? restored : signal_restored;
}
