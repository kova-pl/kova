#include <inttypes.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { WORKERS = 4 };
enum State { SPAWNED, WAITING };

typedef struct {
    uint64_t index;
    uint64_t value;
    enum State state;
} Task;

// Darwin has no pthread_barrier_t.
typedef struct {
    pthread_mutex_t mutex;
    pthread_cond_t condition;
    unsigned arrived;
} Barrier;

typedef struct {
    Task *tasks;
    size_t count;
    _Atomic size_t next;
    uint64_t *results;
    _Atomic size_t completed;
    Barrier *barrier;
} WorkQueue;

static void check(int error) {
    if (!error) return;
    fprintf(stderr, "%s\n", strerror(error));
    exit(1);
}

static void wait_at_barrier(Barrier *barrier) {
    check(pthread_mutex_lock(&barrier->mutex));
    if (++barrier->arrived == WORKERS) {
        check(pthread_cond_broadcast(&barrier->condition));
    }
    while (barrier->arrived < WORKERS) {
        check(pthread_cond_wait(&barrier->condition, &barrier->mutex));
    }
    check(pthread_mutex_unlock(&barrier->mutex));
}

static void *worker_main(void *arg) {
    WorkQueue *queue = arg;
    while (true) {
        size_t index = atomic_fetch_add_explicit(&queue->next, 1, memory_order_relaxed);
        if (index >= queue->count) break;
        Task *task = &queue->tasks[index];
        if (task->state != SPAWNED) abort();
        uint64_t i = task->index;
        task->value = (i * i * 17 + i * 31 + 7) % 1000003;
        task->state = WAITING;
        size_t slot = atomic_fetch_add_explicit(&queue->completed, 1, memory_order_relaxed);
        queue->results[slot] = task->value;
    }
    wait_at_barrier(queue->barrier);
    return NULL;
}

static uint64_t batch(size_t count) {
    Task *tasks = malloc(count * sizeof(*tasks));
    if (!tasks) {
        perror("malloc");
        exit(1);
    }
    uint64_t *results = malloc(count * sizeof(*results));
    if (!results) {
        perror("malloc");
        exit(1);
    }
    for (size_t i = 0; i < count; ++i) {
        tasks[i] = (Task){ .index = i, .state = SPAWNED };
    }
    Barrier barrier = { .mutex = PTHREAD_MUTEX_INITIALIZER, .condition = PTHREAD_COND_INITIALIZER };
    WorkQueue queue = { .tasks = tasks, .count = count, .results = results, .barrier = &barrier };
    atomic_init(&queue.next, 0);
    atomic_init(&queue.completed, 0);
    pthread_t threads[WORKERS];
    for (size_t i = 0; i < WORKERS; ++i) {
        check(pthread_create(&threads[i], NULL, worker_main, &queue));
    }
    for (size_t i = 0; i < WORKERS; ++i) {
        check(pthread_join(threads[i], NULL));
    }
    uint64_t sum = 0;
    for (size_t i = 0; i < count; ++i) {
        sum += results[i];
    }
    check(pthread_cond_destroy(&barrier.condition));
    check(pthread_mutex_destroy(&barrier.mutex));
    free(results);
    free(tasks);
    return sum;
}

static uint64_t now_ns(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now)) {
        perror("clock_gettime");
        exit(1);
    }
    return (uint64_t)now.tv_sec * 1000000000 + (uint64_t)now.tv_nsec;
}

int main(void) {
    const char *mode = getenv("B8_TASKS");
    size_t count;
    uint64_t expected;
    if (mode && strcmp(mode, "1000") == 0) {
        count = 1000;
        expected = 454645343;
    } else if (mode && strcmp(mode, "10000") == 0) {
        count = 10000;
        expected = 4966622851;
    } else {
        fputs("B8_TASKS must be 1000 or 10000\n", stderr);
        return 1;
    }
    uint64_t start = now_ns();
    uint64_t sum = batch(count);
    uint64_t elapsed = now_ns() - start;
    if (sum != expected) {
        fprintf(stderr, "unexpected sum %" PRIu64 " (expected %" PRIu64 ")\n", sum, expected);
        return 1;
    }
    printf("spawn %" PRIu64 " %zu %" PRIu64 "\n", elapsed, count, sum);
    return 0;
}
