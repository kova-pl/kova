// verify_cmd: cc -std=c11 -Wall -Wextra -Werror -fsyntax-only benchmarks/vt_scale/probes/measure_exec.c && python3 -B -m unittest discover -s benchmarks/vt_scale/tests -v && git diff --check
// Fork from a small, fresh address space. Linux retains pre-exec RSS in wait4.
#define _DEFAULT_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc < 3) return 1;
    int report = atoi(argv[1]);
    pid_t pid = fork();
    if (pid < 0) {
        perror("fork");
        return 1;
    }
    if (pid == 0) {
        close(report);
        execv(argv[2], argv + 2);
        perror("execv");
        _exit(127);
    }

    int status;
    struct rusage usage;
    if (wait4(pid, &status, 0, &usage) < 0) {
        perror("wait4");
        return 1;
    }
    long long cpu_us = (usage.ru_utime.tv_sec + usage.ru_stime.tv_sec) * 1000000LL
                       + usage.ru_utime.tv_usec + usage.ru_stime.tv_usec;
    return dprintf(report, "%d %ld %lld\n", status, usage.ru_maxrss, cpu_us) < 0;
}
