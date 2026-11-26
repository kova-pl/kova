#include <inttypes.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

enum { capacity = 64 };

typedef struct {
    int64_t data[capacity];
    size_t head, count;
    pthread_cond_t writable;
} Channel;

typedef struct {
    Channel channels[2];
    pthread_mutex_t lock;
    pthread_cond_t ready;
} FanIn;

typedef struct {
    FanIn *input;
    int id;
    int64_t sum, squares;
} Worker;

static void check(int status) {
    if (status != 0) abort();
}

static void publish(FanIn *input, int64_t value) {
    Channel *ch = &input->channels[value % 2];
    check(pthread_mutex_lock(&input->lock));
    while (ch->count == capacity) check(pthread_cond_wait(&ch->writable, &input->lock));
    ch->data[(ch->head + ch->count++) % capacity] = value;
    check(pthread_cond_signal(&input->ready));
    check(pthread_mutex_unlock(&input->lock));
}

static int64_t receive(FanIn *input) {
    check(pthread_mutex_lock(&input->lock));
    while (input->channels[0].count == 0 && input->channels[1].count == 0)
        check(pthread_cond_wait(&input->ready, &input->lock));
    Channel *ch = &input->channels[input->channels[0].count == 0];
    const int64_t value = ch->data[ch->head];
    ch->head = (ch->head + 1) % capacity;
    --ch->count;
    check(pthread_cond_signal(&ch->writable));
    check(pthread_mutex_unlock(&input->lock));
    return value;
}

static void *work(void *arg) {
    Worker *worker = arg;
    if (worker->id < 2) {
        for (int task = worker->id * 5000; task < (worker->id + 1) * 5000; ++task)
            for (int item = 1; item <= 10; ++item) publish(worker->input, task * 10 + item);
    } else {
        for (int i = 0; i < 50000; ++i) {
            const int64_t value = receive(worker->input);
            if (value < 1 || value > 100000) abort();
            worker->sum += value;
            worker->squares += value * value;
        }
    }
    return NULL;
}

int main(void) {
    FanIn input = {.lock = PTHREAD_MUTEX_INITIALIZER, .ready = PTHREAD_COND_INITIALIZER};
    for (int i = 0; i < 2; ++i) check(pthread_cond_init(&input.channels[i].writable, NULL));
    pthread_t threads[4];
    Worker workers[4];
    const uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    for (int i = 0; i < 4; ++i) {
        workers[i] = (Worker){.input = &input, .id = i};
        check(pthread_create(&threads[i], NULL, work, &workers[i]));
    }
    for (int i = 0; i < 4; ++i) check(pthread_join(threads[i], NULL));
    const uint64_t elapsed = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    const int64_t sum = workers[2].sum + workers[3].sum;
    const int64_t squares = workers[2].squares + workers[3].squares;
    if (sum != 5000050000 || squares != 333338333350000) return 1;
    printf("fan_in %" PRIu64 " 100000 %" PRId64 " %" PRId64 "\n", elapsed, sum, squares);
    for (int i = 0; i < 2; ++i) check(pthread_cond_destroy(&input.channels[i].writable));
    check(pthread_cond_destroy(&input.ready));
    check(pthread_mutex_destroy(&input.lock));
    return 0;
}
